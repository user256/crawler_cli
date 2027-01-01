"""Bounded current robots.txt and XML sitemap evidence collection."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import TYPE_CHECKING, Mapping, Sequence
from urllib.parse import urldefrag, parse_qsl, urlsplit, urlunsplit

from .extract import extract_page_data
from .backends import seed_scope
from .authorisation import ScopeDecision, ScopeManifestDenied
from .redaction import redact_url_without_digest
from .robots import _path_with_query
from .sitemap import SitemapDocument, SitemapParser, discover_sitemap_paths

if TYPE_CHECKING:
    from .engine import CrawlEngine


class _HostScope:
    """Narrow live-audit requests to persisted run origins and allowed hosts."""

    def __init__(self, origins: Sequence[str], allowed_hosts: set[str], delegate=None) -> None:
        self.origins = {_origin(value).lower() for value in origins}
        self.allowed_hosts = {host.lower() for host in allowed_hosts}
        self.delegate = delegate

    def decide(self, url: str, *, purpose: str = "discovered", method: str = "GET") -> ScopeDecision:
        parsed = urlsplit(url)
        netloc = parsed.netloc.lower()
        allowed = parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname) and "@" not in netloc
        allowed = allowed and (_origin(url).lower() in self.origins or netloc in self.allowed_hosts)
        if not allowed:
            return ScopeDecision(False, "origin", url)
        if self.delegate is not None:
            return self.delegate.decide(url, purpose=purpose, method=method)
        return ScopeDecision(True, None, url)

    def require(self, url: str, *, purpose: str = "discovered", method: str = "GET") -> None:
        decision = self.decide(url, purpose=purpose, method=method)
        if not decision.allowed:
            raise ScopeManifestDenied(url, decision.reason or "origin")


def build_site_file_scope(seed_origins: Sequence[str], allowed_hosts: set[str], delegate=None) -> _HostScope:
    """Combine explicit run-host boundaries with an optional authorization manifest."""
    return _HostScope(seed_origins, allowed_hosts, delegate)


async def collect_current_site_files(
    engine: CrawlEngine,
    *,
    seed_origins: Sequence[str],
    allowed_hosts: set[str],
    historical_pages: Mapping[str, Mapping[str, object]],
    max_sitemaps: int = 100,
    max_urls: int = 100_000,
    max_live_samples: int = 25,
    max_depth: int = 3,
) -> dict[str, object]:
    """Collect current robots/sitemap evidence without fetching robots-denied URLs.

    All outbound requests pass through ``CrawlEngine``'s guarded fetch path.
    Robots-disallowed sitemap documents and page samples are recorded as
    unavailable with the matching rule, and are never requested.
    """
    with seed_scope(seed_origins):
        return await _collect_current_site_files(
            engine,
            seed_origins=seed_origins,
            allowed_hosts=allowed_hosts,
            historical_pages=historical_pages,
            max_sitemaps=max_sitemaps,
            max_urls=max_urls,
            max_live_samples=max_live_samples,
            max_depth=max_depth,
        )


async def _collect_current_site_files(
    engine: CrawlEngine,
    *,
    seed_origins: Sequence[str],
    allowed_hosts: set[str],
    historical_pages: Mapping[str, Mapping[str, object]],
    max_sitemaps: int = 100,
    max_urls: int = 100_000,
    max_live_samples: int = 25,
    max_depth: int = 3,
) -> dict[str, object]:
    if not seed_origins or max_sitemaps < 1 or max_urls < 1 or max_live_samples < 0 or max_depth < 0:
        raise ValueError("site-file collection requires origins and positive bounded budgets")
    parser = SitemapParser()
    seeds = {_origin(value).lower() for value in seed_origins}
    hosts = {host.lower() for host in allowed_hosts}
    robots_records: dict[str, dict[str, object]] = {}
    robots_rules: dict[str, object] = {}

    async def get_rules(url: str):
        origin = _origin(url)
        if origin not in robots_rules:
            rules = await engine._robots.get_rules(origin)
            robots_rules[origin] = rules
            if rules is None:
                robots_records[origin] = {
                    "source_url": _safe_url(f"{origin}/robots.txt"),
                    "state": "unavailable_or_unreachable",
                    "http_status": None,
                    "matched_controls": [],
                    "sitemaps": [],
                    "truncated": origin.lower() in getattr(engine._robots, "truncated_origins", ()),
                }
            else:
                raw = str(getattr(rules, "raw_content", ""))
                controls = _robots_controls(rules, origin, engine.config.effective_user_agent(origin))
                directives = list(rules.sitemaps())
                malformed = [_safe_url(line.strip()) for line in raw.splitlines() if _looks_like_bare_sitemap(line)]
                robots_records[origin] = {
                    "source_url": _safe_url(str(rules.source_url)),
                    "state": "fetched",
                    "http_status": getattr(rules, "http_status", None),
                    "content_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                    "line_count": len(raw.splitlines()),
                    "matched_controls": controls,
                    "sitemaps": [_safe_url(value) for value in directives],
                    "malformed_bare_sitemap_lines": malformed,
                    "looks_like_html": raw.lstrip().startswith("<"),
                    "root_allowed": rules.check("/", "Googlebot").allowed,
                }
        return robots_rules[origin]

    async def googlebot_allowed(url: str) -> bool | None:
        """Whether the current robots.txt lets Googlebot fetch *url*; None when unknown.

        Origins outside the run's host boundary are left unknown, not requested.
        """
        if _origin(url).lower() not in seeds and urlsplit(url).netloc.lower() not in hosts:
            return None
        rules = await get_rules(url)
        if rules is None or getattr(rules, "http_status", None) not in {200, 404, 410}:
            return None
        return rules.check(_path_with_query(url), "Googlebot").allowed

    sitemap_urls: list[tuple[str, str, int]] = []
    rejected_sitemaps: list[dict[str, object]] = []
    for seed in seed_origins:
        rules = await get_rules(seed)
        if rules is None or getattr(rules, "http_status", None) == 0:
            continue
        declared = list(rules.sitemaps())
        raw = str(getattr(rules, "raw_content", ""))
        bare = [line.strip() for line in raw.splitlines() if _looks_like_bare_sitemap(line)]
        for url in [*declared, *bare, *discover_sitemap_paths(seed)]:
            sitemap_urls.append(
                (
                    url,
                    "robots_declared"
                    if url in declared
                    else ("malformed_bare_line" if url in bare else "well_known_path"),
                    0,
                )
            )

    fetched: set[str] = set()
    documents: list[dict[str, object]] = []
    sitemap_entries: list[dict[str, object]] = []
    complete = True
    # One FIFO per priority: what the site declares is read before paths that are
    # only guessed. Each holds no more than could ever be requested.
    queues: tuple[deque[tuple[str, str, int]], ...] = (deque(), deque(), deque())
    queue_limit = 2 * max_sitemaps
    queued: dict[str, int] = {}
    omitted = 0
    document: dict[str, object] | None
    # A document is identified by where its redirects end, and read once.
    by_requested: dict[str, dict[str, object]] = {}
    by_final_url: dict[str, dict[str, object]] = {}
    parsed_documents: list[tuple[dict[str, object], SitemapDocument, str, str]] = []
    fingerprints: set[str] = set()
    retained_urls = 0
    aliases = 0

    def enqueue(url: str, discovery_source: str, depth: int) -> None:
        nonlocal omitted
        priority = _SOURCE_PRIORITY[discovery_source]
        known = by_final_url.get(url) or by_requested.get(url)
        if known is not None:
            _add_alias(known, url, discovery_source)
        elif priority < queued.get(url, len(queues)):
            if len(queues[priority]) < queue_limit:
                queued[url] = priority
                queues[priority].append((url, discovery_source, depth))
            elif url not in queued:
                omitted += 1  # a reference: the URL is not remembered, so repeats count again

    for url, discovery_source, depth in sitemap_urls:
        enqueue(url, discovery_source, depth)
    # An unreadable robots.txt hides whatever sitemaps it declares.
    for seed in seed_origins:
        rules = await get_rules(seed)
        if rules is None or getattr(rules, "http_status", None) == 0:
            complete = False
    while any(queues):
        url, discovery_source, depth = next(queue for queue in queues if queue).popleft()
        if url in fetched:
            continue
        if url in by_final_url:
            _add_alias(by_final_url[url], url, discovery_source)
            continue
        # Copies are refunded, but requests stay bounded at twice the cap.
        if len(fetched) - min(aliases, max_sitemaps) >= max_sitemaps:
            left = [url, *(item[0] for queue in queues for item in queue)]
            unread = {item for item in left if item not in fetched and item not in by_final_url}
            omitted += len(unread)
            break
        fetched.add(url)
        reason = engine._sitemap_url_reject_reason(url, list(seed_origins), check_path=False)
        if reason:
            rejected_sitemaps.append({"url": _safe_url(url), "reason": reason})
            continue
        rules = await get_rules(url)
        if rules is None:
            document = {"url": _safe_url(url), "state": "robots_unavailable", "discovery_source": discovery_source}
            document["url_digest_sha256"] = _digest(url)
            documents.append(document)
            by_requested[url] = document
            complete = False
            continue
        decision = await engine._robots.check(url)
        if not decision.allowed:
            document = {
                "url": _safe_url(url),
                "state": "robots_disallowed_not_fetched",
                "matched_rule": decision.matched_rule,
                "matched_user_agent": decision.matched_user_agent,
                "discovery_source": discovery_source,
                "url_digest_sha256": _digest(url),
            }
            documents.append(document)
            by_requested[url] = document
            complete = False
            continue
        skipped: list[str] = []
        response = await engine._bounded_fetch_response(url, on_skip=skipped.append)
        if response is None or response.body_truncated:
            # A prefix is not a sitemap: record it and parse nothing from it.
            cut = response is not None or any(reason.startswith("truncated:") for reason in skipped)
            state = "truncated" if cut else "fetch_unavailable"
            document = {"url": _safe_url(url), "state": state, "discovery_source": discovery_source}
            document["url_digest_sha256"] = _digest(url)
            documents.append(document)
            by_requested[url] = document
            complete = False
            continue
        final_url = urldefrag(response.url or url).url
        if final_url in by_final_url:
            _add_alias(by_final_url[final_url], url, discovery_source)
            aliases += 1
            continue
        document = {
            "url": _safe_url(url),
            "url_digest_sha256": _digest(url),
            "final_url": _safe_url(response.url),
            "http_status": response.status,
            "content_type": _header(response.headers, "content-type"),
            "wire_bytes": response.wire_bytes,
            "decoded_bytes": response.decoded_bytes,
            "elapsed_seconds": response.elapsed_seconds,
            "redirect_chain": [
                {"url": _safe_url(str(hop.get("url") or "")), "status": hop.get("status")}
                for hop in response.redirect_chain
                if isinstance(hop, Mapping)
            ],
            "response_headers": _safe_headers(response.headers),
            "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "discovery_source": discovery_source,
        }
        by_final_url[final_url] = by_requested[url] = document
        documents.append(document)
        if response.status != 200:
            document["state"] = "http_error"
            continue
        content_type = _header(response.headers, "content-type")
        try:
            parsed = parser.parse(final_url, response.body, content_type)
            if parsed.kind == "text" and not parsed.urls and response.body.strip():
                raise ValueError("no URLs in a text sitemap")
        except Exception as exc:
            parsed = None
            document["parse_error_type"] = type(exc).__name__
        if _is_html_page(response.body, content_type, parsed):
            document["state"] = "html_page"
            document.pop("parse_error_type", None)
            continue
        if parsed is None:
            document["state"] = "parse_error"
            continue
        document["state"] = "parsed"
        document["kind"] = parsed.kind
        document["url_count"] = len(parsed.urls)
        document["child_count"] = len(parsed.children)
        document["content_sha256"] = hashlib.sha256(response.body).hexdigest()
        fingerprint = hashlib.sha256(repr((parsed.kind, parsed.urls, parsed.children)).encode()).hexdigest()
        if discovery_source == "well_known_path" and fingerprint in fingerprints:
            aliases += 1
        fingerprints.add(fingerprint)
        # Hold no more URLs than can be reported; a guessed copy may yet be dropped.
        guessed = discovery_source == "well_known_path"
        room = max_urls + 1 if guessed else max(0, max_urls + 1 - retained_urls)
        if len(parsed.urls) > room:
            complete = False
        del parsed.urls[room:]
        retained_urls += 0 if guessed else len(parsed.urls)
        parsed_documents.append((document, parsed, final_url, fingerprint))
        if parsed.kind == "sitemap_index" and parsed.children:
            if depth >= max_depth:
                complete = False
                rejected_sitemaps.append(
                    {
                        "url": _safe_url(parsed.children[0]),
                        "reason": "max_sitemap_depth",
                        "omitted_count": len(parsed.children),
                    }
                )
            else:
                for child in parsed.children:
                    enqueue(child, "sitemap_index_child", depth + 1)
            parsed.children.clear()  # queued or counted; child_count keeps the total
    if omitted:
        complete = False
        rejected_sitemaps.append({"url": None, "reason": "max_sitemaps_budget", "omitted_count": omitted})

    # Every route to each document is now known, so judge what each one was.
    for document in documents:
        guessed = document["discovery_source"] == "well_known_path"
        if guessed and document["state"] == "http_error" and document.get("http_status") == 404:
            document["state"] = "not_found"
        if document["state"] in {"http_error", "parse_error"} or (document["state"] == "html_page" and not guessed):
            complete = False
    # A guessed path is not a submitted sitemap: its copy of another file is set
    # aside. Two files the site declares or lists are never merged.
    originals: dict[str, dict[str, object]] = {}
    dropped: set[int] = set()
    for document, _parsed, _final_url, fingerprint in sorted(
        parsed_documents, key=lambda row: row[0]["discovery_source"] == "well_known_path"
    ):
        original = originals.setdefault(fingerprint, document)
        if original is not document and document["discovery_source"] == "well_known_path":
            copies = original.setdefault("identical_copies", [])
            if isinstance(copies, list):
                routes = document.get("aliases", [])
                copies.append({"url": document["url"], "discovery_source": document["discovery_source"]})
                copies.extend(routes if isinstance(routes, list) else [])
            dropped.add(id(document))
    documents = [document for document in documents if id(document) not in dropped]

    for document, parsed, final_url, _fingerprint in parsed_documents:
        if id(document) in dropped:
            continue
        for item in parsed.urls:
            if len(sitemap_entries) >= max_urls:
                complete = False
                break
            url_reason = engine._sitemap_url_reject_reason(item.loc, list(seed_origins), check_path=True)
            sitemap_entries.append(
                {
                    "url": _safe_url(item.loc),
                    "_raw_url": item.loc,
                    "url_digest_sha256": _digest(item.loc),
                    "source_sitemap": _safe_url(final_url),
                    "source_sitemap_digest_sha256": _digest(final_url),
                    "lastmod": item.lastmod,
                    "lastmod_state": _lastmod_state(item.lastmod),
                    "hreflang": [
                        {"hreflang": link.hreflang, "href": _safe_url(link.href)} for link in item.hreflang_links
                    ],
                    "historical_crawl": "crawled" if item.loc in historical_pages else "not_crawled_in_selected_run",
                    "historical_status": historical_pages.get(item.loc, {}).get("final_status_code"),
                    "historical_initial_status": historical_pages.get(item.loc, {}).get("initial_status_code"),
                    "robots_allowed": await googlebot_allowed(item.loc) if url_reason is None else None,
                    "historical_indexable": historical_pages.get(item.loc, {}).get("overall_indexable"),
                    "historical_canonical_state": _canonical_state(
                        item.loc, historical_pages.get(item.loc, {}).get("canonical_urls_json")
                    ),
                    "admission_state": "in_scope" if url_reason is None else "not_admitted",
                    **({"admission_reason": url_reason} if url_reason else {}),
                }
            )
    # "Consistent with the crawl": is any page the run found indexable blocked now?
    evaluated: Counter[str] = Counter()
    blocked: dict[str, list[str]] = defaultdict(list)
    unevaluated = 0
    for page_url, page in historical_pages.items():
        if page.get("overall_indexable") is False:
            continue
        if page.get("overall_indexable") is not True:
            unevaluated += 1
            continue
        allowed = await googlebot_allowed(page_url)
        if allowed is None:
            unevaluated += 1
            continue
        evaluated[_origin(page_url)] += 1
        if not allowed:
            blocked[_origin(page_url)].append(_safe_url(page_url))
    for origin, record in robots_records.items():
        record["evaluated_indexable_url_count"] = evaluated[origin]
        record["blocked_indexable_urls"] = blocked.get(origin, [])
    live_samples = await _fetch_live_samples(
        engine,
        sitemap_entries,
        historical_pages=historical_pages,
        max_samples=max_live_samples,
        get_rules=get_rules,
    )
    duplicates = Counter(str(entry["_raw_url"]) for entry in sitemap_entries)
    duplicate_urls = sorted(url for url, count in duplicates.items() if count > 1)
    validation = [
        {
            "candidate_type": "duplicate_sitemap_url",
            "url": _safe_url(url),
            "url_digest_sha256": hashlib.sha256(url.encode()).hexdigest(),
            "occurrence_count": duplicates[url],
        }
        for url in duplicate_urls
    ]
    for robots in robots_records.values():
        malformed_values = robots.get("malformed_bare_sitemap_lines", [])
        for malformed in malformed_values if isinstance(malformed_values, list) else []:
            validation.append(
                {
                    "candidate_type": "malformed_bare_sitemap_declaration",
                    "url": malformed,
                    "qualification": "robots_sitemap_prefix_missing",
                }
            )
        controls = robots.get("matched_controls", [])
        if isinstance(controls, list):
            outcomes = {bool(item.get("allowed")) for item in controls if isinstance(item, Mapping)}
            if outcomes != {True, False}:
                validation.append(
                    {
                        "candidate_type": "robots_controls_incomplete",
                        "url": robots.get("source_url"),
                        "qualification": "one_or_both_actual_allow_block_controls_not_available",
                    }
                )
    for entry in sitemap_entries:
        url = urlsplit(str(entry["url"]))
        sitemap_url = urlsplit(str(entry["source_sitemap"]))
        if url.scheme and sitemap_url.scheme and url.scheme != sitemap_url.scheme:
            validation.append(
                {
                    "candidate_type": "sitemap_protocol_mismatch_review",
                    "url": entry["url"],
                    "source_sitemap": entry["source_sitemap"],
                    "qualification": "verify_host_configuration",
                }
            )
        if url.netloc and sitemap_url.netloc and url.netloc.lower() != sitemap_url.netloc.lower():
            validation.append(
                {
                    "candidate_type": "sitemap_host_mismatch_review",
                    "url": entry["url"],
                    "source_sitemap": entry["source_sitemap"],
                    "qualification": "cross_host_may_be_intentional",
                }
            )
        if entry["lastmod_state"] != "credible_or_absent":
            validation.append(
                {
                    "candidate_type": "sitemap_lastmod_review",
                    "url": entry["url"],
                    "lastmod": entry["lastmod"],
                    "lastmod_state": entry["lastmod_state"],
                }
            )
        seen_languages: set[str] = set()
        alternates = entry.get("hreflang", [])
        for alternate in alternates if isinstance(alternates, list) else []:
            if not isinstance(alternate, Mapping):
                continue
            code = str(alternate.get("hreflang") or "").lower()
            href = str(alternate.get("href") or "")
            if code in seen_languages:
                validation.append(
                    {
                        "candidate_type": "duplicate_sitemap_hreflang_language",
                        "url": entry["url"],
                        "hreflang": code,
                        "qualification": "review_duplicate_annotation",
                    }
                )
            seen_languages.add(code)
            if code != "x-default" and not re.fullmatch(r"(?:[a-z]{2,3}|[a-z]{4}|[a-z]{5,8})(?:-[a-z0-9]{1,8})*", code):
                validation.append(
                    {"candidate_type": "invalid_sitemap_hreflang_syntax", "url": entry["url"], "hreflang": code}
                )
            target_path = urlsplit(href).path.strip("/").split("/")
            target_locale = target_path[0].lower() if target_path else ""
            if code != "x-default" and re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?", target_locale):
                if target_locale.split("-", 1)[0] != code.split("-", 1)[0]:
                    validation.append(
                        {
                            "candidate_type": "sitemap_hreflang_path_locale_review",
                            "url": entry["url"],
                            "href": href,
                            "hreflang": code,
                            "qualification": "path_segment_is_only_a_locale_heuristic",
                        }
                    )
    if len(sitemap_entries) >= max_urls:
        complete = False
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    graph_join_urls = [
        {
            "url": str(entry["_raw_url"]),
            "source": "sitemap",
            "observed_at": observed_at,
            "source_sitemap": str(entry["source_sitemap"]),
            "historical_status": str(entry["historical_status"]) if entry.get("historical_status") is not None else "",
            "historical_indexable": str(entry["historical_indexable"])
            if entry.get("historical_indexable") is not None
            else "",
            "historical_canonical_state": str(entry.get("historical_canonical_state") or "unknown"),
        }
        for entry in sitemap_entries
        if entry.get("admission_state") == "in_scope"
    ]
    return {
        "record_type": "coverage",
        "observed_at": observed_at,
        "complete": complete,
        "seed_origins": [_safe_url(origin) for origin in seed_origins],
        "allowed_host_count": len(allowed_hosts),
        "robots_documents": list(robots_records.values()),
        "robots_unevaluated_indexable_url_count": unevaluated,
        "sitemap_document_count": len(documents),
        "sitemap_entry_count": len(sitemap_entries),
        "unique_sitemap_url_count": len(duplicates),
        "duplicate_sitemap_url_count": len(duplicate_urls),
        "rejected_sitemaps": rejected_sitemaps,
        "documents": documents,
        "entries": [{key: value for key, value in entry.items() if key != "_raw_url"} for entry in sitemap_entries],
        "_graph_join_urls": graph_join_urls,
        "live_samples": live_samples,
        "validation_candidates": validation,
        "sampling": "deterministic round-robin by crawl state, locale and path-template proxy",
    }


def project_current_site_files(collected: Mapping[str, object]) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
    """Separate public sitemap evidence from private raw URL graph-join inputs."""
    coverage_keys = {
        "record_type",
        "observed_at",
        "complete",
        "seed_origins",
        "allowed_host_count",
        "sitemap_document_count",
        "sitemap_entry_count",
        "unique_sitemap_url_count",
        "duplicate_sitemap_url_count",
        "sampling",
    }
    coverage = {key: value for key, value in collected.items() if key in coverage_keys}
    inventory = {
        "record_type": "inventory",
        **{
            key: value
            for key, value in collected.items()
            if key not in coverage_keys and key not in {"validation_candidates", "_graph_join_urls"}
        },
    }
    validation = collected.get("validation_candidates", [])
    validation_rows = validation if isinstance(validation, list) else []
    candidates = [dict(row, record_type="candidate") for row in validation_rows if isinstance(row, Mapping)]
    graph_urls = collected.get("_graph_join_urls", [])
    graph_rows = graph_urls if isinstance(graph_urls, list) else []
    safe_graph_urls = [
        {str(key): str(value) for key, value in row.items() if value is not None}
        for row in graph_rows
        if isinstance(row, Mapping) and row.get("url") and row.get("source")
    ]
    return [coverage, inventory, *candidates], safe_graph_urls


async def _fetch_live_samples(engine, entries, *, historical_pages, max_samples, get_rules):
    if max_samples == 0:
        return []
    candidates = []
    seen = set()
    for entry in entries:
        raw_url = str(entry.get("_raw_url") or "")
        if not raw_url or raw_url in seen or entry.get("admission_state") != "in_scope":
            continue
        seen.add(raw_url)
        path = urlsplit(raw_url).path.strip("/").split("/")
        first = path[0] if path else "root"
        locale = first.lower() if re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?", first, re.I) else "unknown"
        template = path[1] if locale != "unknown" and len(path) > 1 else first
        crawl_state = "crawled" if raw_url in historical_pages else "not_crawled_in_selected_run"
        candidates.append((crawl_state, locale, template, raw_url, entry))
    by_stratum: dict[tuple[str, str, str], list[tuple[str, dict[str, object]]]] = defaultdict(list)
    for crawl_state, locale, template, url, entry in candidates:
        by_stratum[(crawl_state, locale, template)].append((url, entry))
    selected = []
    strata = sorted(by_stratum)
    while strata and len(selected) < max_samples:
        remaining = []
        for stratum in strata:
            group = by_stratum[stratum]
            if group:
                selected.append((stratum, *group.pop(0)))
                if len(selected) >= max_samples:
                    break
            if group:
                remaining.append(stratum)
        strata = remaining
    samples = []
    for (crawl_state, locale, template), url, entry in selected:
        rules = await get_rules(url)
        if rules is None:
            samples.append(
                {"url": _safe_url(url), "url_digest_sha256": _digest(url), "state": "robots_unavailable_no_fetch"}
            )
            continue
        decision = await engine._robots.check(url)
        if not decision.allowed:
            samples.append(
                {
                    "url": _safe_url(url),
                    "url_digest_sha256": _digest(url),
                    "state": "robots_disallowed_not_fetched",
                    "matched_rule": decision.matched_rule,
                    "matched_user_agent": decision.matched_user_agent,
                }
            )
            continue
        skipped: list[str] = []
        response = await engine._bounded_fetch_response(url, on_skip=skipped.append)
        sample = {
            "url": _safe_url(url),
            "url_digest_sha256": _digest(url),
            "crawl_state": crawl_state,
            "locale_stratum": locale,
            "template_path_stratum": template,
            "state": "fetch_unavailable" if response is None else "fetched",
            "historical_status": historical_pages.get(url, {}).get("final_status_code"),
        }
        if any(reason.startswith("truncated:") for reason in skipped):
            sample["body_truncated"] = True
        if response is not None:
            sample.update(
                {
                    "http_status": response.status,
                    "final_url": _safe_url(response.url),
                    "content_type": _header(response.headers, "content-type"),
                    "body_truncated": response.body_truncated,
                    "elapsed_seconds": response.elapsed_seconds,
                    "redirect_chain": [
                        {"url": _safe_url(str(hop.get("url") or "")), "status": hop.get("status")}
                        for hop in response.redirect_chain
                        if isinstance(hop, Mapping)
                    ],
                    "response_headers": _safe_headers(response.headers),
                }
            )
            is_html = "html" in (_header(response.headers, "content-type") or "").lower()
            if response.status == 200 and not is_html:
                # A header noindex applies to any file type.
                if extract_page_data("", response.url, response.headers).x_robots_tag.noindex:
                    sample["indexable_by_saved_directives"] = False
            if response.status == 200 and is_html:
                extracted = extract_page_data(response.text, response.url, response.headers)
                sample.update(
                    {
                        "title_present": bool(extracted.title),
                        "description_present": bool(extracted.meta_description),
                        "canonical_channels": [
                            {"source": item.get("source"), "href": _safe_url(str(item.get("href") or ""))}
                            for item in extracted.canonical_evidence
                        ],
                        "indexable_by_saved_directives": not extracted.meta_robots.noindex
                        and not extracted.x_robots_tag.noindex,
                    }
                )
        samples.append(sample)
    return samples


_SOURCE_PRIORITY = {"robots_declared": 0, "malformed_bare_line": 1, "sitemap_index_child": 1, "well_known_path": 2}


def _is_html_page(body: bytes, content_type: str | None, parsed: SitemapDocument | None) -> bool:
    """Whether a 200 response is a web page rather than a sitemap of any kind."""
    head = body[:4096].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html")):
        return True
    if (parsed is not None and (parsed.urls or parsed.children)) or b"<urlset" in head or b"<sitemapindex" in head:
        return False
    return "html" in (content_type or "").lower() or b"<!doctype html" in head or b"<html" in head


def _digest(url: str) -> str:
    """Identify a URL whose redacted display may match another's."""
    return hashlib.sha256(url.encode()).hexdigest()


