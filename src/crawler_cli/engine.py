from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .adaptive_rate import (
    ADAPTIVE_CALIBRATION_MAX_ORIGINS,
    ADAPTIVE_CALIBRATION_MAX_REQUESTS,
    PRESSURE_STATUSES,
    AdaptiveRateRegistry,
    CalibrationSample,
    summarize_calibration,
)
from .amp import is_amp_url_shape
from .archive import discover_historical_urls
from .authorisation import ScopeManifestDenied, ScopePurpose, describe_manifest
from .destination_policy import DestinationRejection, destination_capabilities
from .backends import (
    AiohttpBackend,
    CurlCffiBackend,
    ObscuraFetchBackend,
    PlaywrightBackend,
    RateLimiter,
    build_backend,
)
from .budget import RunBudget, RunBudgetExhausted
from .challenge import detect_challenge
from .circuit_breaker import CircuitBreaker, CircuitBreakerRegistry, CircuitState
from .config import CrawlConfig, is_static_asset_url
from .css_urls import (
    CssToken,
    InlineCss,
    css_content_type_supported,
    extract_css_sources,
    resolve_css_tokens,
    scan_css_tokens,
)
from .custom_extract import CustomExtractor
from .detection import CMSDetector, AnalyticsDetector
from .extract import extract_links, extract_page_data, extract_static_anchor_inventory, normalize_empty_path, parse_html
from .hashing import main_content_fingerprint, sha256_hash, simhash64
from .javascript_urls import (
    InlineJavaScript,
    JavaScriptLiteral,
    extract_javascript_sources,
    javascript_content_type_supported,
    resolve_javascript_literals,
    scan_javascript_literals,
    _classify,
)
from .models import (
    BrowserRuntime,
    CrawlJobResult,
    CrawlResult,
    CssUrlCandidate,
    DiscoveredLink,
    ExtractedContent,
    JavaScriptUrlCandidate,
    RenderUrlCandidate,
)
from .persistence import AsyncpgStore, MemoryStore
from .portal_policy import ConnectionPurpose
from .robots import RobotsPolicyCache
from .run_metadata import build_run_metadata, write_run_metadata
from .serialization import (
    CRAWL_ARTIFACT_SCHEMA_VERSION,
    serialize_crawl_job,
    serialize_crawl_result,
    serialize_job_summary_metadata,
)
from .sitemap import SitemapParser, discover_sitemap_paths

logger = logging.getLogger(__name__)

# Pages larger than this are parsed via asyncio.to_thread so the event loop
# stays responsive (tickets 060/069). ~256 KB of HTML.
_PARSE_OFFLOAD_CHARS = 262_144


def _linux_memory_usage_percent() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None

    values: dict[str, int] = {}
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 1)
            if len(parts) != 2:
                continue
            key = parts[0].strip()
            raw_value = parts[1].strip().split()[0]
            if raw_value.isdigit():
                values[key] = int(raw_value)
    except OSError:
        return None

    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total or available is None:
        return None
    used = max(0, total - available)
    return (used / total) * 100.0


def _archive_seed_target(seed: str) -> str | None:
    """Normalise a seed URL to the host used for archive.org expansion."""
    parsed = urlparse(seed)
    target = (parsed.netloc or seed).lower().strip()
    return target or None


def _new_crawl_run_id() -> str:
    timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return f"crawl-{timestamp}-{uuid.uuid4().hex[:8]}"


def _crawl_run_config_snapshot(config: CrawlConfig, seeds: list[str]) -> dict[str, Any]:
    """Return the material run-compatibility inputs for resume validation.

    Runtime knobs such as concurrency, retry backoff, and max-pages can change
    safely across resumes. Seed and scope choices cannot: changing them would
    make a resumed frontier represent a different crawl.
    """
    snapshot: dict[str, Any] = {
        "seed_urls": list(dict.fromkeys(seeds)),
        "same_host_only": config.same_host_only,
        "allowed_hosts": sorted({host.lower() for host in config.allowed_hosts}),
        "path_restriction": config.path_restriction,
        "path_exclude": sorted(config.path_exclude),
        "respect_robots_txt": config.respect_robots_txt,
        "discover_sitemaps": config.discover_sitemaps,
        "skip_sitemaps": config.skip_sitemaps,
        "seed_from_archive": config.seed_from_archive,
        "csv_seed_mode": config.csv_seed_mode,
        "csv_urls": list(dict.fromkeys(config.csv_urls)),
        # Discovery/follow changes the contents and provenance of the saved
        # frontier, so a resume must use the same semantics.
        "discover_javascript_urls": config.discover_javascript_urls,
        "follow_javascript_urls": config.follow_javascript_urls,
        "max_javascript_files_per_page": config.max_javascript_files_per_page,
        "max_javascript_bytes": config.max_javascript_bytes,
        "max_javascript_candidates_per_page": config.max_javascript_candidates_per_page,
        "javascript_relative_base": config.javascript_relative_base,
        "discover_css_urls": config.discover_css_urls,
        "discover_style_attributes": config.discover_style_attributes,
        "follow_speculative_urls": config.follow_speculative_urls,
        "max_css_files_per_page": config.max_css_files_per_page,
        "max_css_bytes": config.max_css_bytes,
        "max_css_candidates_per_page": config.max_css_candidates_per_page,
        "max_css_import_depth": config.max_css_import_depth,
        "max_outstanding_speculative_per_host": config.max_outstanding_speculative_per_host,
        "discover_render_urls": config.discover_render_urls,
        "capture_render_baseline": config.capture_render_baseline,
        "capture_render_image_layout": config.capture_render_image_layout,
        "follow_rendered_links": config.follow_rendered_links,
        "render_discovery_max_raw_links": config.render_discovery_max_raw_links,
        "render_discovery_min_scripts": config.render_discovery_min_scripts,
        "max_render_discovery_pages": config.max_render_discovery_pages,
        "max_render_discovery_concurrency": config.max_render_discovery_concurrency,
        "max_render_requests_per_page": config.max_render_requests_per_page,
        "max_render_links_per_page": config.max_render_links_per_page,
        # A guarded job must not be resumed by an unguarded worker.
        "portal_connection_policy": config.portal_connection_policy is not None,
        "destination_guard": config.destination_guard,
        "allow_private_network": config.allow_private_network,
        "allow_network_cidrs": sorted(config.allow_network_cidrs),
        # What the guard actually enforced for this run, so a resumed or
        # audited run is judged on real coverage rather than the flag alone.
        "destination_capabilities": destination_capabilities(
            guard=config.destination_guard,
            backend=config.backend,
            proxy_configured=bool(config.proxy or config.proxies),
            portal_policy=config.portal_connection_policy is not None,
        ).as_dict(),
    }
    if config.follow_asset_links:
        # Only present when on, so runs created before the flag existed keep
        # their fingerprint; resuming with a different setting is a mismatch.
        snapshot["follow_asset_links"] = True
    if config.scope_predicate is not None:
        # Only present when a scope manifest is active, so a manifest-free
        # crawl keeps exactly the fingerprint it had before ticket 148 and
        # existing runs stay resumable.
        snapshot["authorization_scope"] = config.scope_predicate.snapshot()
    return snapshot


def _collected_features(config: CrawlConfig) -> dict[str, bool]:
    return {
        "analytics_detection": bool(config.analytics_detection),
        "web_vitals": bool(config.collect_web_vitals),
        "content_hashing": bool(config.enable_content_hashing),
    }


