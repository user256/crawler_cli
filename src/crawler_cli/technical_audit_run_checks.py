"""Run-level technical-audit controls: run integrity, current robots.txt and sitemaps.

Pure classification over ``technical_audit_context()`` and the rows of
``current_site_files.project_current_site_files``; nothing here touches the
network. The house rule for every control is that evidence which is missing,
failed or partial is never reported as a pass (ticket 430).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

CURRENT_SITE_FILES_COMMAND = "crawler-cli technical-audit --fetch-current-robots-sitemaps"
# What an end-of-crawl record must hold for a run to pass; an absent field is unknown, not clean.
_RECORD_COUNTS = (
    "max_urls",
    "blocked_count",
    "persist_error_count",
    "frontier_mark_done_error_count",
    "refresh_skipped_count",
    "speculative_capped_count",
    "enqueue_error_count",
    "truncated_body_count",
)
_RECORD_FLAGS = ("resume", "interrupted")
# Besides no status at all, below 200 and 500 up: responses that answer nothing.
_UNTESTED_CODES = (304, 408, 429)


@dataclass(slots=True)
class RunCheck:
    """Outcome of one run-level control, before it is shaped into a check row."""

    status: str
    interpretation: str
    evidence: list[dict[str, object]] = field(default_factory=list)
    verified_evidence: list[dict[str, object]] = field(default_factory=list)
    denominator: int | None = None
    # How much of the denominator was actually tested; None means all of it.
    tested: int | None = None
    qualification: str | None = None
    coverage_state: str = "unavailable"


def run_integrity(crawl_run_id: str, context: Mapping[str, object]) -> RunCheck:
    """Whether the selected run is identifiable, finished, whole and uncapped."""

    if not context or "run_status" not in context:
        return RunCheck(
            status="unavailable",
            interpretation=(
                "No crawl/job metadata was supplied. Run `crawler-cli technical-audit --crawl-run-id ...` "
                "against the stored run."
            ),
            qualification="missing_required_evidence: crawl/job metadata",
        )

    problems: list[dict[str, object]] = []

    def problem(condition: str, observed: object, expected: object) -> None:
        problems.append({"condition": condition, "observed": observed, "expected": expected})

    def count(key: str, label: str) -> int | None:
        value = _int(context.get(key))
        if value is None:
            problem(f"{label} not recorded", "unknown", "recorded")
        return value

    if context.get("run_id") != crawl_run_id:
        problem("run ID does not match the audited run", context.get("run_id") or "unknown", crawl_run_id)
    run_status = str(context.get("run_status") or "unknown")
    if run_status != "complete":
        problem("run status", run_status, "complete")
    completion_state = str(context.get("completion_state") or "unavailable")
    if completion_state != "complete" and completion_state != run_status:
        problem("run completion state", completion_state, "complete")
    consistency = context.get("snapshot_consistency")
    if consistency != "stable":
        problem("run state stable while the audit read it", consistency or "unknown", "stable")
    for key, label in (("created_at", "start timestamp"), ("updated_at", "end timestamp")):
        if context.get(key) in (None, ""):
            problem(f"{label} not recorded", "unknown", "recorded")

    mode = str(context.get("mode") or "unknown")
    if mode not in {"open", "list"}:
        problem("crawl mode", mode, "open or list")
    seeds = count("seed_count", "seed count")
    if seeds == 0:
        problem("no seed URLs recorded", 0, ">= 1")
    snapshots = count("snapshot_count", "stored response count")
    if snapshots == 0:
        problem("no responses stored", 0, ">= 1")
    queued = count("frontier_queued", "queued frontier count")
    pending = count("frontier_pending", "pending frontier count")
    done = count("frontier_done", "finished frontier count")
    if queued:
        problem("frontier URLs still queued", queued, 0)
    if pending:
        problem("frontier URLs still pending", pending, 0)
    if mode == "open" and done == 0:
        problem("no frontier URLs finished", 0, ">= 1")

    record = context.get("crawl_record")
    record = record if isinstance(record, Mapping) else None
    blocked = _int(record.get("blocked_count")) if record else None
    if mode in {"open", "list"}:
        if record is None:
            problem("end-of-crawl record (page limit, resume, errors) not found", "unknown", "recorded")
        else:
            _check_crawl_record(record, mode, run_status, queued, pending, done, problem)
    if mode == "open":
        unfetched = count("unfetched_url_count", "unexplained unfetched URL count")
        if unfetched:
            problem("finished URLs with no stored response and no recorded reason in this run", unfetched, 0)
    if mode == "list":
        # Matched by URL: a redirect stores two responses, so totals prove nothing.
        missing = count("missing_seed_url_count", "listed URLs without a stored response")
        if missing:
            problem("listed URLs without a stored response", missing, 0)
    if context.get("collected_features_mixed"):
        problem("run resumed with different collector settings", context.get("collected_features_mixed"), "none")

    for key, label in (("challenged_count", "bot-challenge responses"), ("rate_limited_count", "429/503 responses")):
        value = count(key, f"{label} count")
        if value:
            problem(label, value, 0)
    count("parsed_html_count", "parsed HTML count")
    count("html_count", "HTML response count")
    failed = count("error_response_count", "untested response count")
    if failed:
        problem("304, 408, 429, 5xx or status-less responses, so untested", failed, 0)
        problems[-1]["examples"] = context.get("error_responses") or []
    # One private URL is a valid answer; nothing but refusals means the site was never read.
    refused = count("refused_count", "401/403 response count")
    if refused and refused == snapshots:
        problem("every stored response was refused (401/403)", refused, "at least one answered URL")
    unknown_state = count("extraction_state_unknown_html_count", "HTML parse state")
    if unknown_state:
        problem("HTML responses with unknown parse state", unknown_state, 0)
    unparsed = count("unparsed_html_count", "unparsed HTML count")
    if unparsed:
        problem("HTML responses not parsed", unparsed, 0)

    summary = {
        key: context.get(key)
        for key in (
            "run_id",
            "run_status",
            "mode",
            "created_at",
            "updated_at",
            "seed_hosts",
            "declared_allowed_hosts",
            "seed_count",
            "snapshot_count",
            "frontier_queued",
            "frontier_pending",
            "frontier_done",
            "unfetched_url_count",
        )
    }
    summary["max_urls"] = record.get("max_urls") if record else None
    summary["robots_blocked_count"] = blocked
    disclosure = (
        " The number of URLs blocked by robots.txt is not recorded."
        if blocked is None
        else f" URLs blocked by robots.txt and not fetched: {blocked:,}."
    )
    if problems:
        return RunCheck(
            status="partial",
            interpretation=(
                "The run is partial, resumed, capped, errored or not fully recorded; treat every count from it "
                "as a lower bound and do not report the crawl as complete."
            )
            + disclosure,
            evidence=problems,
            verified_evidence=[summary],
            denominator=snapshots,
            coverage_state=completion_state if completion_state != "complete" else "partial",
        )
    return RunCheck(
        status="pass",
        interpretation=(
            "The run finished in one segment with an empty frontier, below its page limit, with no recorded "
            "fetch, persistence, challenge or rate-limit errors. Sitemap discovery completeness is assessed "
            "separately by sitemap-integrity."
        )
        + disclosure,
        verified_evidence=[summary],
        denominator=snapshots,
        coverage_state="complete",
    )


def _check_crawl_record(
    record: Mapping[str, object],
    mode: str,
    run_status: str,
    queued: int | None,
    pending: int | None,
    done: int | None,
    problem: Callable[[str, object, object], None],
) -> None:
    counts = (*_RECORD_COUNTS, "unexplained_skip_count") if mode == "list" else _RECORD_COUNTS
    absent = [key for key in counts if _int(record.get(key)) is None]
    absent += [key for key in _RECORD_FLAGS if not isinstance(record.get(key), bool)]
    # A null budget stop reason means none; only an absent key is unknown.
    if "budget_stop_reason" not in record:
        absent.append("budget_stop_reason")
    if not record.get("crawl_run_status"):
        absent.append("crawl_run_status")
    if absent:
        problem("end-of-crawl record is missing fields", ", ".join(sorted(absent)), "recorded")
    if record.get("crawl_run_status") and record.get("crawl_run_status") != run_status:
        problem("end-of-crawl record disagrees with the run status", record.get("crawl_run_status"), run_status)
    if record.get("resume") is True:
        problem("run was resumed", "resumed", "a single uninterrupted crawl")
    limit = _int(record.get("max_urls"))
    if limit and queued is not None and pending is not None and done is not None and queued + pending + done >= limit:
        # Links past the limit are never enqueued, so an empty queue proves nothing.
        problem("page limit reached (further URLs may have been dropped)", queued + pending + done, f"< {limit}")
    if record.get("interrupted") is True:
        problem("crawl was interrupted", True, False)
    if record.get("budget_stop_reason"):
        problem("request/byte budget exhausted", record.get("budget_stop_reason"), "none")
    labels = [
        ("persist_error_count", "persistence failures"),
        ("frontier_mark_done_error_count", "frontier bookkeeping failures"),
        ("refresh_skipped_count", "URLs skipped as recently fetched (--refresh-days)"),
        ("speculative_capped_count", "speculative URL candidates dropped by the per-host cap"),
        ("enqueue_error_count", "batches of discovered URLs that could not be queued"),
        ("truncated_body_count", "responses cut off by the size limit"),
    ]
    if mode == "list":
        # URLs a readable robots.txt blocked are disclosed, not failed, as in open crawls.
        labels += [("unexplained_skip_count", "listed URLs skipped for a reason other than robots.txt")]
    for key, label in labels:
        value = _int(record.get(key))
        if value:
            problem(label, value, 0)


def _untested_status(status: int | None) -> bool:
    """A response that says nothing about the page: none, 304, 408, 429 or 5xx.

    The one definition: current site-file checks use it here, and stored-run
    queries use :func:`untested_status_sql`.
    """
    return status is None or status < 200 or status in _UNTESTED_CODES or status >= 500


def untested_status_sql(column: str) -> str:
    """:func:`_untested_status` as a SQL condition on *column*; never NULL."""
    codes = ", ".join(str(code) for code in _UNTESTED_CODES)
    return f"(COALESCE({column}, 0) < 200 OR {column} IN ({codes}) OR {column} >= 500)"


def current_site_checks(rows: Sequence[Mapping[str, object]] | None) -> dict[str, RunCheck]:
    """``robots-controls`` and ``sitemap-integrity`` from one current site-file collection."""

    coverage = next((row for row in rows or () if row.get("record_type") == "coverage"), None)
    inventory = next((row for row in rows or () if row.get("record_type") == "inventory"), None)
    if coverage is None or inventory is None:
        return {
            identifier: RunCheck(
                status="unavailable",
                interpretation=(
                    f"Not collected: current {subject} is only fetched on request. Run `{CURRENT_SITE_FILES_COMMAND}`."
                ),
                qualification=f"requires_explicit_current_fetch: {CURRENT_SITE_FILES_COMMAND}",
            )
            for identifier, subject in (("robots-controls", "robots.txt"), ("sitemap-integrity", "sitemap evidence"))
        }
    return {
        "robots-controls": _robots_controls(inventory),
        "sitemap-integrity": _sitemap_integrity(coverage, inventory),
    }


def _robots_controls(inventory: Mapping[str, object]) -> RunCheck:
    documents = _mappings(inventory.get("robots_documents"))
    rows: list[dict[str, object]] = []
    definite = False
    unknown = False
    evaluated = 0
    readable = 0

    def add(url: object, problem: str, *, certain: bool = True) -> None:
        nonlocal definite, unknown
        rows.append({"url": url, "problem": problem})
        definite = definite or certain
        unknown = unknown or not certain

    for document in documents:
        url = document.get("source_url")
        status = _int(document.get("http_status"))
        if document.get("state") != "fetched" or status is None:
            add(url, "could not be fetched (server error, timeout, block or truncated response)", certain=False)
            continue
        if status != 200:
            refused = status in {401, 403}
            add(
                url,
                f"returns HTTP {status}",
                certain=400 <= status < 500 and not refused and not _untested_status(status),
            )
            continue
        readable += 1
        if document.get("looks_like_html"):
            add(url, "serves HTML instead of a robots.txt file")
        # A fact the collector did not record is untested, not clean.
        unknown = unknown or not (
            isinstance(document.get("looks_like_html"), bool)
            and isinstance(document.get("root_allowed"), bool)
            and isinstance(document.get("malformed_bare_sitemap_lines"), list)
            and isinstance(document.get("blocked_indexable_urls"), list)
        )
        for line in _items(document.get("malformed_bare_sitemap_lines")):
            add(url, f"sitemap URL without the Sitemap: prefix: {line}")
        if document.get("root_allowed") is False:
            add(url, "disallows the site root for Googlebot")
        for blocked in _items(document.get("blocked_indexable_urls")):
            add(blocked, "indexable in the crawl but now disallowed for Googlebot")
        evaluated += _int(document.get("evaluated_indexable_url_count")) or 0
    unevaluated = _int(inventory.get("robots_unevaluated_indexable_url_count"))
    if unevaluated is None or unevaluated or not evaluated:
        unknown = True

    if not documents:
        outcome = "unavailable"
    elif definite:
        outcome = "finding"
    elif unknown:
        outcome = "partial"
    else:
        outcome = "pass"
    interpretation = (
        "Current robots.txt fetch: status, HTML soft responses, unprefixed sitemap lines, a blocked site root "
        "and indexable crawled URLs now disallowed for Googlebot. Blocked CSS/JavaScript resources are not tested."
    )
    if unknown:
        interpretation += (
            f" Not fully tested: {evaluated:,} indexable crawled URLs evaluated, "
            f"{'an unknown number' if unevaluated is None else f'{unevaluated:,}'} not evaluated."
        )
    return RunCheck(
        status=outcome,
        interpretation=interpretation,
        evidence=rows,
        verified_evidence=documents,
        denominator=len(documents) or None,
        tested=readable,
        qualification="recheck_required" if unknown else None,
        coverage_state="partial" if unknown else "complete",
    )


def _sitemap_integrity(coverage: Mapping[str, object], inventory: Mapping[str, object]) -> RunCheck:
    documents = _mappings(inventory.get("documents"))
    entries = _mappings(inventory.get("entries"))
    rejected = _mappings(inventory.get("rejected_sitemaps"))
    # Keyed by the full URL's digest: redacted displays of different URLs can match.
    issues: dict[str, tuple[str, list[str]]] = {}
    untested: dict[str, int] = {}

    def add(url: object, issue: str, digest: object = None) -> None:
        _, found = issues.setdefault(str(digest or url), (str(url), []))
        if issue not in found:
            found.append(issue)

    def unknown(reason: str) -> None:
        untested[reason] = untested.get(reason, 0) + 1

    robots = _mappings(inventory.get("robots_documents"))
    if not robots or any(
        row.get("state") != "fetched" or _int(row.get("http_status")) not in {200, 404, 410} for row in robots
    ):
        unknown("robots.txt unavailable, so declared sitemaps may be missing")
    parsed = [row for row in documents if row.get("state") == "parsed"]
    for document in documents:
        state = document.get("state")
        url = document.get("url")
        identity = document.get("url_digest_sha256")
        declared = document.get("discovery_source") != "well_known_path"
        if state == "parsed":
            if declared and not document.get("url_count") and not document.get("child_count"):
                add(url, "sitemap file lists no URLs", identity)
        elif state == "not_found":
            continue
        elif state == "html_page":
            # At a guessed path this means there is no sitemap there.
            if declared:
                add(url, "sitemap URL serves an HTML page, not a sitemap", identity)
        elif state == "parse_error":
            # A guessed well-known path often answers with a soft 200 page.
            if declared:
                add(url, "sitemap file does not parse", identity)
        elif state == "http_error":
            status = _int(document.get("http_status"))
            if status is not None and 400 <= status < 500 and status not in {401, 403} and not _untested_status(status):
                # A guessed path answering 4xx is not a sitemap the site claims.
                if declared:
                    add(url, f"sitemap file returns HTTP {status}", identity)
            else:
                unknown(f"sitemap file answered HTTP {status}")
        elif state == "robots_disallowed_not_fetched":
            if declared:
                add(url, "declared sitemap is disallowed by robots.txt", identity)
        else:
            unknown(f"sitemap file not fetched ({state})")
    for row in rejected:
        what = "sitemap references omitted" if row.get("omitted_count") else "sitemap not fetched"
        reason = f"{what} ({row.get('reason')})"
        untested[reason] = untested.get(reason, 0) + (_int(row.get("omitted_count")) or 1)

    # Where each URL is listed, and how often in each file.
    listed: dict[str, Counter[str]] = defaultdict(Counter)
    for entry in entries:
        listed[str(entry.get("url_digest_sha256") or entry.get("url"))][
            str(entry.get("source_sitemap_digest_sha256") or entry.get("source_sitemap"))
        ] += 1
    seen: set[str] = set()
    uncompared = 0
    for entry in entries:
        url = entry.get("url")
        digest = str(entry.get("url_digest_sha256") or url)
        # Per-entry metadata belongs to the occurrence, so check it before counting the URL once.
        if entry.get("lastmod_state") != "credible_or_absent":
            add(url, f"lastmod is {entry.get('lastmod_state') or 'unknown'}", digest)
        if digest in seen:
            continue
        seen.add(digest)
        files = listed[digest]
        if len(files) > 1:
            count = "two" if len(files) == 2 else str(len(files))
            add(url, f"listed in {count} different sitemap files", digest)
        if max(files.values()) > 1:
            add(url, "listed more than once in the same sitemap file", digest)
        if entry.get("admission_state") != "in_scope":
            add(url, "outside the crawl scope", digest)
            continue
        if entry.get("robots_allowed") is False:
            add(url, "disallowed by robots.txt", digest)
        elif entry.get("robots_allowed") is None:
            unknown("sitemap URL not evaluated against robots.txt")
        if entry.get("historical_crawl") != "crawled":
            uncompared += 1
            unknown("sitemap URL not crawled in this run")
            continue
        initial = _int(entry.get("historical_initial_status"))
        final = _int(entry.get("historical_status"))
        if initial is None:
            unknown("sitemap URL first response status unknown")
        elif _untested_status(initial):
            unknown("sitemap URL first response was not tested")
            continue
        if initial is not None and 300 <= initial < 400:
            add(url, f"redirects (HTTP {initial})", digest)
        elif _untested_status(final):
            unknown("sitemap URL has no saved response")
        elif final != 200:
            add(url, f"returned HTTP {final} in the crawl", digest)
        else:
            if entry.get("historical_indexable") is False:
                add(url, "not indexable in the crawl", digest)
            elif entry.get("historical_indexable") is not True:
                unknown("sitemap URL indexability unknown")
            if entry.get("historical_canonical_state") == "noncanonical":
                add(url, "canonicalises to another URL", digest)
            elif entry.get("historical_canonical_state") not in {"declared_self", "implicit_self"}:
                unknown("sitemap URL canonical unknown")
    samples = _mappings(inventory.get("live_samples"))
    if not samples and entries:
        unknown("no live sample taken, so current responses are untested")
    for sample in samples:
        status = _int(sample.get("http_status"))
        if sample.get("state") != "fetched" or status in {401, 403} or _untested_status(status):
            unknown("live sample could not be checked")
        elif status != 200:
            add(sample.get("url"), f"returns HTTP {status} live", sample.get("url_digest_sha256"))
        elif sample.get("redirect_chain"):
            add(sample.get("url"), "redirects live", sample.get("url_digest_sha256"))
        elif sample.get("indexable_by_saved_directives") is False:
            add(sample.get("url"), "noindex live", sample.get("url_digest_sha256"))
        elif sample.get("body_truncated"):
            unknown("live sample cut off by the size limit")
        elif sample.get("indexable_by_saved_directives") is not True:
            content_type = str(sample.get("content_type") or "").lower()
            if not content_type or "html" in content_type:
                unknown("live sample indexability unknown")

    complete = coverage.get("complete") is True
    if complete and not parsed and not issues and not rejected and not untested:
        add(next(iter(_items(coverage.get("seed_origins"))), ""), "no XML sitemap found")
    # Recorded alongside any findings: a truncated collection is partial whatever it found.
    if not complete:
        unknown("bounded or incomplete sitemap collection")

    copies = [str(copy.get("url")) for document in documents for copy in _mappings(document.get("identical_copies"))]
    shown = Counter(url for url, _found in issues.values())
    rows: list[dict[str, object]] = [
        {"url": url, "problem": "; ".join(found), **({"url_digest_sha256": digest} if shown[url] > 1 else {})}
        for digest, (url, found) in issues.items()
    ]
    gaps: list[dict[str, object]] = [
        {"not_tested": reason, "count": count} for reason, count in sorted(untested.items())
    ]
    interpretation = (
        "Current sitemap files and entries, compared with statuses, indexability and canonicals saved by the "
        f"selected run and a bounded live sample of {len(samples):,} URLs."
    )
    copy_rows: list[dict[str, object]] = []
    if copies:
        copy_rows.append({"identical_copies_at_undeclared_paths": len(copies), "urls": copies[:20]})
        interpretation += (
            f" Identical copies at undeclared paths, counted once ({len(copies):,}): {', '.join(copies[:20])}."
        )
    if gaps:
        interpretation += " Not fully tested: " + "; ".join(
            f"{reason} ({number:,})" for reason, number in sorted(untested.items())
        )
    return RunCheck(
        status="finding" if rows else "partial" if gaps else "pass",
        interpretation=interpretation,
        evidence=rows,
        verified_evidence=[*gaps, *copy_rows, *documents],
        denominator=_int(coverage.get("unique_sitemap_url_count")),
        tested=max(0, (_int(coverage.get("unique_sitemap_url_count")) or 0) - uncompared),
        coverage_state="partial" if gaps else "complete",
    )


def _items(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _mappings(value: object) -> list[dict[str, object]]:
    return [dict(row) for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if isinstance(value, (int, float, str)) else None
    except ValueError:
        return None