def _add_alias(document: dict[str, object], url: str, discovery_source: str) -> None:
    """Record another route to a document already read."""
    aliases = document.setdefault("aliases", [])
    digest = _digest(url)
    alias = {"url": _safe_url(url), "url_digest_sha256": digest, "discovery_source": discovery_source}
    if isinstance(aliases, list) and digest != document.get("url_digest_sha256") and alias not in aliases:
        aliases.append(alias)
    # A document the site declares by any route is a declared one.
    if _SOURCE_PRIORITY[discovery_source] < _SOURCE_PRIORITY[str(document["discovery_source"])]:
        document["discovery_source"] = discovery_source


def _header(headers, name: str) -> str | None:
    return next((value for key, value in headers.items() if key.lower() == name), None)


def _canonical_state(url: str, value: object) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    if not isinstance(value, list):
        return "unknown"
    if not value:
        return "implicit_self"
    canonical = str(value[0])
    return "declared_self" if canonical == url else "noncanonical"


def _robots_controls(rules, origin: str, user_agent: str) -> list[dict[str, object]]:
    groups = getattr(rules, "_groups", {})
    keys = rules._matching_group_keys(user_agent)
    candidates = []
    for key in keys:
        for kind, rule in groups.get(key, []):
            if not rule:
                continue
            path = rule.replace("*", "").replace("$", "") or "/"
            decision = rules.check(path, user_agent)
            if (kind == "disallow" and not decision.allowed) or (kind == "allow" and decision.allowed):
                candidates.append((kind, path, decision))
    controls: list[dict[str, object]] = []
    for wanted in ("allow", "disallow"):
        picked = next((item for item in candidates if item[0] == wanted), None)
        if picked:
            _kind, path, decision = picked
            controls.append(
                {
                    "path": path,
                    "allowed": decision.allowed,
                    "matched_rule": decision.matched_rule,
                    "matched_user_agent": decision.matched_user_agent,
                }
            )
    if not any(item["allowed"] is True for item in controls):
        decision = rules.check("/", user_agent)
        if decision.allowed:
            controls.append(
                {
                    "path": "/",
                    "allowed": True,
                    "matched_rule": decision.matched_rule,
                    "matched_user_agent": decision.matched_user_agent,
                }
            )
    return controls


def _lastmod_state(value: str | None) -> str:
    if not value:
        return "credible_or_absent"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return "malformed"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return "future" if parsed > datetime.now(timezone.utc) + timedelta(days=1) else "credible_or_absent"


def _looks_like_bare_sitemap(line: str) -> bool:
    candidate = line.strip().split("#", 1)[0].strip()
    return candidate.lower().startswith(("http://", "https://")) and ".xml" in urlsplit(candidate).path.lower()


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], "", "", ""))


def _safe_url(url: str) -> str:
    parts = urlsplit(url)
    query_names = [key for key, _ in parse_qsl(parts.query, keep_blank_values=True)]
    stripped = parts._replace(query="&".join(query_names)).geturl()
    return redact_url_without_digest(stripped)


def _safe_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Retain response evidence while excluding credential/cookie material."""
    sensitive = {"set-cookie", "www-authenticate", "proxy-authenticate"}
    safe: dict[str, str] = {}
    for name, value in headers.items():
        lowered_name = str(name).lower()
        if lowered_name in sensitive:
            continue
        safe[lowered_name] = _safe_url(str(value)) if lowered_name == "location" else str(value)
    return safe