def _crawl_run_config_hash(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class CrawlRunSelectionError(RuntimeError):
    """Invalid run selection or resume state for crawl_open()."""


def _authorization_scope_digest(snapshot: dict[str, Any] | None) -> str | None:
    """Return the SHA-256 digest of a run snapshot's authorisation scope.

    ``None`` means the run had no scope manifest at all, which is distinct from
    a run whose manifest changed and must stay distinguishable.
    """
    if not isinstance(snapshot, dict):
        return None
    scope = snapshot.get("authorization_scope")
    if not isinstance(scope, dict):
        return None
    payload = json.dumps(scope, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _assert_authorization_scope_unchanged(
    existing_run: Any,
    snapshot: dict[str, Any],
    run_id: str,
) -> None:
    """Refuse a resume whose authorisation scope differs from the stored run.

    This check runs ahead of, and independently of, the ordinary configuration
    fingerprint comparison. ``--allow-run-config-mismatch`` cannot waive it: a
    resumed run must keep the authorisation scope it was created under, or it is
    a different piece of work wearing an older run's identity.
    """
    stored_config = existing_run.get("config") if isinstance(existing_run, dict) else None
    stored_digest = _authorization_scope_digest(stored_config if isinstance(stored_config, dict) else None)
    current_digest = _authorization_scope_digest(snapshot)
    if stored_digest == current_digest:
        return
    stored_label = stored_digest[:16] if stored_digest else "none"
    current_label = current_digest[:16] if current_digest else "none"
    raise CrawlRunSelectionError(
        f"authorization scope changed for crawl run {run_id} "
        f"(stored digest {stored_label}, supplied digest {current_label}). "
        "A scope-manifest change is not waivable by --allow-run-config-mismatch; "
        "start a new crawl run instead."
    )


class CrawlEngine:
    def __init__(self, config: CrawlConfig, store: AsyncpgStore | MemoryStore | None = None) -> None:
        self.config = config
        self.backend = build_backend(config)
        self._run_budget: RunBudget | None = None
        if config.max_requests or config.max_bytes:
            self._run_budget = RunBudget(
                max_requests=config.max_requests,
                max_bytes=config.max_bytes,
                max_response_bytes=config.max_response_bytes,
            )
            # Config validation pins this feature to AiohttpBackend's manual
            # Portal-policy request path. Keep the runtime check defensive for
            # external config construction and custom backend factories.
            set_run_budget = getattr(self.backend, "set_run_budget", None)
            if set_run_budget is None:
                raise RuntimeError("budgeted Portal crawl requires an aiohttp budget-aware backend")
            set_run_budget(self._run_budget)
        self.store = store
        self._semaphore = asyncio.Semaphore(config.max_concurrency)
        self._rate_limiter = RateLimiter(config.min_interval_seconds)
        self._robots = RobotsPolicyCache(
            config,
            # robots.txt is fetched at the very host the destination guard
            # exists to protect against, before anything else and following
            # redirects, so it must never use the cache's own unguarded
            # session. Route it through the backend whenever either guard is
            # active; the legacy fetcher remains only for a fully unguarded run
            # (ticket 149, and ticket 148's budget for the Portal path).
            # A Playwright run always routes it there too, so its HTTP
            # document fetch takes the browser's proxy (ticket 429).
            fetch_response=(
                self._fetch_for_purpose
                if config.portal_connection_policy is not None
                or config.destination_guard != "off"
                or isinstance(self.backend, PlaywrightBackend)
                else None
            ),
        )
        self._host_delays: dict[str, asyncio.Lock] = {}
        self._host_last_fetch: dict[str, float] = {}
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._circuit_breakers = CircuitBreakerRegistry(
            failure_threshold=config.circuit_breaker_failure_threshold,
            recovery_timeout_seconds=config.circuit_breaker_recovery_seconds,
        )
        # Adaptive origin rate control (ticket 261): opt-in, and bounded by the
        # same per-host cap the fixed semaphore enforces so it can only narrow.
        self._adaptive: AdaptiveRateRegistry | None = None
        if config.adaptive_rate:
            host_cap = config.per_host_concurrency if config.per_host_concurrency > 0 else config.max_concurrency
            self._adaptive = AdaptiveRateRegistry(
                max_concurrency=min(config.max_concurrency, host_cap),
                degradation_factor=config.adaptive_ttfb_degradation_factor,
                recovery_window=config.adaptive_recovery_window,
                max_retry_after_seconds=config.adaptive_max_retry_after_seconds,
            )
        self._adaptive_retry_attempts = 0
        self._cms_detector = CMSDetector() if config.cms_detection else None
        self._analytics_detector = AnalyticsDetector() if config.analytics_detection else None
        self._custom_extractor = CustomExtractor(config.extraction_rules) if config.extraction_rules else None
        self._effective_worker_limit = max(1, config.max_concurrency)
        self._stop_requested: bool = False
        # Count of URLs skipped at enqueue time by --refresh-days (ticket 080).
        self._refresh_skipped: int = 0
        # Lazily-built browser backend used to escalate challenged HTTP fetches
        # (ticket 074). Only created when an escalation actually happens.
        self._challenge_backend: PlaywrightBackend | None = None
        # robots.txt and sitemaps are raw documents. The Playwright backend
        # returns the rendered DOM (Chromium wraps plain text in <pre> and
        # replaces XML with its tree viewer) and fails outright when no browser
        # is installed, which robots handling then reads as "unreachable" and
        # so disallow-all. Playwright runs fetch them over plain HTTP instead,
        # through the same scope check and the aiohttp destination guard
        # (ticket 429). ObscuraFetchBackend already dumps these raw.
        self._document_backend: AiohttpBackend | None = None
        # Linked bundles are commonly shared by every page. Cache their raw
        # literals (not document-resolved URLs) so relative values can still
        # resolve correctly for each page without re-fetching the bundle.
        self._javascript_literal_tasks: dict[str, asyncio.Task[tuple[list[JavaScriptLiteral], dict[str, int]]]] = {}
        self._css_token_tasks: dict[str, asyncio.Task[tuple[list[CssToken], dict[str, int]]]] = {}
        self._portal_javascript_skip_logged = False
        self._portal_css_skip_logged = False
        self._render_discovery_backend: PlaywrightBackend | None = None
        self._render_discovery_semaphore = asyncio.Semaphore(config.max_render_discovery_concurrency)
        self._render_discovery_lock = asyncio.Lock()
        self._render_discovery_attempts = 0
        if 0 < config.per_host_concurrency < config.max_concurrency:
            logger.info(
                "Per-host cap %d is below max workers %d — single-host crawls are limited to "
                "%d concurrent fetches (adjust with --per-host-concurrency)",
                config.per_host_concurrency,
                config.max_concurrency,
                config.per_host_concurrency,
            )

    def request_stop(self) -> None:
        """Signal the crawl loop to drain in-flight work and exit cleanly."""
        self._stop_requested = True

    def _is_browser_backend(self, backend: object) -> bool:
        # Both render JS in a real browser, so a bot-challenge seen through
        # either is already "as good as it gets" — don't escalate further.
        return isinstance(backend, (PlaywrightBackend, ObscuraFetchBackend))

    async def _get_challenge_backend(self) -> PlaywrightBackend:
        """Lazily build a Playwright/Obscura backend for challenge escalation."""
        if self._challenge_backend is None:
            # Force a browser backend regardless of the configured one. Honour
            # Obscura if the operator configured it; otherwise plain Playwright.
            import dataclasses

            browser_config = dataclasses.replace(self.config, backend="playwright")
            self._challenge_backend = PlaywrightBackend(browser_config)
        return self._challenge_backend

    async def _get_render_discovery_backend(self) -> PlaywrightBackend:
        if self._render_discovery_backend is None:
            import dataclasses

            browser_config = dataclasses.replace(
                self.config,
                backend="playwright",
                discover_render_urls=True,
                follow_rendered_links=False,
            )
            self._render_discovery_backend = PlaywrightBackend(browser_config)
        return self._render_discovery_backend

    def _render_candidates(
        self,
        *,
        page_url: str,
        raw_links: list[DiscoveredLink],
        rendered_links: list[DiscoveredLink],
        response,
    ) -> list[RenderUrlCandidate]:
        candidates: list[RenderUrlCandidate] = []
        raw_urls = {link.href for link in raw_links}
        for link in rendered_links:
            if link.href in raw_urls:
                continue
            candidates.append(
                RenderUrlCandidate(
                    url=link.href,
                    source_kind="render_dom",
                    classification=_classify(link.href),
                    follow_eligible=True,
                    resource_type="document",
                    method="GET",
                    outcome="finished",
                )
            )
            if len(candidates) >= self.config.max_render_links_per_page:
                break
        for observation in response.observed_requests:
            if observation.url == page_url:
                continue
            candidates.append(
                RenderUrlCandidate(
                    url=observation.url,
                    source_kind="render_network",
                    classification=_classify(observation.url),
                    follow_eligible=False,
                    resource_type=observation.resource_type,
                    method=observation.method,
                    outcome=observation.outcome,
                    status=observation.status,
                    occurrence_count=observation.occurrence_count,
                )
            )
        return candidates

    async def _run_auxiliary_render_discovery(
        self,
        *,
        page_url: str,
        raw_links: list[DiscoveredLink],
    ) -> tuple[list[RenderUrlCandidate], bool, str | None]:
        async with self._render_discovery_lock:
            if self._render_discovery_attempts >= self.config.max_render_discovery_pages:
                return [], False, "render_budget_exhausted"
            self._render_discovery_attempts += 1
        try:
            async with self._render_discovery_semaphore:
                backend = await self._get_render_discovery_backend()
                response = await backend.fetch(page_url)
            if response.status < 200 or response.status >= 300:
                return [], False, f"render_http_{response.status}"
            rendered_links = extract_links(
                response.text,
                response.url,
                same_host_only=self.config.same_host_only,
                allowed_hosts=set(self.config.allowed_hosts) if self.config.allowed_hosts else None,
            )
            return (
                self._render_candidates(
                    page_url=response.url,
                    raw_links=raw_links,
                    rendered_links=rendered_links,
                    response=response,
                ),
                response.render_settled is not False,
                "render_settle_timeout" if response.render_settled is False else None,
            )
        except Exception as exc:  # noqa: BLE001 - render discovery is optional evidence
            logger.warning("Render URL discovery failed for %s: %s", page_url, type(exc).__name__)
            return [], False, f"render_error:{type(exc).__name__}"

    async def _handle_challenge(self, url: str, response):
        """Detect a bot-challenge interstitial and, if configured, escalate the
        fetch to the browser backend through a fresh IP (ticket 074).

        Returns (response, challenge_kind). When escalation succeeds the returned
        response is the browser's; when it still fails (or escalation is off /
        the active backend is already a browser) the original response is
        returned with the detected challenge kind recorded.
        """
        kind = detect_challenge(response.status, response.headers, response.text)
        if kind is None:
            return response, None

        # Already a browser backend, or escalation disabled → just flag it.
        if (
            self.config.portal_connection_policy is not None
            or self._is_browser_backend(self.backend)
            or not self.config.challenge_escalate_to_browser
        ):
            logger.warning("Bot challenge (%s) on %s — recorded as blocked", kind, url)
            return response, kind

        logger.info("Bot challenge (%s) on %s — escalating to browser", kind, url)
        backend = await self._get_challenge_backend()
        for _ in range(max(1, self.config.challenge_max_escalations)):
            try:
                escalated = await backend.fetch_resilient(url)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Challenge escalation fetch failed for %s: %s", url, type(exc).__name__)
                break
            esc_kind = detect_challenge(escalated.status, escalated.headers, escalated.text)
            if esc_kind is None and escalated.status and escalated.status < 400:
                logger.info("Challenge cleared for %s via browser escalation", url)
                return escalated, None
            response = escalated
            kind = esc_kind or kind
        logger.warning("Bot challenge (%s) persisted on %s after escalation — blocked", kind, url)
        return response, kind

    def _record_breaker_failure(self, circuit: CircuitBreaker, host: str, trigger: str) -> None:
        """Record a failure and log the trigger if it opens the breaker."""
        was_open = circuit.state == CircuitState.OPEN
        circuit.record_failure()
        if not was_open and circuit.state == CircuitState.OPEN:
            logger.warning(
                "Circuit breaker OPEN for %s after %d failures (last trigger: %s)",
                host,
                circuit.failure_count,
                trigger,
            )

    def _parse_and_extract(
        self, html: str, url: str, headers: dict[str, str]
    ) -> tuple[
        ExtractedContent,
        list[DiscoveredLink],
        list[InlineJavaScript],
        list[str],
        list[InlineCss],
        list[str],
    ]:
        """Parse once and run both extraction passes on the shared soup.

        Synchronous on purpose: called inline for small pages and via
        asyncio.to_thread for large ones (tickets 060/069)."""
        soup = parse_html(html)
        extracted = extract_page_data(html, url, headers, soup=soup)
        discovered_links = extract_links(
            html,
            url,
            same_host_only=self.config.same_host_only,
            allowed_hosts=set(self.config.allowed_hosts) if self.config.allowed_hosts else None,
            soup=soup,
        )
        inline_scripts: list[InlineJavaScript] = []
        external_scripts: list[str] = []
        if self.config.discover_javascript_urls:
            inline_scripts, external_scripts = extract_javascript_sources(
                soup,
                url,
                max_external_scripts=self.config.max_javascript_files_per_page,
            )
        inline_css: list[InlineCss] = []
        external_stylesheets: list[str] = []
        if self.config.discover_css_urls:
            inline_css, external_stylesheets = extract_css_sources(
                soup,
                url,
                max_external_stylesheets=self.config.max_css_files_per_page,
                include_style_attributes=self.config.discover_style_attributes,
            )
        return extracted, discovered_links, inline_scripts, external_scripts, inline_css, external_stylesheets

    def _javascript_resource_in_scope(self, script_url: str, document_url: str) -> bool:
        if not self.config.same_host_only:
            return True
        script_host = urlparse(script_url).netloc.lower()
        page_host = urlparse(document_url).netloc.lower()
        allowed_hosts = {host.lower() for host in self.config.allowed_hosts}
        return script_host == page_host or script_host in allowed_hosts

    async def _fetch_and_scan_javascript(self, script_url: str) -> tuple[list[JavaScriptLiteral], dict[str, int]]:
        """Fetch one linked script under crawler politeness controls and scan it.

        The Portal connection-policy contract does not currently cover
        subresource requests, so guarded crawls inventory inline JS only rather
        than silently making an unguarded network request.
        """
        if self.config.portal_connection_policy is not None:
            if not self._portal_javascript_skip_logged:
                logger.warning(
                    "Linked JavaScript URL discovery is disabled under --portal-url-policy; "
                    "the policy contract does not cover subresource fetches"
                )
                self._portal_javascript_skip_logged = True
            return [], {}
        host = urlparse(script_url).netloc.lower()
        try:
            if self.config.respect_robots_txt:
                if not await self._robots.is_allowed(script_url):
                    logger.info("Skipping linked JavaScript blocked by robots.txt: %s", script_url)
                    return [], {}
                if self.config.honor_robots_crawl_delay:
                    await self._wait_for_host_delay(script_url)
            await self._rate_limiter.wait()
            if self.config.circuit_breaker_enabled:
                circuit = self._circuit_breakers.for_host(host)
                if not circuit.should_allow():
                    logger.info("Skipping linked JavaScript for %s: circuit_breaker_open", script_url)
                    return [], {}
            host_sem = self._host_semaphore(host)
            if host_sem is not None:
                await host_sem.acquire()
            try:
                response = await self._fetch_for_purpose(script_url, "initial")
            finally:
                if host_sem is not None:
                    host_sem.release()
            if response.status < 200 or response.status >= 300:
                if self.config.circuit_breaker_enabled and (response.status >= 500 or response.status == 429):
                    self._record_breaker_failure(
                        self._circuit_breakers.for_host(host),
                        host,
                        f"javascript_http_{response.status}",
                    )
                return [], {}
            if response.body_truncated:
                return [], {}
            headers_lower = {key.lower(): value for key, value in response.headers.items()}
            if not javascript_content_type_supported(headers_lower.get("content-type"), response.url):
                logger.info("Skipping non-JavaScript script resource: %s", script_url)
                return [], {}
            if self.config.detect_challenges:
                challenge_kind = detect_challenge(
                    response.status,
                    response.headers,
                    # A real JavaScript bundle may contain challenge-vendor
                    # marker strings as application code. At this point the
                    # content type is already JS, so use header-only evidence;
                    # HTML interstitials were rejected above.
                    "",
                )
                if challenge_kind is not None:
                    if self.config.circuit_breaker_enabled:
                        self._record_breaker_failure(
                            self._circuit_breakers.for_host(host),
                            host,
                            f"javascript_challenge:{challenge_kind}",
                        )
                    return [], {}
            body = response.body[: self.config.max_javascript_bytes]
            source = body.decode("utf-8", errors="replace")
            if self.config.circuit_breaker_enabled:
                self._circuit_breakers.for_host(host).record_success()
            rejection_counts: dict[str, int] = {}
            literals = await asyncio.to_thread(
                scan_javascript_literals,
                source,
                max_literals=self.config.max_javascript_candidates_per_page,
                rejection_counts=rejection_counts,
            )
            return literals, rejection_counts
        except RunBudgetExhausted:
            return [], {}
        except Exception as exc:  # noqa: BLE001 - linked JS discovery is best-effort
            if self.config.circuit_breaker_enabled:
                self._record_breaker_failure(
                    self._circuit_breakers.for_host(host),
                    host,
                    f"javascript_fetch_error:{type(exc).__name__}",
                )
            logger.warning(
                "Linked JavaScript discovery failed for %s: %s",
                script_url,
                type(exc).__name__,
            )
            return [], {}

    async def _javascript_literals_for_resource(
        self, script_url: str
    ) -> tuple[list[JavaScriptLiteral], dict[str, int]]:
        task = self._javascript_literal_tasks.get(script_url)
        if task is None:
            task = asyncio.create_task(self._fetch_and_scan_javascript(script_url))
            self._javascript_literal_tasks[script_url] = task
        return await task

    async def _discover_javascript_urls(
        self,
        *,
        document_url: str,
        inline_scripts: list[InlineJavaScript],
        external_scripts: list[str],
    ) -> tuple[list[JavaScriptUrlCandidate], dict[str, int]]:
        limit = self.config.max_javascript_candidates_per_page
        candidates: list[JavaScriptUrlCandidate] = []
        rejection_counts: dict[str, int] = {}
        for inline in inline_scripts:
            literals = await asyncio.to_thread(
                scan_javascript_literals,
                inline.source,
                max_literals=limit,
                rejection_counts=rejection_counts,
            )
            candidates.extend(
                resolve_javascript_literals(
                    literals,
                    document_url,
                    source_kind="inline_script",
                    script_source=f"{document_url}#inline-script-{inline.index}",
                    script_index=inline.index,
                    relative_base_mode=self.config.javascript_relative_base,
                )
            )
            if len(candidates) >= limit:
                return candidates[:limit], rejection_counts
        for script_url in external_scripts:
            if not self._javascript_resource_in_scope(script_url, document_url):
                continue
            literals, resource_rejections = await self._javascript_literals_for_resource(script_url)
            for reason, count in resource_rejections.items():
                rejection_counts[reason] = rejection_counts.get(reason, 0) + count
            candidates.extend(
                resolve_javascript_literals(
                    literals,
                    document_url,
                    source_kind="external_script",
                    script_source=script_url,
                    script_index=None,
                    asset_url=script_url,
                    relative_base_mode=self.config.javascript_relative_base,
                )
            )
            if len(candidates) >= limit:
                break
        # Preserve separate provenance records but merge repeats within the
        # same script source so one literal cannot consume the page cap many
        # times merely because it occurs repeatedly.
        merged: dict[tuple[str, str, str, int | None, str, str, bool], JavaScriptUrlCandidate] = {}
        for candidate in candidates[:limit]:
            key = (
                candidate.url,
                candidate.source_kind,
                candidate.script_source,
                candidate.script_index,
                candidate.literal_kind,
                candidate.classification,
                candidate.follow_eligible,
            )
            prior = merged.get(key)
            if prior is None:
                merged[key] = candidate
            else:
                prior.occurrence_count += candidate.occurrence_count
        return list(merged.values())[:limit], rejection_counts

    async def _fetch_and_scan_css(self, stylesheet_url: str) -> tuple[list[CssToken], dict[str, int]]:
        if self.config.portal_connection_policy is not None:
            if not self._portal_css_skip_logged:
                logger.warning(
                    "Linked CSS URL discovery is disabled under --portal-url-policy; "
                    "the policy contract does not cover subresource fetches"
                )
                self._portal_css_skip_logged = True
            return [], {}
        host = urlparse(stylesheet_url).netloc.lower()
        try:
            if self.config.respect_robots_txt:
                if not await self._robots.is_allowed(stylesheet_url):
                    logger.info("Skipping linked CSS blocked by robots.txt: %s", stylesheet_url)
                    return [], {}
                if self.config.honor_robots_crawl_delay:
                    await self._wait_for_host_delay(stylesheet_url)
            await self._rate_limiter.wait()
            if self.config.circuit_breaker_enabled and not self._circuit_breakers.for_host(host).should_allow():
                logger.info("Skipping linked CSS for %s: circuit_breaker_open", stylesheet_url)
                return [], {}
            host_sem = self._host_semaphore(host)
            if host_sem is not None:
                await host_sem.acquire()
            try:
                response = await self._fetch_for_purpose(stylesheet_url, "initial")
            finally:
                if host_sem is not None:
                    host_sem.release()
            if response.status < 200 or response.status >= 300 or response.body_truncated:
                return [], {}
            headers_lower = {key.lower(): value for key, value in response.headers.items()}
            if not css_content_type_supported(headers_lower.get("content-type"), response.url):
                logger.info("Skipping non-CSS stylesheet resource: %s", stylesheet_url)
                return [], {}
            source = response.body[: self.config.max_css_bytes].decode("utf-8", errors="replace")
            rejection_counts: dict[str, int] = {}
            tokens = await asyncio.to_thread(
                scan_css_tokens,
                source,
                max_tokens=self.config.max_css_candidates_per_page,
                rejection_counts=rejection_counts,
            )
            if self.config.circuit_breaker_enabled:
                self._circuit_breakers.for_host(host).record_success()
            return tokens, rejection_counts
        except RunBudgetExhausted:
            return [], {}
        except Exception as exc:  # noqa: BLE001 - linked CSS discovery is best-effort
            logger.warning("Linked CSS discovery failed for %s: %s", stylesheet_url, type(exc).__name__)
            return [], {}

    async def _css_tokens_for_resource(self, stylesheet_url: str) -> tuple[list[CssToken], dict[str, int]]:
        task = self._css_token_tasks.get(stylesheet_url)
        if task is None:
            task = asyncio.create_task(self._fetch_and_scan_css(stylesheet_url))
            self._css_token_tasks[stylesheet_url] = task
        return await task

    async def _discover_css_urls(
        self,
        *,
        document_url: str,
        inline_css: list[InlineCss],
        external_stylesheets: list[str],
    ) -> tuple[list[CssUrlCandidate], dict[str, int]]:
        limit = self.config.max_css_candidates_per_page
        candidates: list[CssUrlCandidate] = []
        rejection_counts: dict[str, int] = {}
        for inline in inline_css:
            tokens = await asyncio.to_thread(
                scan_css_tokens,
                inline.source,
                max_tokens=limit,
                rejection_counts=rejection_counts,
            )
            candidates.extend(
                resolve_css_tokens(
                    tokens,
                    document_url,
                    source_kind=inline.source_kind,
                    stylesheet_source=f"{document_url}#{inline.source_kind}-{inline.index}",
                    style_index=inline.index,
                )
            )
            if len(candidates) >= limit:
                return candidates[:limit], rejection_counts

        queue: list[tuple[str, int]] = [(url, 0) for url in external_stylesheets]
        seen_stylesheets: set[str] = set()
        fetched = 0
        while queue and fetched < self.config.max_css_files_per_page and len(candidates) < limit:
            stylesheet_url, depth = queue.pop(0)
            if stylesheet_url in seen_stylesheets or not self._javascript_resource_in_scope(
                stylesheet_url, document_url
            ):
                continue
            seen_stylesheets.add(stylesheet_url)
            fetched += 1
            tokens, resource_rejections = await self._css_tokens_for_resource(stylesheet_url)
            for reason, count in resource_rejections.items():
                rejection_counts[reason] = rejection_counts.get(reason, 0) + count
            resolved = resolve_css_tokens(
                tokens,
                stylesheet_url,
                source_kind="external_stylesheet",
                stylesheet_source=stylesheet_url,
                style_index=None,
            )
            candidates.extend(resolved)
            if depth < self.config.max_css_import_depth:
                for candidate in resolved:
                    if candidate.token_kind == "import" and candidate.url not in seen_stylesheets:
                        queue.append((candidate.url, depth + 1))

        merged: dict[tuple[str, str, str, int | None, str], CssUrlCandidate] = {}
        for candidate in candidates[:limit]:
            key = (
                candidate.url,
                candidate.source_kind,
                candidate.stylesheet_source,
                candidate.style_index,
                candidate.token_kind,
            )
            prior = merged.get(key)
            if prior is None:
                merged[key] = candidate
            else:
                prior.occurrence_count += candidate.occurrence_count
        return list(merged.values())[:limit], rejection_counts

    def _host_semaphore(self, host: str) -> asyncio.Semaphore | None:
        """Return a per-host concurrency semaphore, or None when unlimited."""
        limit = self.config.per_host_concurrency
        if limit <= 0:
            return None
        if host not in self._host_semaphores:
            self._host_semaphores[host] = asyncio.Semaphore(limit)
        return self._host_semaphores[host]

    def _skip_result(self, url: str, reason: str, *, allowed_by_robots: bool | None = None) -> CrawlResult:
        return CrawlResult(
            requested_url=url,
            final_url=url,
            status=0,
            headers={},
            content_type=None,
            fetch_backend=self.config.backend,
            extracted=None,
            raw_html=None,
            allowed_by_robots=(
                allowed_by_robots
                if allowed_by_robots is not None
                else (True if self.config.respect_robots_txt else None)
            ),
            skip_reason=reason,
            static_link_inventory={
                "version": "static-anchor-inventory/1",
                "state": "unavailable",
                "reason": reason,
                "destinations": [],
                "extraction_cap": 5000,
                "truncated": False,
            },
        )

    def _scope_snapshot(self) -> dict[str, Any] | None:
        """Return the run's canonical scope snapshot, or None without a manifest."""
        predicate = self.config.scope_predicate
        return None if predicate is None else predicate.snapshot()

    async def _apply_budget_summary(self, job: CrawlJobResult) -> None:
        """Copy the engine-owned run records into a portable job result.

        This carries both the terminal budget ledger and the authorisation-scope
        snapshot, so every job that reaches an artifact writer already has them.
        """
        job.authorization_scope = self._scope_snapshot()
        if self._adaptive is not None:
            job.crawl_budget_pressure = self._adaptive.summary()
        if self._run_budget is None:
            return
        snapshot = await self._run_budget.snapshot()
        job.budget_requests_started = snapshot.requests_started
        job.budget_wire_bytes = snapshot.wire_bytes
        job.budget_decoded_bytes = snapshot.decoded_bytes
        job.budget_accounted_bytes = snapshot.accounted_bytes
        job.budget_stop_reason = snapshot.stop_reason

    async def crawl(self, url: str, *, purpose: ScopePurpose = "discovered") -> CrawlResult:
        async with self._semaphore:
            try:
                admission_reason = self.config.url_admission_reason(url, purpose=purpose)
                if admission_reason is not None:
                    # Authorisation-scope refusals keep their own structured
                    # reason (ticket 148); the local path flags keep the
                    # historical ``path_out_of_scope:`` prefix.
                    if admission_reason.startswith("scope_manifest_denied:"):
                        return self._skip_result(url, admission_reason)
                    return self._skip_result(url, f"path_out_of_scope:{admission_reason}")
                if self.config.respect_robots_txt:
                    allowed = await self._robots.is_allowed(url)
                    if not allowed:
                        return self._skip_result(url, "robots_txt_disallow", allowed_by_robots=False)
                    if self.config.honor_robots_crawl_delay:
                        await self._wait_for_host_delay(url)
                await self._rate_limiter.wait()
                host = urlparse(url).netloc.lower()
                if self.config.circuit_breaker_enabled:
                    circuit = self._circuit_breakers.for_host(host)
                    if not circuit.should_allow():
                        return self._skip_result(url, "circuit_breaker_open")
                # Per-host concurrency cap: acquired after skip-checks so
                # rejected requests don't hold slots (ticket-063).
                _host_sem = self._host_semaphore(host)
                if _host_sem is not None:
                    await _host_sem.acquire()
                try:
                    # Prefer the gateway-retry wrapper (ticket 072); fall back to
                    # plain fetch for backends that don't implement it (test fakes,
                    # external backends).
                    if self._adaptive is not None:
                        # Narrower, variable per-host gate inside the fixed cap
                        # (ticket 261): waits out Retry-After pauses and spacing.
                        async with self._adaptive.for_host(host).slot():
                            response = await self._fetch_for_purpose(url, "initial")
                    else:
                        response = await self._fetch_for_purpose(url, "initial")
                finally:
                    if _host_sem is not None:
                        _host_sem.release()

                # Bot-challenge detection + escalate-to-browser (ticket 074).
                # Unresolved challenges hard-stop before extraction/persistence
                # of interstitial HTML as page content (ticket 089).
                challenge_kind = None
                # ``body_truncation_reason`` is set only by the budget-aware
                # guarded path.  Legacy backends keep their prior behaviour for
                # a plain max_response_bytes prefix; this feature must not
                # silently change ordinary crawls.
                body_opaque = response.body_truncated and response.body_truncation_reason is not None
                original_response = response
                if self.config.detect_challenges and not body_opaque:
                    response, challenge_kind = await self._handle_challenge(url, response)
                if self._adaptive is not None and challenge_kind is None:
                    # A bot challenge is not origin load (ticket 181 keeps the
                    # two apart), so only unchallenged responses feed pressure.
                    self._adaptive.for_host(host).record_response(
                        response.status, response.ttfb_seconds, response.headers
                    )
                # Case-insensitive header lookup (Playwright returns lowercase keys)
                headers_lower = {k.lower(): v for k, v in response.headers.items()}
                content_type = headers_lower.get("content-type")
                extracted = None
                raw_html = None
                content_hash_sha256 = None
                content_hash_simhash = None
                content_main_simhash = None
                content_main_word_count = None
                discovered_links: list[DiscoveredLink] = []
                javascript_url_candidates: list[JavaScriptUrlCandidate] = []
                css_url_candidates: list[CssUrlCandidate] = []
                speculative_rejection_counts: dict[str, int] = {}
                render_url_candidates: list[RenderUrlCandidate] = []
                render_discovery_attempted = False
                render_discovery_complete: bool | None = None
                render_discovery_skip_reason: str | None = None
                inline_scripts: list[InlineJavaScript] = []
                external_scripts: list[str] = []
                inline_css: list[InlineCss] = []
                external_stylesheets: list[str] = []
                detected_cms = None
                detected_analytics = None
                custom_data = None
                skip_reason: str | None = None
                if challenge_kind is not None:
                    # Blocked: keep fetch metadata + vendor, never treat the
                    # interstitial as extractable/crawled content.
                    skip_reason = "bot_challenge"
                elif body_opaque:
                    # A prefix is not a document: do not hash, extract, or
                    # discover links from content stopped by either byte cap.
                    skip_reason = "body_truncated"
                elif content_type and "html" in content_type.lower():
                    raw_html = response.text
                    # Large documents are parsed in a worker thread so a
                    # multi-MB page can't stall every in-flight fetch on the
                    # event loop (tickets 060/069).
                    if len(response.text) > _PARSE_OFFLOAD_CHARS:
                        (
                            extracted,
                            discovered_links,
                            inline_scripts,
                            external_scripts,
                            inline_css,
                            external_stylesheets,
                        ) = await asyncio.to_thread(
                            self._parse_and_extract, response.text, response.url, response.headers
                        )
                    else:
                        (
                            extracted,
                            discovered_links,
                            inline_scripts,
                            external_scripts,
                            inline_css,
                            external_stylesheets,
                        ) = self._parse_and_extract(response.text, response.url, response.headers)
                    if self.config.discover_javascript_urls:
                        javascript_url_candidates, js_rejections = await self._discover_javascript_urls(
                            document_url=response.url,
                            inline_scripts=inline_scripts,
                            external_scripts=external_scripts,
                        )
                        for reason, count in js_rejections.items():
                            speculative_rejection_counts[reason] = speculative_rejection_counts.get(reason, 0) + count
                    if self.config.discover_css_urls:
                        css_url_candidates, css_rejections = await self._discover_css_urls(
                            document_url=response.url,
                            inline_css=inline_css,
                            external_stylesheets=external_stylesheets,
                        )
                        for reason, count in css_rejections.items():
                            speculative_rejection_counts[reason] = speculative_rejection_counts.get(reason, 0) + count
                    if self.config.discover_render_urls:
                        if (
                            self.config.backend == "playwright"
                            or response.raw_text is not None
                            or response.observed_requests
                        ):
                            render_discovery_attempted = True
                            if response.raw_text is None:
                                raw_links: list[DiscoveredLink] = []
                                render_discovery_skip_reason = "raw_baseline_unavailable"
                            else:
                                raw_links = extract_links(
                                    response.raw_text,
                                    response.url,
                                    same_host_only=self.config.same_host_only,
                                    allowed_hosts=(
                                        set(self.config.allowed_hosts) if self.config.allowed_hosts else None
                                    ),
                                )
                            render_url_candidates = self._render_candidates(
                                page_url=response.url,
                                raw_links=raw_links,
                                rendered_links=discovered_links,
                                response=response,
                            )
                            render_discovery_complete = (
                                response.raw_text is not None and response.render_settled is not False
                            )
                            if response.render_settled is False:
                                render_discovery_skip_reason = "render_settle_timeout"
                        elif len(discovered_links) > self.config.render_discovery_max_raw_links:
                            render_discovery_skip_reason = "render_gate_too_many_raw_links"
                        elif response.text.lower().count("<script") < self.config.render_discovery_min_scripts:
                            render_discovery_skip_reason = "render_gate_too_few_scripts"
                        elif self.config.max_render_discovery_pages <= 0:
                            render_discovery_skip_reason = "render_budget_disabled"
                        else:
                            (
                                render_url_candidates,
                                render_discovery_complete,
                                render_discovery_skip_reason,
                            ) = await self._run_auxiliary_render_discovery(
                                page_url=response.url,
                                raw_links=discovered_links,
                            )
                            render_discovery_attempted = render_discovery_skip_reason != "render_budget_exhausted"
                    if self.config.enable_content_hashing:
                        content_hash_sha256 = sha256_hash(response.text)
                        content_hash_simhash = simhash64(response.text)
                        content_main_simhash, content_main_word_count = main_content_fingerprint(response.text)

                    # Perform CMS detection if enabled and this is HTML content
                    if self._cms_detector is not None:
                        detected_cms = self._cms_detector.detect(response)

                    # Perform analytics detection if enabled and this is HTML content
                    if self._analytics_detector is not None:
                        detected_analytics = self._analytics_detector.detect(response)

                    # Evaluate custom extraction rules if configured
                    if self._custom_extractor is not None:
                        custom_data = self._custom_extractor.extract(response.text)

                static_link_inventory: dict[str, object] = {
                    "version": "static-anchor-inventory/1",
                    "state": "unavailable",
                    "reason": skip_reason or "not_html_or_successful",
                    "destinations": [],
                    "extraction_cap": 5000,
                    "truncated": False,
                }
                if challenge_kind is None and response.body_truncated:
                    static_link_inventory.update(state="partial", reason="body_truncated", truncated=True)
                elif not self.config.detect_challenges:
                    # A challenge response can be a 200 HTML page. Without the
                    # detector, an empty interstitial must never certify that
                    # the requested source page has no matching anchors.
                    static_link_inventory["reason"] = "challenge_detection_disabled"
                elif challenge_kind is None and response.status == 206:
                    # A partial-content response is not a complete
                    # representation even when the transport read all bytes.
                    static_link_inventory.update(state="partial", reason="partial_content", truncated=True)
                elif (
                    challenge_kind is None
                    and response.status == 200
                    and raw_html is not None
                    and (content_type or "").split(";", 1)[0].strip().lower() == "text/html"
                ):
                    if (
                        type(self.backend) not in (AiohttpBackend, CurlCffiBackend)
                        or self.config.backend == "playwright"
                        or response is not original_response
                    ):
                        static_link_inventory["reason"] = "raw_baseline_unavailable"
                    else:
                        static_link_inventory = await asyncio.to_thread(
                            extract_static_anchor_inventory, response.text, response.url
                        )

                browser_runtime = self._build_browser_runtime()
                result = CrawlResult(
                    requested_url=response.requested_url,
                    final_url=response.url,
                    status=response.status,
                    headers=response.headers,
                    content_type=content_type,
                    fetch_backend=self.config.backend,
                    extracted=extracted,
                    raw_html=raw_html,
                    render_raw_html=(
                        response.raw_text
                        if self.config.capture_render_baseline and self.config.backend == "playwright"
                        else None
                    ),
                    render_settled=(response.render_settled if self.config.backend == "playwright" else None),
                    render_baseline_truncated=(
                        response.raw_text_truncated
                        if self.config.capture_render_baseline and self.config.backend == "playwright"
                        else False
                    ),
                    body_truncated=response.body_truncated,
                    wire_bytes=response.wire_bytes,
                    decoded_bytes=response.decoded_bytes,
                    accounted_bytes=response.accounted_bytes,
                    body_truncation_reason=response.body_truncation_reason,
                    content_hash_sha256=content_hash_sha256,
                    content_hash_simhash=content_hash_simhash,
                    content_main_simhash=content_main_simhash,
                    content_main_word_count=content_main_word_count,
                    discovered_links=discovered_links,
                    javascript_url_candidates=javascript_url_candidates,
                    css_url_candidates=css_url_candidates,
                    speculative_rejection_counts=speculative_rejection_counts,
                    render_url_candidates=render_url_candidates,
                    render_discovery_attempted=render_discovery_attempted,
                    render_discovery_complete=render_discovery_complete,
                    render_discovery_skip_reason=render_discovery_skip_reason,
                    static_link_inventory=static_link_inventory,
                    allowed_by_robots=True if self.config.respect_robots_txt else None,
                    skip_reason=skip_reason,
                    challenge=challenge_kind,
                    detected_cms=detected_cms,
                    detected_analytics=detected_analytics,
                    browser_runtime=browser_runtime,
                    ttfb_seconds=response.ttfb_seconds,
                    total_duration_seconds=response.elapsed_seconds,
                    custom_data=custom_data,
                    lcp_ms=response.lcp_ms,
                    cls=response.cls,
                    inp_ms=response.inp_ms,
                    redirect_chain=response.redirect_chain,
                    observed_requests=list(response.observed_requests),
                    render_link_observations=list(response.render_link_observations),
                    render_link_capture=(dict(response.render_link_capture) if response.render_link_capture else None),
                    render_image_observations=list(response.render_image_observations),
                    render_image_capture=(
                        dict(response.render_image_capture) if response.render_image_capture else None
                    ),
                )
                if self.config.circuit_breaker_enabled:
                    circuit = self._circuit_breakers.for_host(host)
                    if response.status >= 500 or response.status == 429:
                        self._record_breaker_failure(circuit, host, f"http_{response.status}")
                    else:
                        circuit.record_success()
            except ScopeManifestDenied as exc:
                # No request was made, so this is neither an HTTP failure nor a
                # circuit-breaker event (ticket 148). Record the structured
                # scope reason instead.
                logger.warning(
                    "Scope manifest denied %s (%s) — no request was made",
                    exc.url,
                    exc.reason,
                    extra={"event": "scope_manifest_denied", "url": exc.url, "reason": exc.reason},
                )
                return self._skip_result(url, f"scope_manifest_denied:{exc.reason}")
            except DestinationRejection as exc:
                # The destination guard denied the address before a socket was
                # opened (ticket 149), so like a scope denial this is neither an
                # HTTP failure nor a circuit-breaker event. Recording it as a
                # fetch error would let a guarded host's denials open the
                # breaker for a site that never refused anything.
                logger.warning(
                    "Destination guard denied %s (%s) — no request was made",
                    url,
                    exc.reason,
                    extra={"event": "destination_denied", "url": url, "reason": exc.reason},
                )
                return self._skip_result(url, f"destination_denied:{exc.reason}")
            except RunBudgetExhausted as exc:
                # Admission exhaustion is an expected partial terminal result,
                # not a failed fetch or a circuit-breaker event.
                return self._skip_result(url, f"budget_exhausted:{exc.reason}")
            except Exception as exc:
                host = urlparse(url).netloc.lower()
                logger.warning("fetch_error for %s: %s: %s", url, type(exc).__name__, exc)
                if self._adaptive is not None:
                    self._adaptive.for_host(host).record_fetch_error(type(exc).__name__)
                if self.config.circuit_breaker_enabled:
                    circuit = self._circuit_breakers.for_host(host)
                    self._record_breaker_failure(circuit, host, f"fetch_error:{type(exc).__name__}")
                return self._skip_result(url, f"fetch_error:{type(exc).__name__}")
            # Persist OUTSIDE the fetch try-block: a database error must never
            # masquerade as a fetch error or discard a successfully-fetched page.
            if self.store is not None:
                await self._persist_with_retry(result)
            return result

    async def _persist_with_retry(self, result: CrawlResult, *, max_attempts: int = 5) -> None:
        """Persist a fetched page, retrying on transient write contention.

        Concurrent persists can hit PostgreSQL deadlocks / serialization
        failures on shared lookup-table upserts. We back off and retry; on final
        failure we record ``persist_error`` on the result rather than losing the
        page (its fetched data is still returned and saved)."""
        import asyncpg

        assert self.store is not None
        for attempt in range(max_attempts):
            try:
                await self.store.persist(result)
                return
            except (asyncpg.DeadlockDetectedError, asyncpg.SerializationError) as exc:
                if attempt + 1 >= max_attempts:
                    result.persist_error = type(exc).__name__
                    logger.warning(
                        "Persist failed for %s after %d attempts: %s — page data retained",
                        result.final_url,
                        max_attempts,
                        result.persist_error,
                        extra={
                            "event": "persist_error",
                            "url": result.final_url,
                            "persist_error": result.persist_error,
                            "attempts": max_attempts,
                        },
                    )
                    return
                await asyncio.sleep(0.05 * (2**attempt))
            except Exception as exc:  # noqa: BLE001 - persistence must not lose the page
                result.persist_error = type(exc).__name__
                logger.warning(
                    "Persist failed for %s: %s — page data retained in results",
                    result.final_url,
                    result.persist_error,
                    extra={
                        "event": "persist_error",
                        "url": result.final_url,
                        "persist_error": result.persist_error,
                    },
                )
                return

    async def crawl_many(self, urls: Iterable[str], *, save_to: str | None = None) -> list[CrawlResult]:
        """Crawl *urls* with a continuous worker pool (ticket-061).

        Results are returned in input order regardless of completion order.
        The worker limit shrinks under memory pressure via _current_worker_limit().
        """
        url_list = list(urls)
        if not url_list:
            return []
        await self._calibrate_adaptive_rate(url_list)
        # Slot results by original index to preserve input order.
        ordered: list[CrawlResult | None] = [None] * len(url_list)
        in_flight: dict[asyncio.Task, int] = {}  # task → url_list index
        pending_indices = list(range(len(url_list)))
        # List mode has no frontier retry, so with adaptive rate on a 429/503
        # is re-queued (the host gate holds it back) instead of dropped.
        pressure_retries: dict[int, int] = {}

        while pending_indices or in_flight:
            # Honour request_stop(): drain in-flight, schedule nothing new
            # (ticket-069, parity with crawl_open's ticket-064 behaviour).
            budget_exhausted = (
                self._run_budget is not None and (await self._run_budget.snapshot()).stop_reason is not None
            )
            if not self._stop_requested and not budget_exhausted:
                fill_n = max(0, self._current_worker_limit() - len(in_flight))
                while fill_n > 0 and pending_indices:
                    idx = pending_indices.pop(0)
                    task = asyncio.create_task(self.crawl(url_list[idx]))
                    in_flight[task] = idx
                    fill_n -= 1

            if not in_flight:
                break

            done, _ = await asyncio.wait(set(in_flight.keys()), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                idx = in_flight.pop(task)
                result = task.result()
                if (
                    self._adaptive is not None
                    and result.status in PRESSURE_STATUSES
                    and pressure_retries.get(idx, 0) < self.config.frontier_max_retries
                ):
                    pressure_retries[idx] = pressure_retries.get(idx, 0) + 1
                    self._adaptive_retry_attempts += 1
                    pending_indices.insert(0, idx)
                    continue
                ordered[idx] = result

        results = [r for r in ordered if r is not None]
        if save_to:
            job = CrawlJobResult(
                mode="list",
                seed_urls=url_list,
                results=results,
                retry_attempts=self._adaptive_retry_attempts,
                interrupted=self._stop_requested,
                javascript_url_candidate_count=sum(len(result.javascript_url_candidates) for result in results),
                css_url_candidate_count=sum(len(result.css_url_candidates) for result in results),
                render_url_candidate_count=sum(len(result.render_url_candidates) for result in results),
                render_discovery_attempt_count=sum(result.render_discovery_attempted for result in results),
            )
            await self._apply_budget_summary(job)
            await self._save_results(job, save_to)
        return results

    async def _enqueue_frontier(
        self,
        frontier_data: list,
        *,
        source: str | None = None,
        source_detail: str | None = None,
    ) -> int:
        """Enqueue frontier rows, applying the --refresh-days staleness filter
        (ticket 080). URLs already fetched successfully within the window are
        dropped and counted, so a periodic re-run only refetches what aged out.
        """
        if self.config.refresh_days > 0 and frontier_data and self.store is not None:
            import time as _time

            cutoff = int(_time.time()) - self.config.refresh_days * 86400
            fresh = await self.store.urls_fetched_since([item[0] for item in frontier_data], cutoff)
            if fresh:
                before = len(frontier_data)
                frontier_data = [item for item in frontier_data if item[0] not in fresh]
                self._refresh_skipped += before - len(frontier_data)
        if not frontier_data or self.store is None:
            return 0
        return await self.store.enqueue_frontier(frontier_data, source=source, source_detail=source_detail)

    async def _register_list_run(self, seed_urls: list[str], run_id: str | None) -> str | None:
        """Give a list crawl its own run, so its snapshots are reportable (B8)."""
        create_run = getattr(self.store, "create_crawl_run", None)
        if create_run is None:
            return None
        selected = run_id or _new_crawl_run_id()
        get_run = getattr(self.store, "get_crawl_run", None)
        if get_run is not None and await get_run(selected) is not None:
            raise CrawlRunSelectionError(f"crawl run already exists: {selected}; choose a new --crawl-run-id")
        snapshot = _crawl_run_config_snapshot(self.config, seed_urls)
        try:
            await create_run(
                selected,
                seed_urls=seed_urls,
                config_hash=_crawl_run_config_hash(snapshot),
                config={**snapshot, "collected_features": _collected_features(self.config)},
                status="running",
                mode="list",
            )
        except ValueError as exc:
            raise CrawlRunSelectionError(str(exc)) from exc
        logger.info("Starting list crawl run %s", selected)
        return selected

    async def crawl_list(
        self, urls: Iterable[str], *, save_to: str | None = None, run_id: str | None = None
    ) -> CrawlJobResult:
        seed_urls = list(dict.fromkeys(normalize_empty_path(url) for url in urls))
        self._log_browser_runtime()
        list_run_id = await self._register_list_run(seed_urls, run_id)
        try:
            results = await self.crawl_many(seed_urls, save_to=None)
        except BaseException:
            if list_run_id is not None:
                await self._set_crawl_run_status(list_run_id, "failed")
            raise
        job = CrawlJobResult(
            mode="list",
            seed_urls=seed_urls,
            results=results,
            saved_to=save_to,
            retry_attempts=self._adaptive_retry_attempts,
            interrupted=self._stop_requested,
            javascript_url_candidate_count=sum(len(result.javascript_url_candidates) for result in results),
            css_url_candidate_count=sum(len(result.css_url_candidates) for result in results),
            render_url_candidate_count=sum(len(result.render_url_candidates) for result in results),
            render_discovery_attempt_count=sum(result.render_discovery_attempted for result in results),
        )
        await self._apply_budget_summary(job)
        if list_run_id is not None:
            job.run_id = list_run_id
            job.crawl_run_status = (
                "interrupted"
                if job.interrupted
                else "partial_budget_exhausted"
                if job.budget_stop_reason is not None
                else "complete_with_errors"
                if job.persist_error_count
                else "complete"
            )
            await self._set_crawl_run_status(list_run_id, job.crawl_run_status)
        if job.persist_error_count:
            logger.warning(
                "Crawl persistence incomplete: %d failure(s), durability=%s, urls=%s",
                job.persist_error_count,
                job.durability,
                job.persist_failed_urls[:20],
                extra={
                    "event": "persist_summary",
                    "persist_error_count": job.persist_error_count,
                    "persist_failed_urls": job.persist_failed_urls,
                    "durability": job.durability,
                },
            )
        if save_to:
            await self._save_results(job, save_to)
        return job

    def _sitemap_url_reject_reason(
        self,
        url: str,
        seeds: list[str],
        *,
        check_path: bool = True,
    ) -> str | None:
        """Return a provenance detail when *url* must not be fetched/enqueued.

        Rejects unsupported schemes, malformed URLs, credential-bearing URLs,
        host-scope violations, and (when *check_path*) path exclusions
        (ticket 087).
        """
        try:
            parsed = urlparse(url)
            hostname = parsed.hostname
            _ = parsed.port  # urllib validates port syntax lazily.
        except ValueError:
            return "malformed_url"
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not hostname:
            if parsed.scheme and parsed.scheme not in {"http", "https"}:
                return "unsupported_scheme"
            return "malformed_url"
        if any(ch.isspace() or ord(ch) < 32 for ch in hostname):
            return "malformed_url"
        if parsed.username is not None or parsed.password is not None:
            return "credential_url"
        if self.config.same_host_only and not self.config.is_host_allowed(url, seeds):
            return "host_out_of_scope"
        if check_path:
            # Sitemap locs and their hreflang alternates are ordinary page
            # candidates: they take the shared admission decision, which
            # includes the authorisation-scope predicate.
            return self.config.url_admission_reason(url, purpose="discovered")
        # Sitemap documents and sitemap indexes are not page candidates, so the
        # local path flags do not apply to them — but the scope manifest does.
        return self.config.scope_denial_reason(url, purpose="sitemap")

    async def _bounded_fetch_response(self, url: str, on_skip: Callable[[str], None] | None = None):
        """Fetch *url* under the same politeness controls as page crawls.

        Honours global concurrency, crawl-delay, rate limiting, per-host
        concurrency, circuit breaking, resilient/proxy retries, response
        caps (via the backend), and challenge handling (ticket 087).
        Returns None when the fetch is skipped or fails. *on_skip*, when
        given, receives a short machine-readable reason for that None (for
        example ``timeout:ReadTimeout`` or ``challenge:cloudflare``) so a
        caller can record why the response is unknown (ticket 410).
        """
        from .models import FetchResponse

        def skipped(reason: str) -> None:
            if on_skip is not None:
                on_skip(reason)

        async with self._semaphore:
            try:
                if self.config.respect_robots_txt and self.config.honor_robots_crawl_delay:
                    await self._wait_for_host_delay(url)
                await self._rate_limiter.wait()
                host = urlparse(url).netloc.lower()
                if self.config.circuit_breaker_enabled:
                    circuit = self._circuit_breakers.for_host(host)
                    if not circuit.should_allow():
                        logger.info("Skipping sitemap fetch for %s: circuit_breaker_open", url)
                        skipped("circuit_breaker_open")
                        return None
                host_sem = self._host_semaphore(host)
                if host_sem is not None:
                    await host_sem.acquire()
                try:
                    response = await self._fetch_for_purpose(url, "sitemap")
                finally:
                    if host_sem is not None:
                        host_sem.release()

                challenge_kind = None
                if self.config.detect_challenges:
                    response, challenge_kind = await self._handle_challenge(url, response)
                if challenge_kind is not None:
                    logger.warning(
                        "Skipping sitemap fetch for %s: bot challenge (%s)",
                        url,
                        challenge_kind,
                    )
                    if self.config.circuit_breaker_enabled:
                        circuit = self._circuit_breakers.for_host(host)
                        self._record_breaker_failure(circuit, host, f"challenge:{challenge_kind}")
                    skipped(f"challenge:{challenge_kind}")
                    return None

                if response.body_truncated:
                    logger.warning(
                        "Skipping truncated sitemap fetch for %s: %s",
                        url,
                        response.body_truncation_reason or "max_response_bytes",
                    )
                    skipped(f"truncated:{response.body_truncation_reason or 'max_response_bytes'}")
                    return None

                if self.config.circuit_breaker_enabled:
                    circuit = self._circuit_breakers.for_host(host)
                    if response.status >= 500 or response.status == 429:
                        self._record_breaker_failure(circuit, host, f"http_{response.status}")
                    else:
                        circuit.record_success()
                if not isinstance(response, FetchResponse):
                    skipped("no_response")
                    return None
                return response
            except ScopeManifestDenied as exc:
                # A sitemap document or one of its redirect hops left the
                # manifest. No request reached the network for the denied URL,
                # so the circuit breaker must not see it as a host failure.
                logger.warning(
                    "Scope manifest denied auxiliary fetch %s (%s) — no request was made",
                    exc.url,
                    exc.reason,
                    extra={"event": "scope_manifest_denied", "url": exc.url, "reason": exc.reason},
                )
                skipped(f"scope_manifest_denied:{exc.reason}")
                return None
            except DestinationRejection as exc:
                # Same reasoning as the page path: an auxiliary fetch denied
                # before its socket opened is not a host failure (ticket 149).
                logger.warning(
                    "Destination guard denied auxiliary fetch %s (%s) — no request was made",
                    url,
                    exc.reason,
                    extra={"event": "destination_denied", "url": url, "reason": exc.reason},
                )
                skipped(f"destination_denied:{exc.reason}")
                return None
            except Exception as exc:
                host = urlparse(url).netloc.lower()
                logger.warning("sitemap fetch_error for %s: %s: %s", url, type(exc).__name__, exc)
                if self.config.circuit_breaker_enabled:
                    circuit = self._circuit_breakers.for_host(host)
                    self._record_breaker_failure(circuit, host, f"fetch_error:{type(exc).__name__}")
                timed_out = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.casefold()
                skipped(f"{'timeout' if timed_out else 'fetch_error'}:{type(exc).__name__}")
                return None

    def _scope_purpose(self, purpose: ConnectionPurpose) -> ScopePurpose:
        """Translate a connection purpose into the authorisation URL class."""
        if purpose == "initial":
            return "discovered"
        if purpose == "redirect":
            return "redirect"
        if purpose == "robots":
            return "robots"
        return "sitemap"

    def _assert_in_scope(self, url: str, purpose: ScopePurpose) -> None:
        """Apply the compiled scope predicate before any network activity."""
        predicate = self.config.scope_predicate
        if predicate is not None:
            predicate.require(url, purpose=purpose)

    def _assert_response_in_scope(self, response, purpose: ScopePurpose) -> None:
        """Apply the same predicate to a response's redirect chain and final URL.

        Backends that let their HTTP client follow redirects internally cannot
        be stopped mid-chain, so the chain is re-checked as soon as it becomes
        visible. A hop outside the manifest still fails the fetch: the result is
        discarded rather than recorded as page content, and the operator sees a
        scope denial rather than a successful crawl of an unattested origin.

        The guarded Portal path follows redirects manually and therefore refuses
        an out-of-scope hop before its connection is opened; this check is the
        safety net for every other backend.
        """
        predicate = self.config.scope_predicate
        if predicate is None or response is None:
            return
        for hop in getattr(response, "redirect_chain", None) or []:
            hop_url = hop.get("url") if isinstance(hop, dict) else None
            if isinstance(hop_url, str) and hop_url:
                predicate.require(hop_url, purpose="redirect")
        final_url = getattr(response, "url", None)
        if isinstance(final_url, str) and final_url:
            requested = getattr(response, "requested_url", None)
            predicate.require(final_url, purpose=purpose if final_url == requested else "redirect")

    async def _fetch_for_purpose(self, url: str, purpose: ConnectionPurpose):
        """Route guarded call sites through the Portal-aware backend API.

        This is the engine's single outbound-fetch boundary: page fetches,
        sitemap documents, and guarded robots.txt resolutions all pass through
        it. The compiled scope predicate is therefore applied here once, before
        the backend is reached, rather than at each individual call site.
        """
        scope_purpose = self._scope_purpose(purpose)
        self._assert_in_scope(url, scope_purpose)
        response = await self._fetch_unscoped(url, purpose)
        self._assert_response_in_scope(response, scope_purpose)
        return response

    def _get_document_backend(self) -> AiohttpBackend | None:
        """Return the HTTP backend for robots.txt and sitemaps on Playwright runs."""
        if not isinstance(self.backend, PlaywrightBackend):
            return None
        if self._document_backend is None:
            import dataclasses

            overrides: dict[str, Any] = {"backend": "aiohttp"}
            # A managed Obscura CDP browser egresses through obscura_proxy in
            # preference to the general proxy (PlaywrightBackend.
            # _start_managed_obscura); send the documents the same way.
            if self.config.obscura_enabled and self.config.obscura_managed and self.config.obscura_proxy:
                overrides.update(proxy=self.config.obscura_proxy, proxies=[], proxy_auth="")
            self._document_backend = AiohttpBackend(dataclasses.replace(self.config, **overrides))
        return self._document_backend

    async def _fetch_unscoped(self, url: str, purpose: ConnectionPurpose):
        """Perform the backend fetch itself, after admission has been decided."""
        if purpose in ("robots", "sitemap"):
            document_backend = self._get_document_backend()
            if document_backend is not None:
                return await document_backend.fetch_for_purpose(url, purpose)
        if self.config.portal_connection_policy is not None or self.config.destination_guard == "pinned":
            fetch_for_purpose = getattr(self.backend, "fetch_for_purpose", None)
            if fetch_for_purpose is None:
                raise RuntimeError("A connection policy requires a policy-aware backend")
            return await fetch_for_purpose(url, purpose)
        fetch_resilient = getattr(self.backend, "fetch_resilient", None)
        if fetch_resilient is not None:
            return await fetch_resilient(url)
        return await self.backend.fetch(url)

    async def _remaining_frontier_budget(self, limit: int) -> int | None:
        """Return remaining run-global frontier slots, or None when unlimited."""
        if limit <= 0 or self.store is None:
            return None
        queued_count, pending_count, done_count = await self.store.frontier_stats()
        return max(0, limit - (queued_count + pending_count + done_count))

    async def _record_sitemap_rejects(self, rejects: list[tuple[str, str]]) -> None:
        """Record rejected sitemap URLs as provenance without consuming frontier budget."""
        if not rejects or self.store is None:
            return
        # Preserve first-seen detail per URL.
        by_url: dict[str, str] = {}
        for url, detail in rejects:
            by_url.setdefault(url, detail)
        await self.store.record_sources_bulk(list(by_url.items()), source="sitemap")

    async def _discover_and_enqueue_sitemaps(
        self,
        seeds: list[str],
        limit: int,
    ) -> tuple[list[tuple[str, int, str | None, float]], bool, bool, int]:
        """Fetch robots.txt + well-known sitemaps, parse them, enqueue URLs.

        Applies the same host-scope, URL-safety, frontier-budget, and
        politeness controls as ordinary link discovery (ticket 087).
        """
        sitemap_urls: list[tuple[str, str]] = []
        parser = SitemapParser()
        rejects: list[tuple[str, str]] = []
        limited = False
        failed = False
        rejected_declared_sources: set[str] = set()
        for seed in seeds:
            # 1. robots.txt sitemap directives
            robots_sitemaps = await self._robots.sitemaps(seed)
            robots_failed = getattr(self._robots, "sitemap_source_failed", None)
            if callable(robots_failed) and robots_failed(seed):
                failed = True
            for sm in robots_sitemaps:
                sitemap_urls.append((sm, "robots_sitemap"))
            # 2. well-known paths
            for candidate in discover_sitemap_paths(seed):
                sitemap_urls.append((candidate, "sitemap"))

        # Deduplicate while preserving order; drop out-of-scope sitemap docs
        # before any fetch (ticket 087).
        seen: dict[str, int] = {}
        unique_sitemaps: list[tuple[str, str]] = []
        for sm_url, source_kind in sitemap_urls:
            if sm_url in seen:
                if source_kind == "robots_sitemap":
                    unique_sitemaps[seen[sm_url]] = (sm_url, source_kind)
                continue
            reason = self._sitemap_url_reject_reason(sm_url, seeds, check_path=False)
            if reason is not None:
                # A rejected declaration was not read. Track it separately
                # from fetch failures, including intentional scope exclusions.
                if source_kind == "robots_sitemap":
                    rejected_declared_sources.add(sm_url)
                rejects.append((sm_url, reason))
                continue
            seen[sm_url] = len(unique_sitemaps)
            unique_sitemaps.append((sm_url, source_kind))

        all_page_urls: list[tuple[str, str]] = []  # (url, detail=sitemap_url)
        # Count page locs once across all sitemap documents before applying the
        # frontier budget. A sitemap index can repeat a shard and individual
        # urlsets commonly repeat locs; letting those duplicates into
        # ``all_page_urls`` would spend slots that the frontier later rejects.
        # Seeds are already in the frontier and consume budget there. Do not
        # reserve a second slot when a sitemap lists one of them.
        seen_page_urls: set[str] = set(seeds)
        seed_sources: list[tuple[str, str]] = []
        seed_hreflang_seen: set[str] = set()
        hreflang_data: list[tuple[str, list]] = []  # (page_url, hreflang_links)
        page_budget = await self._remaining_frontier_budget(limit)

        # BFS over sitemap indexes — fetch each level's shards concurrently
        # rather than one at a time to speed up large sitemap hierarchies
        # (ticket-065). Fetches go through the bounded request path (ticket 087).
        current_level = [(sm_url, source_kind, 0) for sm_url, source_kind in unique_sitemaps]
        fetched: set[str] = set()
        while current_level:
            if page_budget is not None and len(all_page_urls) >= page_budget:
                limited = True
                break
            if any(
                sm_url not in fetched and depth > self.config.sitemap_max_depth for sm_url, _, depth in current_level
            ):
                limited = True
            # Filter out already-fetched or too-deep items.
            to_fetch_now = [
                (sm_url, source_kind, depth)
                for sm_url, source_kind, depth in current_level
                if sm_url not in fetched and depth <= self.config.sitemap_max_depth
            ]
            for sm_url, _, _ in to_fetch_now:
                fetched.add(sm_url)
            if not to_fetch_now:
                break

            # Fetch all shards at this BFS level concurrently.
            fetch_limit = max(1, self._current_worker_limit())
            next_level: list[tuple[str, str, int]] = []

            from .models import FetchResponse as _FetchResponse

            async def _fetch_one(
                sm_url: str, source_kind: str, depth: int
            ) -> tuple[str, str, int, _FetchResponse | None]:
                response = await self._bounded_fetch_response(sm_url)
                return (sm_url, source_kind, depth, response)

            # Process in bounded batches to respect worker limit.
            for i in range(0, len(to_fetch_now), fetch_limit):
                if page_budget is not None and len(all_page_urls) >= page_budget:
                    limited = True
                    break
                batch = to_fetch_now[i : i + fetch_limit]
                batch_results = await asyncio.gather(*[_fetch_one(sm_url, sk, depth) for sm_url, sk, depth in batch])
                for sm_url, source_kind, depth, response in batch_results:
                    if response is None:
                        failed = True
                        continue
                    if response.status != 200:
                        # A guessed source is absent only for 404 or 410.
                        # Access denial, redirects, throttling and server
                        # errors leave its contents unknown, not absent.
                        if source_kind == "robots_sitemap" or depth > 0 or response.status not in {404, 410}:
                            failed = True
                        continue
                    try:
                        doc = parser.parse(sm_url, response.body, response.headers.get("Content-Type"))
                    except Exception as exc:
                        # A single malformed/truncated sitemap must not abort the
                        # whole crawl; skip it and continue with the others.
                        logger.warning("Skipping unparseable sitemap %s: %s", sm_url, exc)
                        failed = True
                        continue
                    if doc.incomplete:
                        failed = True
                    if doc.kind == "sitemap_index":
                        for child in doc.children:
                            if child in fetched:
                                continue
                            reason = self._sitemap_url_reject_reason(child, seeds, check_path=False)
                            if reason is not None:
                                # An index explicitly names its child. Keep
                                # rejected documents distinct from fetch errors.
                                rejected_declared_sources.add(child)
                                if reason in {"malformed_url", "unsupported_scheme", "credential_url"}:
                                    failed = True
                                rejects.append((child, reason))
                                continue
                            next_level.append((child, source_kind, depth + 1))
                    else:
                        if len(doc.urls) > self.config.sitemap_max_urls:
                            limited = True
                        for su in doc.urls[: self.config.sitemap_max_urls]:
                            reason = self._sitemap_url_reject_reason(su.loc, seeds, check_path=True)
                            if reason is not None:
                                if reason in {"malformed_url", "unsupported_scheme", "credential_url"}:
                                    failed = True
                                rejects.append((su.loc, reason))
                                continue
                            if su.loc in seen_page_urls:
                                if su.loc in seeds:
                                    seed_sources.append((su.loc, sm_url))
                                    if su.loc not in seed_hreflang_seen:
                                        seed_hreflang_seen.add(su.loc)
                                        kept_hreflang = []
                                        for hl in su.hreflang_links:
                                            hl_reason = self._sitemap_url_reject_reason(hl.href, seeds, check_path=True)
                                            if hl_reason is not None:
                                                rejects.append((hl.href, hl_reason))
                                            else:
                                                kept_hreflang.append(hl)
                                        if kept_hreflang:
                                            hreflang_data.append((su.loc, kept_hreflang))
                                continue
                            seen_page_urls.add(su.loc)
                            if page_budget is not None and len(all_page_urls) >= page_budget:
                                limited = True
                                break
                            all_page_urls.append((su.loc, sm_url))
                            if su.hreflang_links:
                                kept_hreflang = []
                                for hl in su.hreflang_links:
                                    hl_reason = self._sitemap_url_reject_reason(hl.href, seeds, check_path=True)
                                    if hl_reason is not None:
                                        rejects.append((hl.href, hl_reason))
                                        continue
                                    kept_hreflang.append(hl)
                                if kept_hreflang:
                                    hreflang_data.append((su.loc, kept_hreflang))

            current_level = next_level

        await self._record_sitemap_rejects(rejects)

        # Enqueue under the active run's remaining frontier budget (ticket 087).
        frontier_data: list[tuple[str, int, str | None, float]] = [
            (url, 0, None, self._priority_score(url, 0)) for url, _sm_url in all_page_urls
        ]
        remaining = await self._remaining_frontier_budget(limit)
        if remaining is not None:
            if len(frontier_data) > remaining:
                limited = True
            frontier_data = frontier_data[:remaining]
        enqueued_urls = {item[0] for item in frontier_data}

        if frontier_data:
            await self._enqueue_frontier(
                frontier_data,
                source="sitemap",
                source_detail=None,
            )
            in_scope_pairs = [(url, sm_url) for url, sm_url in all_page_urls if url in enqueued_urls]
            if in_scope_pairs:
                await self.store.record_sources_bulk(in_scope_pairs, source="sitemap")
        if seed_sources:
            await self.store.record_sources_bulk(seed_sources, source="sitemap")

        # Persist hreflang from sitemap in one bulk call (ticket-065).
        if hreflang_data and self.store is not None:
            await self.store.persist_sitemap_hreflang_bulk(hreflang_data)

        return frontier_data, limited, failed, len(rejected_declared_sources)

    def _log_scope_manifest(self) -> None:
        """Log the active manifest by reference and digest, never by contents."""
        predicate = self.config.scope_predicate
        if predicate is None:
            return
        logger.info(
            "%s",
            describe_manifest(predicate.manifest),
            extra={
                "event": "scope_manifest_active",
                "authorization_reference": predicate.manifest.authorization_reference,
                "scope_manifest_digest": predicate.digest,
            },
        )

    def _log_browser_runtime(self) -> None:
        self._log_scope_manifest()
        runtime = self._build_browser_runtime()
        if runtime is None:
            logger.info("JS backend: none (HTTP backend)")
            return
        logger.info("JS backend: %s", runtime.provider)
        if runtime.cdp_endpoint:
            logger.info("CDP endpoint: %s", runtime.cdp_endpoint)
        if runtime.provider == "obscura":
            stealth = "unknown" if runtime.stealth is None else ("enabled" if runtime.stealth else "disabled")
            logger.info("Stealth: %s", stealth)
            logger.info("Managed process: %s", "yes" if runtime.managed else "no")

    async def _prepare_crawl_run(
        self,
        seeds: list[str],
        *,
        run_id: str | None,
        resume: bool,
        allow_run_config_mismatch: bool,
    ) -> tuple[str, dict[str, Any], str]:
        if self.store is None:
            raise RuntimeError("crawl_open requires a frontier store")
        selected_run_id = run_id or _new_crawl_run_id()
        if resume and not run_id:
            raise RuntimeError("resume requires an explicit crawl run id")

        snapshot = _crawl_run_config_snapshot(self.config, seeds)
        config_hash = _crawl_run_config_hash(snapshot)
        set_active = getattr(self.store, "set_active_crawl_run", None)
        get_run = getattr(self.store, "get_crawl_run", None)
        create_run = getattr(self.store, "create_crawl_run", None)
        update_status = getattr(self.store, "update_crawl_run_status", None)

        existing_run = await get_run(selected_run_id) if get_run is not None else None
        if resume:
            if existing_run is None and get_run is not None:
                raise CrawlRunSelectionError(f"crawl run not found: {selected_run_id}")
            # An authorisation-scope change is checked first and is deliberately
            # not waivable by --allow-run-config-mismatch (ticket 148). That
            # flag exists to let an operator resume with different seeds or
            # crawl tuning; it must never be the mechanism by which a run
            # quietly acquires a different attested scope.
            _assert_authorization_scope_unchanged(existing_run, snapshot, selected_run_id)
            stored_hash = str(existing_run.get("config_hash", "")) if isinstance(existing_run, dict) else ""
            if stored_hash and stored_hash != config_hash and not allow_run_config_mismatch:
                raise CrawlRunSelectionError(
                    "crawl run config mismatch; use --allow-run-config-mismatch only if you intend to "
                    f"resume {selected_run_id} with different seeds/scope/config"
                )
            if stored_hash and stored_hash != config_hash:
                logger.warning("Resuming crawl run %s despite seed/scope/config mismatch", selected_run_id)
            await self._merge_resumed_features(selected_run_id, existing_run)
            if set_active is not None:
                set_active(selected_run_id)
            if update_status is not None:
                await update_status(selected_run_id, "running")
            logger.info("Resuming crawl run %s", selected_run_id)
            return selected_run_id, snapshot, config_hash

        if existing_run is not None:
            raise CrawlRunSelectionError(
                f"crawl run already exists: {selected_run_id}; choose a new --crawl-run-id or use --resume"
            )
        if create_run is not None:
            try:
                await create_run(
                    selected_run_id,
                    seed_urls=seeds,
                    config_hash=config_hash,
                    # Which optional collectors ran, so reports can say "not
                    # collected" instead of reporting absent data (B4). Kept
                    # out of the hash: they do not change the frontier.
                    config={**snapshot, "collected_features": _collected_features(self.config)},
                    status="running",
                )
            except ValueError as exc:
                raise CrawlRunSelectionError(str(exc)) from exc
        elif set_active is not None:
            set_active(selected_run_id)
        logger.info("Starting crawl run %s", selected_run_id)
        return selected_run_id, snapshot, config_hash

    async def _merge_resumed_features(self, run_id: str, existing_run: object) -> None:
        """A collector counts as collected only if every segment of the run collected it (B4).

        Resuming with a collector switched on or off leaves some pages without
        its data, so the feature is recorded as not collected and named in
        ``collected_features_mixed``; reports then say so instead of treating
        absent data as a finding.
        """
        config = existing_run.get("config") if isinstance(existing_run, dict) else None
        update = getattr(self.store, "update_crawl_run_config", None)
        if not isinstance(config, dict) or update is None:
            return
        stored = config.get("collected_features")
        current = _collected_features(self.config)
        if not isinstance(stored, dict):
            # A run from before collectors were recorded: what its earlier pages
            # collected is unknown, so nothing counts as collected throughout.
            stored = {name: False for name in current}
            changed = sorted(current)
        else:
            changed = sorted(name for name, value in current.items() if bool(stored.get(name)) != value)
        if not changed:
            return
        merged = {name: bool(stored.get(name)) and value for name, value in current.items()}
        mixed = sorted({*config.get("collected_features_mixed", []), *changed})
        logger.warning("Resumed run %s with collector settings changed (%s)", run_id, ", ".join(changed))
        await update(run_id, {**config, "collected_features": merged, "collected_features_mixed": mixed})

    async def _set_crawl_run_status(self, run_id: str, status: str) -> None:
        if self.store is None:
            return
        update_status = getattr(self.store, "update_crawl_run_status", None)
        if update_status is not None:
            await update_status(run_id, status)

    async def crawl_open(
        self,
        seed_urls: Iterable[str],
        *,
        max_urls: int | None = None,
        save_to: str | None = None,
        run_id: str | None = None,
        resume: bool = False,
        allow_run_config_mismatch: bool = False,
    ) -> CrawlJobResult:
        if self.store is None:
            raise RuntimeError("crawl_open requires a frontier store")
        if self.config.csv_urls and not self.config.csv_seed_mode:
            return await self.crawl_list(self.config.csv_urls, save_to=save_to, run_id=run_id)
        limit = max_urls if max_urls is not None else self.config.default_open_crawl_limit
        if limit > 0:
            logger.info("Open crawl limit: %d URLs", limit)
        else:
            logger.info("Open crawl limit: unlimited (0)")
        seeds = list(seed_urls)
        archive_seed_urls: list[str] = []
        if self.config.csv_urls and self.config.csv_seed_mode:
            seeds = list(dict.fromkeys([*self.config.csv_urls, *seeds]))
        if self.config.seed_from_archive:
            archive_candidates: list[str] = []
            archive_targets = list(
                dict.fromkeys(target for seed in seeds if (target := _archive_seed_target(seed)) is not None)
            )
            for archive_target in archive_targets:
                archive_candidates.extend(await discover_historical_urls(archive_target, self.config))
            known_seeds = set(seeds)
            archive_seed_urls = [url for url in dict.fromkeys(archive_candidates) if url not in known_seeds]
            seeds = [*seeds, *archive_seed_urls]

        def _open_crawl_metadata(job: CrawlJobResult | None = None) -> dict[str, object]:
            payload: dict[str, object] = {
                "seed_urls": seeds,
                "max_urls": limit,
                "same_host_only": self.config.same_host_only,
                "respect_robots_txt": self.config.respect_robots_txt,
                "path_restriction": self.config.path_restriction,
                "path_exclude": self.config.path_exclude,
            }
            scope_snapshot = self._scope_snapshot()
            if scope_snapshot is not None:
                payload["authorization_scope"] = scope_snapshot
            if job is not None:
                payload.update(serialize_job_summary_metadata(job, saved_to=save_to))
            return payload

        if not seeds:
            job = CrawlJobResult(
                mode="open",
                seed_urls=[],
                results=[],
                saved_to=save_to,
                max_urls=limit,
                run_id=run_id,
                authorization_scope=self._scope_snapshot(),
            )
            await self.store.save_metadata("crawl_open", _open_crawl_metadata(job))
            if save_to:
                await self._save_results(job, save_to)
            return job
        start_time = datetime.now(timezone.utc)
        crawl_run_id, run_snapshot, run_config_hash = await self._prepare_crawl_run(
            seeds,
            run_id=run_id,
            resume=resume,
            allow_run_config_mismatch=allow_run_config_mismatch,
        )
        # Observations are best-effort. Old workers, failed writes and crashes
        # can leave gaps, so this history never certifies coverage or ordering.
        session_id = uuid.uuid4().hex
        record_session = getattr(self.store, "record_session_observation", None)

        async def observe_session(event: str, payload: dict[str, object]) -> None:
            if record_session is None:
                return
            try:
                await asyncio.wait_for(record_session(crawl_run_id, session_id, event, payload), timeout=5.0)
            except Exception:
                logger.warning("Crawl session observation could not be persisted")

        await observe_session("started", {"resumed": resume, "evidence_status": "unverified_session_observation"})
        results: list[CrawlResult] = []
        # Open the JSONL output file early so results stream out incrementally
        # rather than buffering the whole crawl in RAM (ticket-059).
        _jsonl_fh = None
        _out_path = None
        if save_to:
            _out_path = Path(save_to)
            if not _out_path.suffix:
                _out_path = _out_path.with_suffix(".ndjson")
                save_to = str(_out_path)
            _out_path.parent.mkdir(parents=True, exist_ok=True)
            _jsonl_fh = _out_path.open("w", encoding="utf-8")
        self._log_browser_runtime()
        await self.store.save_metadata(
            "crawl_open",
            {
                "run_id": crawl_run_id,
                "resume": resume,
                "seed_urls": seeds,
                "max_urls": limit,
                "same_host_only": self.config.same_host_only,
                "respect_robots_txt": self.config.respect_robots_txt,
                "path_restriction": self.config.path_restriction,
                "path_exclude": self.config.path_exclude,
                "config_hash": run_config_hash,
                "compatibility_config": run_snapshot,
                **({} if self._scope_snapshot() is None else {"authorization_scope": self._scope_snapshot()}),
            },
        )
        queued_count, pending_count, done_count = await self.store.frontier_stats()
        logger.info(
            "Crawl run %s frontier before start: %d queued, %d pending, %d done",
            crawl_run_id,
            queued_count,
            pending_count,
            done_count,
        )

        # Calibrate before sitemap discovery so the origin sees the bounded
        # probe first, not a burst of sitemap fetches (ticket 261).
        await self._calibrate_adaptive_rate(seeds)
        seed_scope_excluded = 0
        sitemap_limited = False
        sitemap_failed = False
        sitemap_rejected_sources = 0
        if not resume:
            # Fresh crawl: enqueue seeds (record out-of-scope seeds without fetching).
            # The run's config keeps the seeds as given (its hash decides resume
            # compatibility); the frontier gets ``https://host/`` for
            # ``https://host`` so the homepage is stored once (B3).
            seed_enqueue = [
                (normalize_empty_path(url), 0, None, self._priority_score(url, 0))
                for url in dict.fromkeys(seeds)
                if url not in archive_seed_urls and self.config.should_crawl_url(url)
            ]
            archive_enqueue = [
                (url, 0, None, self._priority_score(url, 0))
                for url in archive_seed_urls
                if self.config.should_crawl_url(url)
            ]
            seed_skip = [url for url in seeds if not self.config.should_crawl_url(url)]
            seed_scope_excluded = len(seed_skip)
            if seed_skip:
                await self._record_out_of_scope_urls(seed_skip, source="seed", detail="path_out_of_scope")
            if seed_enqueue:
                await self._enqueue_frontier(seed_enqueue, source="seed")
            if archive_enqueue:
                await self._enqueue_frontier(archive_enqueue, source="archive_org")
            if self.config.discover_sitemaps and not self.config.skip_sitemaps:
                (
                    _,
                    sitemap_limited,
                    sitemap_failed,
                    sitemap_rejected_sources,
                ) = await self._discover_and_enqueue_sitemaps(seeds, limit)
        else:
            # Resume: reset stale pending items back to queued
            reset_count = await self.store.frontier_reset_all_pending_to_queued()
            if reset_count:
                logger.info("Resumed crawl run %s: reset %d pending URLs to queued", crawl_run_id, reset_count)

        session_crawled = 0
        session_retry_attempts = 0
        session_javascript_candidates = 0
        session_javascript_enqueued = 0
        session_css_candidates = 0
        session_css_enqueued = 0
        session_speculative_capped = 0
        session_render_candidates = 0
        session_render_dom_enqueued = 0
        session_render_attempts = 0
        budget_omitted_candidates = 0
        scope_excluded_candidates = seed_scope_excluded
        enqueue_failed_batches = 0
        frontier_mark_done_failed_urls: list[str] = []
        # in_flight maps task → (url, depth, parent_url, retry_count)
        in_flight: dict[asyncio.Task, tuple[str, int, str | None, int]] = {}

        async def _flush_completed(
            done: set[asyncio.Task],
        ) -> None:
            nonlocal session_crawled
            nonlocal session_retry_attempts
            nonlocal session_javascript_candidates
            nonlocal session_javascript_enqueued
            nonlocal session_css_candidates
            nonlocal session_css_enqueued
            nonlocal session_speculative_capped
            nonlocal session_render_candidates
            nonlocal session_render_dom_enqueued
            nonlocal session_render_attempts
            nonlocal budget_omitted_candidates
            nonlocal scope_excluded_candidates
            nonlocal enqueue_failed_batches
            nonlocal _jsonl_fh
            nonlocal frontier_mark_done_failed_urls
            discovered_to_enqueue: list[tuple[str, int, str | None, float]] = []
            javascript_to_enqueue: list[tuple[str, int, str | None, float]] = []
            css_to_enqueue: list[tuple[str, int, str | None, float]] = []
            render_dom_to_enqueue: list[tuple[str, int, str | None, float]] = []
            out_of_scope_discovered: list[str] = []
            static_asset_links: list[str] = []
            out_of_scope_javascript: list[str] = []
            out_of_scope_css: list[str] = []
            done_urls: list[str] = []
            # Persist failures stay pending so resume can retry the write
            # (ticket 092). Do not mark them done.
            persist_failed_urls: list[str] = []

            for task in done:
                item = in_flight.pop(task)
                url, depth, _parent_url, retry_count = item
                result: CrawlResult = task.result()

                transient_error = result.status in {429, 500, 502, 503, 504} or (
                    result.skip_reason is not None and "Timeout" in result.skip_reason
                )
                if transient_error and retry_count < self.config.frontier_max_retries:
                    # Don't count this attempt in results or budget — it will
                    # be retried and the final outcome will be counted then
                    # (ticket-062).
                    session_retry_attempts += 1
                    delay = self.config.frontier_retry_base_delay_seconds * (2**retry_count)
                    await self.store.frontier_mark_retry(url, retry_count + 1, delay)
                    continue

                results.append(result)
                session_crawled += 1
                if result.persist_error is not None:
                    persist_failed_urls.append(url)
                else:
                    done_urls.append(url)
                # Stream every appended result — including skips — so the
                # JSONL file is a complete record and its summary counts
                # reconcile with its lines (ticket-068).  Retried attempts
                # never reach this point and stay out of the file.
                if _jsonl_fh is not None:
                    _jsonl_fh.write(json.dumps(serialize_crawl_result(result), ensure_ascii=False) + "\n")
                if result.skip_reason is not None:
                    continue
                session_javascript_candidates += len(result.javascript_url_candidates)
                session_css_candidates += len(result.css_url_candidates)
                session_render_candidates += len(result.render_url_candidates)
                session_render_attempts += int(result.render_discovery_attempted)
                for link in result.discovered_links:
                    if self.config.same_host_only and not self.config.is_host_allowed(link.href, seeds):
                        continue
                    if self.config.skip_amp_variants and is_amp_url_shape(link.href):
                        # --skip-amp-variants: don't spend crawl budget fetching
                        # AMP URL shapes (ticket 103).  They're still recorded as
                        # discovered-but-out-of-scope so provenance is preserved.
                        out_of_scope_discovered.append(link.href)
                        continue
                    if not self.config.follow_asset_links and is_static_asset_url(link.href):
                        # An <a href> to an image or other asset is not a page
                        # (B5): keep the provenance, skip the fetch.
                        static_asset_links.append(link.href)
                        continue
                    if self.config.should_crawl_url(link.href):
                        discovered_to_enqueue.append(
                            (link.href, depth + 1, url, self._priority_score(link.href, depth + 1))
                        )
                    else:
                        out_of_scope_discovered.append(link.href)
                if self.config.follow_javascript_urls or self.config.follow_speculative_urls:
                    for candidate in result.javascript_url_candidates:
                        if not candidate.follow_eligible:
                            continue
                        href = candidate.url
                        if self.config.same_host_only and not self.config.is_host_allowed(href, seeds):
                            continue
                        if self.config.skip_amp_variants and is_amp_url_shape(href):
                            out_of_scope_javascript.append(href)
                            continue
                        if self.config.should_crawl_url(href):
                            javascript_to_enqueue.append(
                                (
                                    href,
                                    depth + 1,
                                    url,
                                    self._priority_score(href, depth + 1) - 30.0 + candidate.confidence_weight * 5.0,
                                )
                            )
                        else:
                            out_of_scope_javascript.append(href)
                if self.config.follow_speculative_urls:
                    for css_candidate in result.css_url_candidates:
                        if not css_candidate.follow_eligible:
                            continue
                        href = css_candidate.url
                        if self.config.same_host_only and not self.config.is_host_allowed(href, seeds):
                            continue
                        if self.config.skip_amp_variants and is_amp_url_shape(href):
                            out_of_scope_css.append(href)
                            continue
                        if self.config.should_crawl_url(href):
                            css_to_enqueue.append(
                                (
                                    href,
                                    depth + 1,
                                    url,
                                    self._priority_score(href, depth + 1)
                                    - 30.0
                                    + css_candidate.confidence_weight * 5.0,
                                )
                            )
                        else:
                            out_of_scope_css.append(href)
                if self.config.follow_rendered_links:
                    for render_candidate in result.render_url_candidates:
                        if render_candidate.source_kind != "render_dom" or not render_candidate.follow_eligible:
                            continue
                        href = render_candidate.url
                        if self.config.same_host_only and not self.config.is_host_allowed(href, seeds):
                            continue
                        if self.config.should_crawl_url(href):
                            render_dom_to_enqueue.append(
                                (
                                    href,
                                    depth + 1,
                                    url,
                                    self._priority_score(href, depth + 1) - 5.0,
                                )
                            )
                        else:
                            out_of_scope_discovered.append(href)
                if result.extracted is not None:
                    for hl in result.extracted.hreflang_links:
                        href = hl.href
                        if self.config.same_host_only and not self.config.is_host_allowed(href, seeds):
                            continue
                        if self.config.should_crawl_url(href):
                            discovered_to_enqueue.append((href, depth + 1, url, self._priority_score(href, depth + 1)))
                        else:
                            out_of_scope_discovered.append(href)
                # Release bulk fields once links are consumed and the result
                # is already streamed to disk; Postgres has the full content
                # so holding it in RAM serves nothing (ticket-059).  Library
                # callers can opt out via keep_html_in_results (ticket-069).
                if not self.config.keep_html_in_results:
                    result.raw_html = None
                    result.extracted = None
                    result.discovered_links = []
                    result.javascript_url_candidates = []
                    result.css_url_candidates = []
                    result.render_url_candidates = []

            scope_excluded_candidates += len(out_of_scope_discovered)
            if out_of_scope_discovered:
                await self._record_out_of_scope_urls(
                    list(dict.fromkeys(out_of_scope_discovered)),
                    source="link",
                    detail="path_out_of_scope",
                )
            if static_asset_links:
                await self._record_out_of_scope_urls(
                    list(dict.fromkeys(static_asset_links)),
                    source="link",
                    detail="static_asset",
                )
            if out_of_scope_javascript:
                await self._record_out_of_scope_urls(
                    list(dict.fromkeys(out_of_scope_javascript)),
                    source="link",
                    detail="javascript_candidate_out_of_scope",
                )
            if out_of_scope_css:
                await self._record_out_of_scope_urls(
                    list(dict.fromkeys(out_of_scope_css)),
                    source="link",
                    detail="css_candidate_out_of_scope",
                )
            if discovered_to_enqueue:
                # Enqueuing discovered links must never crash the crawl. Under heavy
                # concurrency the urls/frontier upserts can still exhaust the
                # deadlock retries; if so, log and continue — these links will be
                # rediscovered when sibling pages are crawled (the page itself is
                # already persisted and marked done below).
                try:
                    if limit <= 0:
                        await self._enqueue_frontier(discovered_to_enqueue, source="link")
                    else:
                        queued_count, pending_count, done_count = await self.store.frontier_stats()
                        remaining_frontier_budget = max(0, limit - (queued_count + pending_count + done_count))
                        budget_omitted_candidates += max(0, len(discovered_to_enqueue) - remaining_frontier_budget)
                        if remaining_frontier_budget > 0:
                            await self._enqueue_frontier(
                                discovered_to_enqueue[:remaining_frontier_budget], source="link"
                            )
                except Exception as exc:  # noqa: BLE001 - link enqueue is best-effort
                    enqueue_failed_batches += 1
                    logger.warning(
                        "Failed to enqueue %d discovered links (%s) — they will be rediscovered from sibling pages",
                        len(discovered_to_enqueue),
                        type(exc).__name__,
                    )
            if render_dom_to_enqueue:
                try:
                    render_dom_to_enqueue = list({item[0]: item for item in render_dom_to_enqueue}.values())
                    if limit > 0:
                        queued_count, pending_count, done_count = await self.store.frontier_stats()
                        remaining_frontier_budget = max(
                            0,
                            limit - (queued_count + pending_count + done_count),
                        )
                        render_dom_to_enqueue = render_dom_to_enqueue[:remaining_frontier_budget]
                    if render_dom_to_enqueue:
                        session_render_dom_enqueued += await self._enqueue_frontier(
                            render_dom_to_enqueue,
                            source="link",
                            source_detail="render_dom_candidate",
                        )
                except Exception as exc:  # noqa: BLE001 - render link enqueue is best-effort
                    enqueue_failed_batches += 1
                    logger.warning(
                        "Failed to enqueue %d rendered DOM links (%s)",
                        len(render_dom_to_enqueue),
                        type(exc).__name__,
                    )

            async def _within_speculative_host_cap(
                items: list[tuple[str, int, str | None, float]],
            ) -> list[tuple[str, int, str | None, float]]:
                nonlocal session_speculative_capped
                cap = self.config.max_outstanding_speculative_per_host
                unique = list({item[0]: item for item in items}.values())
                if cap <= 0:
                    session_speculative_capped += len(unique)
                    return []
                counts = await self.store.frontier_speculative_outstanding_counts()
                admitted: list[tuple[str, int, str | None, float]] = []
                for item in unique:
                    host = urlparse(item[0]).netloc.lower()
                    if counts.get(host, 0) >= cap:
                        session_speculative_capped += 1
                        continue
                    admitted.append(item)
                    counts[host] = counts.get(host, 0) + 1
                return admitted

            if javascript_to_enqueue:
                # Standard links get first claim on a finite crawl budget;
                # heuristic candidates may consume only what remains.
                try:
                    javascript_to_enqueue = await _within_speculative_host_cap(javascript_to_enqueue)
                    if limit <= 0:
                        session_javascript_enqueued += await self._enqueue_frontier(
                            javascript_to_enqueue,
                            source="link",
                            source_detail="javascript_candidate",
                        )
                    else:
                        queued_count, pending_count, done_count = await self.store.frontier_stats()
                        remaining_frontier_budget = max(
                            0,
                            limit - (queued_count + pending_count + done_count),
                        )
                        if remaining_frontier_budget > 0:
                            session_javascript_enqueued += await self._enqueue_frontier(
                                javascript_to_enqueue[:remaining_frontier_budget],
                                source="link",
                                source_detail="javascript_candidate",
                            )
                except Exception as exc:  # noqa: BLE001 - heuristic enqueue is best-effort
                    enqueue_failed_batches += 1
                    logger.warning(
                        "Failed to enqueue %d JavaScript URL candidates (%s)",
                        len(javascript_to_enqueue),
                        type(exc).__name__,
                    )
            if css_to_enqueue:
                try:
                    css_to_enqueue = await _within_speculative_host_cap(css_to_enqueue)
                    if limit > 0:
                        queued_count, pending_count, done_count = await self.store.frontier_stats()
                        remaining_frontier_budget = max(
                            0,
                            limit - (queued_count + pending_count + done_count),
                        )
                        css_to_enqueue = css_to_enqueue[:remaining_frontier_budget]
                    if css_to_enqueue:
                        session_css_enqueued += await self._enqueue_frontier(
                            css_to_enqueue,
                            source="link",
                            source_detail="css_candidate",
                        )
                except Exception as exc:  # noqa: BLE001 - heuristic enqueue is best-effort
                    enqueue_failed_batches += 1
                    logger.warning(
                        "Failed to enqueue %d CSS URL candidates (%s)",
                        len(css_to_enqueue),
                        type(exc).__name__,
                    )
            if persist_failed_urls:
                logger.warning(
                    "Leaving %d URL(s) pending after persist failure for resume: %s",
                    len(persist_failed_urls),
                    persist_failed_urls[:10],
                    extra={
                        "event": "persist_frontier_pending",
                        "count": len(persist_failed_urls),
                        "urls": persist_failed_urls,
                    },
                )
            if done_urls:
                # A successful persist followed by mark-done failure must stay
                # resumable (pending → queued on --resume), not silently lost
                # (ticket 092).
                try:
                    await self.store.frontier_mark_done(done_urls)
                except Exception as exc:  # noqa: BLE001 - keep frontier resumable
                    frontier_mark_done_failed_urls.extend(done_urls)
                    logger.warning(
                        "frontier_mark_done failed for %d URL(s) after persist (%s) — leaving pending for resume",
                        len(done_urls),
                        type(exc).__name__,
                        extra={
                            "event": "frontier_mark_done_error",
                            "count": len(done_urls),
                            "urls": done_urls,
                            "error": type(exc).__name__,
                        },
                    )

        interrupted = False
        try:
            while True:
                # Stop flag set externally (e.g. SIGINT handler in __main__):
                # drain in-flight work but don't pick up new URLs (ticket-064).
                if self._stop_requested:
                    interrupted = True
                    if not in_flight:
                        break
                    done, _ = await asyncio.wait(set(in_flight.keys()), return_when=asyncio.FIRST_COMPLETED)
                    await _flush_completed(done)
                    continue

                # A budget terminal state is a clean partial crawl. Drain
                # already-emitted work, but never take another frontier URL.
                budget_exhausted = (
                    self._run_budget is not None and (await self._run_budget.snapshot()).stop_reason is not None
                )
                if budget_exhausted:
                    if not in_flight:
                        break
                    done, _ = await asyncio.wait(set(in_flight.keys()), return_when=asyncio.FIRST_COMPLETED)
                    await _flush_completed(done)
                    continue

                # How many more slots can we fill?
                worker_limit = self._current_worker_limit()
                if limit > 0:
                    remaining = limit - session_crawled - len(in_flight)
                    if remaining <= 0 and not in_flight:
                        break
                    fill_n = max(0, min(worker_limit - len(in_flight), remaining if remaining > 0 else 0))
                else:
                    fill_n = max(0, worker_limit - len(in_flight))

                if fill_n > 0:
                    frontier_batch = await self.store.frontier_next_batch(fill_n)
                    path_skipped: list[str] = []
                    for item in frontier_batch:
                        url = item[0]
                        if self.config.should_crawl_url(url):
                            task = asyncio.create_task(self.crawl(url))
                            in_flight[task] = item
                        else:
                            path_skipped.append(url)
                    scope_excluded_candidates += len(path_skipped)
                    if path_skipped:
                        await self._record_out_of_scope_urls(path_skipped, source="link", detail="path_out_of_scope")

                if not in_flight:
                    # Nothing queued and nothing running — crawl is complete.
                    break

                # Wait for at least one task to finish before refilling.
                done, _ = await asyncio.wait(set(in_flight.keys()), return_when=asyncio.FIRST_COMPLETED)
                await _flush_completed(done)

            # limit == 0 means "unlimited"; results[:0] would wrongly drop everything.
            job = CrawlJobResult(
                mode="open",
                seed_urls=seeds,
                results=results if limit <= 0 else results[:limit],
                saved_to=save_to,
                max_urls=limit,
                run_id=crawl_run_id,
                retry_attempts=session_retry_attempts,
                interrupted=interrupted,
                refresh_skipped_count=self._refresh_skipped,
                frontier_mark_done_failed_urls=frontier_mark_done_failed_urls,
                javascript_url_candidate_count=session_javascript_candidates,
                javascript_url_enqueued_count=session_javascript_enqueued,
                css_url_candidate_count=session_css_candidates,
                css_url_enqueued_count=session_css_enqueued,
                speculative_capped_count=session_speculative_capped,
                render_url_candidate_count=session_render_candidates,
                render_dom_enqueued_count=session_render_dom_enqueued,
                render_discovery_attempt_count=session_render_attempts,
            )
            await self._apply_budget_summary(job)
            queued_count, pending_count, done_count = await self.store.frontier_stats()
            noncomplete_pages = sum(
                1
                for result in results
                if not result.static_link_inventory or result.static_link_inventory.get("state") != "complete"
            )
            # Frontier extraction has already discarded disallowed hosts.
            # Count retained static destinations separately; partial inventories
            # can still undercount, and the metric is not a whole-site census.
            observed_offhost_exclusions = sum(
                1
                for result in results
                for destination in (result.static_link_inventory or {}).get("destinations", [])
                if self.config.same_host_only and not self.config.is_host_allowed(destination, seeds)
            )
            job.frontier_coverage = {
                "version": "frontier-coverage/1",
                "scope_coverage": "unknown",
                "scope_coverage_reason": "source_scope_not_certified",
                "session_only": True,
                "resumed": resume,
                "prior_session_evidence": "unknown" if resume else "not_applicable",
                "robots_sitemap_discovery": (
                    "unknown"
                    if resume or (self.config.discover_sitemaps and not self.config.skip_sitemaps)
                    else "not_requested"
                ),
                "frontier_drained": queued_count == 0 and pending_count == 0,
                "frontier_queued": queued_count,
                "frontier_pending": pending_count,
                "frontier_done": done_count,
                "link_candidate_occurrences_omitted_by_limit": budget_omitted_candidates,
                "scope_excluded_candidate_occurrences": scope_excluded_candidates,
                "observed_static_offhost_exclusions": observed_offhost_exclusions,
                "enqueue_failed_batches": enqueue_failed_batches,
                "noncomplete_static_inventory_pages": noncomplete_pages,
                "sitemap_coverage": "unknown"
                if resume or (self.config.discover_sitemaps and not self.config.skip_sitemaps)
                else "not_requested",
                "sitemap_rejected_declared_source_count": (
                    sitemap_rejected_sources
                    if not resume and self.config.discover_sitemaps and not self.config.skip_sitemaps
                    else None
                ),
                "sitemap_discovery_limited": (
                    sitemap_limited
                    if not resume and self.config.discover_sitemaps and not self.config.skip_sitemaps
                    else None
                ),
                # An observed failure is meaningful, but absence of one does
                # not prove robots and sitemap sources were read completely.
                "sitemap_discovery_failed": (
                    True
                    if not resume and self.config.discover_sitemaps and not self.config.skip_sitemaps and sitemap_failed
                    else None
                ),
                "refresh_skipped_count": self._refresh_skipped,
                "interrupted": interrupted,
                "budget_stop_reason": job.budget_stop_reason,
            }
            if interrupted:
                logger.warning("Crawl interrupted: %d URLs crawled before stop", session_crawled)
            if job.persist_error_count:
                logger.warning(
                    "Crawl persistence incomplete: %d failure(s), durability=%s, urls=%s",
                    job.persist_error_count,
                    job.durability,
                    job.persist_failed_urls[:20],
                    extra={
                        "event": "persist_summary",
                        "persist_error_count": job.persist_error_count,
                        "persist_failed_urls": job.persist_failed_urls,
                        "durability": job.durability,
                    },
                )
            if job.frontier_mark_done_error_count:
                logger.warning(
                    "Crawl frontier bookkeeping incomplete: %d URL(s) pending for --resume: %s",
                    job.frontier_mark_done_error_count,
                    job.frontier_mark_done_failed_urls[:20],
                    extra={
                        "event": "frontier_mark_done_summary",
                        "frontier_mark_done_error_count": job.frontier_mark_done_error_count,
                        "frontier_mark_done_failed_urls": job.frontier_mark_done_failed_urls,
                    },
                )
            crawl_run_status = (
                "interrupted"
                if interrupted
                else "partial_budget_exhausted"
                if job.budget_stop_reason is not None
                else "complete_with_errors"
                if job.persist_error_count or job.frontier_mark_done_error_count or enqueue_failed_batches
                else "complete"
            )
            job.crawl_run_status = crawl_run_status
            await self._set_crawl_run_status(crawl_run_id, crawl_run_status)
            if _jsonl_fh is not None:
                # Append a summary record as the last line so tooling can
                # detect a complete crawl and read aggregate counts without
                # re-scanning all result lines (ticket-059 / ticket-092).
                summary = {
                    "__type": "summary",
                    # ``crawl_open`` writes NDJSON rather than the regular
                    # JSON artifact. Stamp its terminal record too so the CLI
                    # output has the same versioned handoff boundary.
                    "schema_version": CRAWL_ARTIFACT_SCHEMA_VERSION,
                    "mode": job.mode,
                    "run_id": job.run_id,
                    "seed_urls": job.seed_urls,
                    "max_urls": job.max_urls,
                    **serialize_job_summary_metadata(job, saved_to=save_to),
                }
                _jsonl_fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
                _jsonl_fh.close()
                _jsonl_fh = None

                if _out_path is not None:
                    meta = build_run_metadata(
                        job,
                        config=self.config,
                        artifact_path=_out_path,
                        started_at=start_time,
                        ended_at=datetime.now(timezone.utc),
                    )
                    sidecar_file = write_run_metadata(meta, _out_path)
                    job.run_metadata = meta
                    job.sidecar_path = str(sidecar_file)
            await self.store.save_metadata(
                "crawl_open",
                {
                    **_open_crawl_metadata(job),
                    "run_id": crawl_run_id,
                    "resume": resume,
                    "config_hash": run_config_hash,
                    "compatibility_config": run_snapshot,
                },
            )
            await observe_session(
                "finished",
                {
                    "crawl_run_status": crawl_run_status,
                    "frontier_coverage": job.frontier_coverage,
                    "evidence_status": "unverified_session_observation",
                },
            )
            return job
        except Exception:
            await self._set_crawl_run_status(crawl_run_id, "failed")
            await observe_session(
                "finished", {"crawl_run_status": "failed", "evidence_status": "unverified_session_observation"}
            )
            raise
        finally:
            if _jsonl_fh is not None:
                _jsonl_fh.close()
            await self.close()

    async def close(self) -> None:
        # Tear down the lazily-built challenge-escalation backend too (ticket 074).
        if self._challenge_backend is not None:
            with contextlib.suppress(Exception):
                await self._challenge_backend.close()
            self._challenge_backend = None
        if self._render_discovery_backend is not None:
            with contextlib.suppress(Exception):
                await self._render_discovery_backend.close()
            self._render_discovery_backend = None
        if self._document_backend is not None:
            with contextlib.suppress(Exception):
                await self._document_backend.close()
            self._document_backend = None
        close = getattr(self.backend, "close", None)
        if close is None:
            return
        await close()

    async def __aenter__(self) -> CrawlEngine:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def _calibrate_adaptive_rate(self, urls: list[str]) -> None:
        """Probe each new seed origin with a few bounded requests (ticket 261).

        Probes go through the same admission, robots, crawl-delay, rate-limit
        and ``_fetch_for_purpose`` boundary as page fetches, so the scope
        manifest, destination guard and run budget all apply. Probing stops
        at the first 429/503: the origin has already answered the question.
        """
        if self._adaptive is None:
            return
        per_origin = min(self.config.adaptive_calibration_requests, ADAPTIVE_CALIBRATION_MAX_REQUESTS)
        if per_origin <= 0:
            return
        origins: dict[str, list[str]] = {}
        for url in urls:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                continue
            host = parsed.netloc.lower()
            if host in self._adaptive.calibrated_hosts:
                continue
            if host not in origins and len(origins) >= ADAPTIVE_CALIBRATION_MAX_ORIGINS:
                continue
            candidates = origins.setdefault(host, [f"{parsed.scheme}://{parsed.netloc}/"])
            if url not in candidates and len(candidates) < per_origin:
                candidates.append(url)

        for host, candidates in origins.items():
            self._adaptive.calibrated_hosts.add(host)
            controller = self._adaptive.for_host(host)
            admitted: list[str] = []
            for candidate in candidates:
                if self.config.url_admission_reason(candidate, purpose="probe") is not None:
                    continue
                if self.config.respect_robots_txt and not await self._robots.is_allowed(candidate):
                    continue
                admitted.append(candidate)
            if not admitted:
                logger.info("Adaptive calibration skipped for %s: no admissible probe URL", host)
                continue
            samples: list[CalibrationSample] = []
            for index in range(per_origin):
                probe_url = admitted[index % len(admitted)]
                if self.config.respect_robots_txt and self.config.honor_robots_crawl_delay:
                    await self._wait_for_host_delay(probe_url)
                await self._rate_limiter.wait()
                try:
                    response = await self._fetch_for_purpose(probe_url, "initial")
                except (ScopeManifestDenied, DestinationRejection, RunBudgetExhausted) as exc:
                    samples.append(
                        CalibrationSample(url=probe_url, status=0, ttfb_seconds=None, error=type(exc).__name__)
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - a failed probe is calibration evidence
                    samples.append(
                        CalibrationSample(url=probe_url, status=0, ttfb_seconds=None, error=type(exc).__name__)
                    )
                    controller.record_fetch_error(type(exc).__name__)
                    continue
                samples.append(
                    CalibrationSample(
                        url=probe_url,
                        status=response.status,
                        ttfb_seconds=response.ttfb_seconds,
                        headers=dict(response.headers),
                    )
                )
                if response.status in PRESSURE_STATUSES:
                    # Starts the Retry-After pause before any worker fetch.
                    controller.record_response(response.status, response.ttfb_seconds, response.headers)
                    break
            result = summarize_calibration(
                host,
                samples,
                max_concurrency=controller.configured_concurrency,
                max_retry_after_seconds=self.config.adaptive_max_retry_after_seconds,
            )
            controller.apply_calibration(result)
            logger.info(
                "Adaptive calibration for %s: %d probes, TTFB median=%s p95=%s, stack=%s, "
                "initial concurrency=%d (configured %d), min interval=%.3fs",
                host,
                result.requests,
                "n/a" if result.ttfb_median_seconds is None else f"{result.ttfb_median_seconds:.3f}s",
                "n/a" if result.ttfb_p95_seconds is None else f"{result.ttfb_p95_seconds:.3f}s",
                ",".join(result.origin_stack) or "unknown",
                controller.concurrency_limit,
                controller.configured_concurrency,
                controller.min_interval_seconds,
                extra={"event": "adaptive_calibration", "calibration": result.to_dict()},
            )

    async def _wait_for_host_delay(self, url: str) -> None:
        host = urlparse(url).netloc.lower()
        delay = await self._robots.get_crawl_delay(url)
        if not delay or delay <= 0:
            return
        lock = self._host_delays.setdefault(host, asyncio.Lock())
        async with lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            last_fetch = self._host_last_fetch.get(host, 0.0)
            sleep_for = delay - (now - last_fetch)
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
                now = loop.time()
            self._host_last_fetch[host] = now

    def _same_host(self, a: str, b: str) -> bool:
        return urlparse(a).netloc.lower() == urlparse(b).netloc.lower()

    def _is_host_allowed(self, url: str, seeds: list[str]) -> bool:
        """Check if URL's host is allowed for crawling."""
        return self.config.is_host_allowed(url, seeds)

    async def _record_out_of_scope_urls(
        self,
        urls: list[str],
        *,
        source: str,
        detail: str,
    ) -> None:
        if not urls or self.store is None:
            return
        unique_urls = list(dict.fromkeys(urls))
        pairs = [(url, self.config.path_skip_detail(url) or detail) for url in unique_urls]
        await self.store.record_sources_bulk(pairs, source=source)
        await self.store.frontier_mark_done(unique_urls)

    async def _save_results(self, job: CrawlJobResult, save_to: str) -> None:
        path = Path(save_to)
        if not path.suffix:
            path = path.with_suffix(".ndjson")
            save_to = str(path)
            job.saved_to = save_to
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix in (".ndjson", ".jsonl"):
            with path.open("w", encoding="utf-8") as fh:
                for result in job.results:
                    fh.write(json.dumps(serialize_crawl_result(result), ensure_ascii=False) + "\n")
                summary = {
                    "__type": "summary",
                    "schema_version": CRAWL_ARTIFACT_SCHEMA_VERSION,
                    "mode": job.mode,
                    "run_id": job.run_id,
                    "seed_urls": job.seed_urls,
                    "max_urls": job.max_urls,
                    **serialize_job_summary_metadata(job, saved_to=save_to),
                }
                fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
        else:
            payload = serialize_crawl_job(job, saved_to=save_to)
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

        meta = build_run_metadata(job, config=self.config, artifact_path=path)
        sidecar_file = write_run_metadata(meta, path)
        job.run_metadata = meta
        job.sidecar_path = str(sidecar_file)

    def _sample_memory_usage_percent(self) -> float | None:
        return _linux_memory_usage_percent()

    def _current_worker_limit(self) -> int:
        threshold = self.config.memory_high_watermark_percent
        if threshold <= 0:
            return max(1, self.config.max_concurrency)

        usage_percent = self._sample_memory_usage_percent()
        if usage_percent is None:
            return self._effective_worker_limit

        recovery = min(threshold, self.config.memory_recovery_watermark_percent)
        if usage_percent >= threshold and self._effective_worker_limit > 1:
            self._effective_worker_limit -= 1
        elif usage_percent <= recovery and self._effective_worker_limit < self.config.max_concurrency:
            self._effective_worker_limit += 1
        return self._effective_worker_limit

    def _build_browser_runtime(self) -> BrowserRuntime | None:
        if self.config.backend != "playwright":
            return None
        if self.config.obscura_enabled:
            effective_stealth = self.config.obscura_stealth
            if effective_stealth is None and self.config.obscura_managed and not self.config.analytics_detection:
                effective_stealth = True
            return BrowserRuntime(
                provider="obscura",
                cdp_endpoint=f"http://{self.config.obscura_host}:{self.config.obscura_port}",
                managed=self.config.obscura_managed,
                stealth=effective_stealth,
            )
        if self.config.playwright_cdp_endpoint:
            return BrowserRuntime(
                provider="cdp",
                cdp_endpoint=self.config.playwright_cdp_endpoint,
                managed=None,
                stealth=None,
                persistent=None,
                channel=None,
                executable_path=None,
                user_data_dir=None,
                profile_directory=None,
                headless=None,
            )
        return BrowserRuntime(
            provider="chromium",
            cdp_endpoint=None,
            managed=None,
            stealth=None,
            persistent=bool(self.config.playwright_user_data_dir),
            channel=self.config.playwright_browser_channel or None,
            executable_path=self.config.playwright_executable_path or None,
            user_data_dir=self.config.playwright_user_data_dir or None,
            profile_directory=self.config.playwright_profile_directory or None,
            headless=self.config.playwright_headless,
        )

    def _result_to_dict(self, result: CrawlResult) -> dict[str, object]:
        return serialize_crawl_result(result)

    def _priority_score(self, url: str, depth: int) -> float:
        parsed = urlparse(url)
        path_segments = [segment for segment in parsed.path.split("/") if segment]
        score = 100.0
        score -= depth * 5.0
        score -= len(path_segments) * 2.0
        if parsed.query:
            score -= 10.0
        if parsed.path.endswith((".jpg", ".png", ".pdf", ".zip")):
            score -= 20.0
        return score
