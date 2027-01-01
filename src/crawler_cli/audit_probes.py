"""Bounded live producers for the probe-backed observation kinds (ticket 409).

``host-probe``, ``utility-path-probe`` and ``external-link-recheck`` replace the
probes removed with the old audit. Every request goes through
``CrawlEngine.crawl``, so robots rules, the scope predicate, the destination
guard, the rate limiter and the circuit breaker apply to it.

A record carries a ``state``. Only an ``answered`` request fills the fields the
answerers read; a challenge, block, robots refusal, timeout, transport error or
cap leaves them empty, so the question runner counts it as untested and the
collection is partial.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from ipaddress import ip_network
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from .technical_audit_run_checks import _untested_status
from .backends import seed_scope
from .accept_language_audit import _challenge_vendor
from .audit_observations import collection
from .destination_policy import (
    DestinationPolicy,
    DestinationRejection,
    normalize_destination_url,
    resolve_destination,
    select_permitted_address,
)
from .extract import extract_links, extract_page_data
from .redaction import redact_url_without_digest
from .technical_audit_evidence import _profile_value

MAX_HOSTS = 25
MAX_UTILITY_PATHS = 100
MAX_EXTERNAL_TARGETS = 25
MAX_EXTERNAL_INSTANCES = 10_000
MAX_SOURCES_PER_TARGET = 25
MAX_SAME_HOST_HOPS = 5
MAX_REDIRECT_HOPS = 10
PATH_CLASSES = ("protected", "public-utility")

_SOURCE = "crawler-cli technical-audit-observations"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# A redirect hop in one of these states was never requested.
REFUSED_STATES = frozenset(
    {"out_of_scope", "destination_denied", "robots_disallowed", "robots_unavailable", "not_admitted"}
)
_LOGIN_PATH = re.compile(r"(?:^|[/_.-])(?:log-?in|sign-?in|sso|auth|wp-login)(?:$|[/_.?-])", re.I)
_PASSWORD_INPUT = re.compile(r"<input[^>]+type\s*=\s*[\"']?password", re.I)


class ProbeInputError(ValueError):
    """An operator-supplied probe input is unusable; nothing was requested."""


@dataclass(slots=True)
class Fetch:
    """One guarded request, classified."""

    state: str
    url: str
    result: Any = None
    location: str | None = None
    reason: str | None = None

    @property
    def answered(self) -> bool:
        return self.state == "answered"

    @property
    def status(self) -> int | None:
        return int(self.result.status) if self.answered else None


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((str(value) for key, value in headers.items() if key.lower() == name), None)


async def classify(engine: Any, url: str, result: Any) -> tuple[str, str | None]:
    """The ``(state, reason)`` of one crawl result."""
    reason = result.skip_reason
    if reason == "robots_txt_disallow":
        decision = await engine._robots.check(url)
        if decision.matched_rule == "robots.txt unreachable":
            return "robots_unavailable", reason
        return "robots_disallowed", reason
    vendor = _challenge_vendor(result)
    if vendor or reason == "bot_challenge":
        return "challenged", f"challenge:{vendor}" if vendor else reason
    if reason:
        if reason.startswith("scope_manifest_denied:"):
            return "out_of_scope", reason
        if reason.startswith("destination_denied:"):
            return "destination_denied", reason
        if reason.startswith("fetch_error:"):
            return ("timeout" if "timeout" in reason.lower() else "transport_error"), reason
        if reason.startswith("budget_exhausted:") or reason == "body_truncated":
            return "capped", reason
        return "not_admitted", reason
    status = int(result.status or 0)
    if status <= 0:
        return "transport_error", "no_status"
    if _untested_status(status):
        # The same responses run integrity and the site-file checks leave untested.
        if status == 429 or (status == 503 and _header(result.headers, "retry-after")):
            state = "rate_limited"
        elif status >= 500:
            state = "server_error"
        else:
            state = "timeout" if status == 408 else "inconclusive"
        return state, f"http_{status}"
    if status == 403:
        return "blocked", "http_403"
    return "answered", None


async def _check_destination(engine: Any, url: str) -> None:
    """Apply the ``resolver`` destination guard before a request leaves.

    Only aiohttp guards its own connections; curl_cffi and Playwright do not,
    so the probes resolve the name and refuse a denied address themselves. The
    ``pinned`` guard is left to the backend that enforces it.
    """
    config = engine.config
    if config.destination_guard != "resolver":
        return
    _url, hostname, port = normalize_destination_url(url)
    policy = DestinationPolicy(
        allow_private_network=config.allow_private_network,
        allow_networks=tuple(ip_network(cidr, strict=False) for cidr in config.allow_network_cidrs),
    )
    select_permitted_address(await resolve_destination(hostname, port), policy)


async def _fetch_robots(engine: Any, url: str, purpose: str) -> Any:
    """Fetch robots.txt, checking each redirect hop before it is requested."""
    previous = engine.config.follow_redirects
    engine.config.follow_redirects = False
    try:
        for _ in range(MAX_REDIRECT_HOPS + 1):
            # Scope first: a host outside the manifest is not even resolved.
            engine._assert_in_scope(url, "robots")
            await _check_destination(engine, url)
            await engine._rate_limiter.wait()
            response = await engine._fetch_for_purpose(url, purpose)
            location = _header(response.headers, "location") if response.status in _REDIRECTS else None
            if not location:
                return response
            url = urljoin(url, location)
        raise RuntimeError("robots.txt redirect limit")
    finally:
        engine.config.follow_redirects = previous


async def probe_url(engine: Any, url: str) -> Fetch:
    """One guarded request. Redirects are returned, never followed by the backend."""
    # A refusal raised while reading robots.txt leaves the host unreachable, so it is disallowed.
    engine._robots._fetch_response = partial(_fetch_robots, engine)
    if engine.config.url_admission_reason(url, purpose="probe") is None:
        try:
            await _check_destination(engine, url)
        except DestinationRejection as exc:
            return Fetch("destination_denied", url, reason=f"destination_denied:{exc.reason}")
        except OSError as exc:
            return Fetch("transport_error", url, reason=f"fetch_error:{type(exc).__name__}")
    previous = engine.config.follow_redirects
    engine.config.follow_redirects = False
    try:
        result = await engine.crawl(url, purpose="probe")
    finally:
        engine.config.follow_redirects = previous
    state, reason = await classify(engine, url, result)
    location = _header(result.headers, "location") if result.status in _REDIRECTS else None
    return Fetch(state, url, result, urljoin(url, location) if location else None, reason)


async def probe_redirects(engine: Any, url: str) -> Fetch:
    """Follow redirects one guarded request at a time.

    A hop the run may not request ends the chain as ``redirect_refused``.
    """
    with seed_scope([url]):
        return await _probe_redirects(engine, url)


async def _probe_redirects(engine: Any, url: str) -> Fetch:
    fetch = await probe_url(engine, url)
    for _ in range(MAX_REDIRECT_HOPS):
        if not (fetch.answered and fetch.location):
            return fetch
        fetch = await probe_url(engine, fetch.location)
        if fetch.state in REFUSED_STATES:
            return Fetch("redirect_refused", url, reason=f"{fetch.state}: {fetch.reason}")
    if fetch.answered and fetch.location:
        return Fetch("capped", url, reason="redirect_hop_limit")
    return fetch


def _is_login(url: str) -> bool:
    return bool(_LOGIN_PATH.search(urlsplit(url).path))


async def probe_same_host(engine: Any, url: str) -> Fetch:
    """Follow redirects that stay on the requested host, one guarded request each.

    A redirect to a login URL is returned, not followed: it is the access
    control itself, and the login page behind it says nothing about the URL.
    """
    with seed_scope([url]):
        return await _probe_same_host(engine, url)


async def _probe_same_host(engine: Any, url: str) -> Fetch:
    host = urlsplit(url).netloc.lower()
    fetch = await probe_url(engine, url)
    for _ in range(MAX_SAME_HOST_HOPS):
        if (
            not (fetch.answered and fetch.location)
            or urlsplit(fetch.location).netloc.lower() != host
            or _is_login(fetch.location)
        ):
            return fetch
        fetch = await probe_url(engine, fetch.location)
    location = fetch.location
    if fetch.answered and location and urlsplit(location).netloc.lower() == host and not _is_login(location):
        return Fetch("capped", fetch.url, fetch.result, fetch.location, "redirect_hop_limit")
    return fetch


def _noindex(result: Any) -> bool | None:
    """Whether the response says noindex; None when that could not be read."""
    # Read as the crawler does: line by line, generic and Googlebot rules only (ticket 433).
    if extract_page_data("", result.final_url, result.headers).x_robots_tag.noindex:
        return True
    extracted = result.extracted
    if extracted is not None:
        if extracted.meta_robots.noindex or extracted.x_robots_tag.noindex:
            return True
        return None if result.body_truncated else False
    content_type = str(result.content_type or "").lower()
    return False if content_type and "html" not in content_type else None


async def _search_blocked(engine: Any, url: str) -> bool | None:
    """Whether robots.txt keeps Googlebot off *url*; None when robots.txt was not read."""
    rules = await engine._robots.get_rules(url)
    if rules is None:
        parts = urlsplit(url)
        # No rules and no failure means there is no robots.txt to block anything.
        failed = engine._robots.cache.is_failed(f"{parts.scheme.lower()}://{parts.netloc.lower()}")
        return None if failed else False
    parts = urlsplit(url)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return not rules.check(path, "Googlebot").allowed


def _unread(records: Sequence[Mapping[str, object]], key: str) -> str:
    unread = [f"{record[key]} ({record['state']})" for record in records if record.get("state") != "answered"]
    return f"; not answered: {', '.join(unread)}" if unread else ""


def _population(unit: str, eligible: int, selected: int, cap: int) -> dict[str, object]:
    return {
        "unit": unit,
        "eligible_count": eligible,
        "selected_count": selected,
        "omitted_count": eligible - selected,
        "cap": cap,
    }


# --- host-probe ----------------------------------------------------------------


def profile_hosts(profile: Mapping[str, object] | None) -> list[str]:
    value = _profile_value(dict(profile or {}), "nonproduction_hosts")
    hosts = [str(host).strip().casefold() for host in value] if isinstance(value, list) else []
    hosts = list(dict.fromkeys(host for host in hosts if host))
    if not hosts:
        raise ProbeInputError("--probe-hosts needs nonproduction_hosts in --site-profile")
    for host in hosts:
        if urlsplit(f"//{host}").netloc != host or "@" in host:
            raise ProbeInputError(f"nonproduction_hosts entries are bare hostnames, got {host!r}")
    return hosts


async def collect_host_probes(
    engine: Any, hosts: Sequence[str], *, main_host: str, predicate: Any, max_hosts: int = 10
) -> dict[str, object]:
    """``host-probe`` collection for the profile's non-production hosts.

    A host the scope manifest does not authorise is recorded without being
    resolved or requested (the ticket 146 rule).
    """
    if not 1 <= max_hosts <= MAX_HOSTS:
        raise ProbeInputError(f"host probe limit must be 1-{MAX_HOSTS}")
    main = main_host.casefold().removeprefix("www.")
    records: list[dict[str, object]] = []
    for host in hosts[:max_hosts]:
        url = f"https://{host}/"
        record: dict[str, object] = {"host": host, "discovered_via": "site-profile nonproduction_hosts", "status": None}
        records.append(record)
        if not predicate.decide(url, purpose="probe").allowed:
            record["state"] = "not_authorised"
            continue
        fetch = await probe_same_host(engine, url)
        record["state"] = fetch.state
        if record["state"] != "answered":
            record["reason"] = fetch.reason
            if fetch.result is not None and fetch.result.status:
                record["observed_status"] = fetch.result.status
            continue
        result = fetch.result
        canonical = result.extracted.canonical if result.extracted else None
        canonical_host = (urlsplit(canonical).hostname or "").removeprefix("www.") if canonical else ""
        record.update(
            status=fetch.status,
            content_type=result.content_type,
            auth_required=fetch.status == 401 or bool(fetch.location and _is_login(fetch.location)),
            noindex=_noindex(result),
            canonical_to_main_host=None if result.extracted is None else canonical_host == main,
            robots_blocked=await _search_blocked(engine, url),
        )
        if fetch.location:
            record["redirect_target"] = redact_url_without_digest(fetch.location)
    return collection(
        "host-probe",
        records,
        source=f"{_SOURCE} --probe-hosts: guarded unauthenticated request to /",
        scope=f"{len(records)} of {len(hosts)} profile hosts (cap {max_hosts}){_unread(records, 'host')}; "
        "hosts outside the profile list were not searched for",
        # No host discovery is done, so the list is never known to be the whole population.
        coverage_state="partial",
        population=_population("profile hosts", len(hosts), len(records), max_hosts),
    )


# --- utility-path-probe ------------------------------------------------------------


def load_utility_policy(path: str | Path) -> list[tuple[str, str, str | None]]:
    """Read the approved path classes as ``(path_class, path or URL, marker)``.

    The file is ``{"protected": [...], "public-utility": [...]}``. An entry is a
    path, a URL, or ``{"path": ..., "protected_content_marker": ...}`` where the
    marker is text that only the protected content contains.
    """
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProbeInputError(f"could not read utility path policy {path}: {exc}") from exc
    if not isinstance(payload, dict) or set(payload) - set(PATH_CLASSES):
        raise ProbeInputError(f"utility path policy must be an object with keys from {', '.join(PATH_CLASSES)}")
    entries: list[tuple[str, str, str | None]] = []
    for path_class in PATH_CLASSES:
        values = payload.get(path_class, [])
        if not isinstance(values, list):
            raise ProbeInputError(f"utility path policy {path_class!r} must be a list")
        for value in values:
            item = value if isinstance(value, dict) else {"path": value}
            target, marker = item.get("path"), item.get("protected_content_marker")
            if not isinstance(target, str) or not target.startswith(("/", "http://", "https://")):
                raise ProbeInputError(f"utility path entries need a /path or an absolute URL, got {value!r}")
            if marker is not None and (not isinstance(marker, str) or not marker):
                raise ProbeInputError("protected_content_marker must be non-empty text")
            entries.append((path_class, target, marker))
    if not entries:
        raise ProbeInputError("utility path policy lists no paths")
    return entries


async def collect_utility_path_probes(
    engine: Any,
    policy: Sequence[tuple[str, str, str | None]],
    *,
    seed_origins: Sequence[str],
    max_urls: int = 20,
) -> dict[str, object]:
    """``utility-path-probe`` collection: one unauthenticated request per approved URL."""
    if not 1 <= max_urls <= MAX_UTILITY_PATHS:
        raise ProbeInputError(f"utility path limit must be 1-{MAX_UTILITY_PATHS}")
    targets: dict[str, tuple[str, str | None]] = {}
    for path_class, target, marker in policy:
        for origin in seed_origins:
            targets.setdefault(urljoin(origin, target), (path_class, marker))
    records: list[dict[str, object]] = []
    for url, (path_class, marker) in list(targets.items())[:max_urls]:
        record: dict[str, object] = {"url": redact_url_without_digest(url), "path_class": path_class, "status": None}
        records.append(record)
        fetch = await probe_same_host(engine, url)
        record["state"] = fetch.state
        if record["state"] != "answered":
            record["reason"] = fetch.reason
            if fetch.result is not None and fetch.result.status:
                record["observed_status"] = fetch.result.status
            if fetch.state == "robots_disallowed":
                record["robots_blocked"] = await _search_blocked(engine, url)
            continue
        if path_class == "protected":
            record.update(_protected_evidence(fetch, marker))
        else:
            record["status"] = fetch.status
            record["robots_blocked"] = await _search_blocked(engine, url)
            # Only a served page has indexing controls to judge.
            if fetch.status is not None and 200 <= fetch.status < 300:
                record["noindex"] = _noindex(fetch.result)
        needed = "exposes_content" if path_class == "protected" else "noindex"
        if record.get(needed) is None:
            record["state"] = "inconclusive"
    complete = len(records) == len(targets) and all(record["state"] == "answered" for record in records)
    return collection(
        "utility-path-probe",
        records,
        source=f"{_SOURCE} --probe-utility-paths: guarded unauthenticated requests",
        scope=f"{len(records)} of {len(targets)} approved URLs (cap {max_urls}){_unread(records, 'url')}",
        coverage_state="complete" if complete else "partial",
        population=_population("approved URLs", len(targets), len(records), max_urls),
    )


def _protected_evidence(fetch: Fetch, marker: str | None) -> dict[str, object]:
    """Exposure fields for a protected URL; ``exposes_content`` is left out when unproven.

    A 200 alone proves nothing: it is an exposure only when the operator's
    marker is in the body, and clean only when the marker is absent from a page
    that asks for a password.
    """
    status = fetch.status
    assert status is not None
    denied: dict[str, object] = {"status": status, "exposes_content": False}
    if status == 401:
        return {**denied, "auth_required": True}
    if status in {404, 410}:
        return {**denied, "auth_required": False}
    if fetch.location:
        if _is_login(fetch.location):
            return {**denied, "auth_required": True}
        return {"status": status}
    result = fetch.result
    if not 200 <= status < 300:
        return {"status": status}
    body = result.raw_html or ""
    if marker and marker in body:
        return {"status": status, "auth_required": False, "exposes_content": True}
    if marker and _PASSWORD_INPUT.search(body) and not result.body_truncated:
        return {**denied, "auth_required": True}
    return {"status": status}


# --- external-link-recheck ---------------------------------------------------------


@dataclass(slots=True)
class ExternalLinks:
    """Outbound links of a run: ``target -> source -> rel`` (None when the anchor has none)."""

    targets: dict[str, dict[str, str | None]]
    instance_count: int = 0
    truncated_count: int = 0
    page_count: int = 0

    def add_page(self, source_url: str, html: str, *, site_hosts: Sequence[str] = ()) -> None:
        self.page_count += 1
        own = {(urlsplit(source_url).hostname or "").casefold().removeprefix("www.")}
        own |= {host.casefold().removeprefix("www.") for host in site_hosts}
        for link in extract_links(html, source_url, same_host_only=False):
            parts = urlsplit(link.href)
            host = (parts.hostname or "").casefold().removeprefix("www.")
            if parts.scheme not in {"http", "https"} or not host or host in own or "@" in parts.netloc:
                continue
            if self.instance_count >= MAX_EXTERNAL_INSTANCES:
                self.truncated_count += 1
                continue
            self.instance_count += 1
            target = parts._replace(fragment="").geturl()
            rel = " ".join(link.rel).casefold() or None
            sources = self.targets.setdefault(target, {})
            # Several anchors to one target on a page: keep the least qualified rel.
            if source_url not in sources or not _qualified(rel):
                sources[source_url] = rel


def _qualified(rel: str | None) -> bool:
    return bool({"sponsored", "nofollow"} & set((rel or "").split()))


def _link_verdict(fetch: Fetch) -> str:
    """``broken``, ``working``, ``blocked`` or ``untested``: what one attempt shows."""
    if fetch.state == "blocked" or fetch.status == 401:
        return "blocked"
    if fetch.status is not None and fetch.status >= 400:
        return "broken"
    if fetch.status is not None and fetch.status < 300:
        return "working"
    return "untested"


async def _confirm_link(engine: Any, url: str) -> tuple[str, int | None, str | None]:
    """The ``(state, status, reason)`` of one target.

    A link is broken only when both attempts say so themselves. A working retry
    clears it; anything else after a failure leaves it inconclusive.
    """
    first = await probe_redirects(engine, url)
    verdict = _link_verdict(first)
    if verdict != "broken" and first.state not in {"timeout", "transport_error"}:
        return first.state, first.status, first.reason
    second = await probe_redirects(engine, url)
    again = _link_verdict(second)
    if again == "working" or (again == "broken" and verdict == "broken"):
        return second.state, second.status, second.reason
    if verdict == "broken" or again == "broken":
        return "inconclusive", None, f"first {first.status or first.state}, retry {second.status or second.state}"
    return second.state, second.status, second.reason


async def collect_external_link_rechecks(
    engine: Any,
    links: ExternalLinks,
    *,
    predicate: Any,
    max_targets: int = MAX_EXTERNAL_TARGETS,
    pages_without_html: int = 0,
) -> dict[str, object]:
    """``external-link-recheck`` collection for a bounded, deterministic set of targets.

    Only targets the scope manifest authorises are requested. A broken status,
    timeout or transport error is tried once more, see :func:`_confirm_link`.
    """
    if not 1 <= max_targets <= MAX_EXTERNAL_TARGETS:
        raise ProbeInputError(f"external link limit must be 1-{MAX_EXTERNAL_TARGETS}")
    ordered = sorted(links.targets)
    allowed = [target for target in ordered if predicate.decide(target, purpose="probe").allowed]
    selected = allowed[:max_targets]
    outcomes: dict[str, tuple[str, int | None, str | None]] = {}
    for target in selected:
        state, status, reason = await _confirm_link(engine, target)
        if status == 401:
            state, status = "blocked", None
        elif status is not None and 300 <= status < 400:
            state, status = "capped", None  # an unfollowed redirect is not a final status
        outcomes[target] = (state, status, reason)

    records: list[dict[str, object]] = []
    omitted_sources = 0
    for target in ordered:
        state, status, reason = outcomes.get(target, ("capped" if target in allowed else "out_of_scope", None, None))
        sources = sorted(links.targets[target].items())
        omitted_sources += max(0, len(sources) - MAX_SOURCES_PER_TARGET)
        for source_url, rel in sources[:MAX_SOURCES_PER_TARGET]:
            record: dict[str, object] = {
                "source_url": redact_url_without_digest(source_url),
                "target_url": redact_url_without_digest(target),
                "status": status,
                "rel": rel,
                "state": state,
            }
            if reason:
                record["reason"] = reason
            records.append(record)

    states: dict[str, int] = {}
    for target in ordered:
        state = outcomes.get(target, ("capped" if target in allowed else "out_of_scope",))[0]
        states[str(state)] = states.get(str(state), 0) + 1
    scope = (
        f"{len(selected)} of {len(ordered)} distinct external targets requested (cap {max_targets}); "
        f"links from {links.page_count} stored pages"
    )
    if states:
        scope += "; targets by state: " + ", ".join(f"{name} {count}" for name, count in sorted(states.items()))
    gaps = {
        "pages without stored HTML": pages_without_html,
        "link instances over the cap": links.truncated_count,
        "source pages over the per-target cap": omitted_sources,
    }
    scope += "".join(f"; {name}: {count}" for name, count in gaps.items() if count)
    complete = bool(links.page_count) and set(states) <= {"answered"} and not any(gaps.values())
    return collection(
        "external-link-recheck",
        records,
        source=f"{_SOURCE} --recheck-external-links: scope-authorised requests for links in stored HTML",
        scope=scope,
        coverage_state="complete" if complete else "partial",
        population=_population("external targets", len(ordered), len(selected), max_targets),
    )
