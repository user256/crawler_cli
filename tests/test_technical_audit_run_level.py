"""Ticket 430: run integrity and current site files, offline.

Every case that lacks, fails or only partly holds its evidence must stay below
``pass``.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path

import pytest

from test_current_site_files import BASE, _Engine, _response

from crawler_cli.__main__ import _build_parser, _dispatch
from crawler_cli.config import CrawlConfig
from crawler_cli.current_site_files import collect_current_site_files, project_current_site_files
from crawler_cli.engine import CrawlEngine
from crawler_cli.persistence import MemoryStore
from crawler_cli.reports import EXTRACTION_ELIGIBILITY_SQL, _CRAWL_END_FIELDS, CrawlReports
from crawler_cli.robots import _RobotsRules
from crawler_cli.sitemap import discover_sitemap_paths
from crawler_cli.technical_audit import audit_sheet_tables, build_technical_audit
from crawler_cli.technical_audit_run_checks import _untested_status, untested_status_sql

RUN = "run-1"
_RECORD = {
    "max_urls": 500,
    "resume": False,
    "crawl_run_status": "complete",
    "interrupted": False,
    "budget_stop_reason": None,
    "blocked_count": 0,
    "persist_error_count": 0,
    "frontier_mark_done_error_count": 0,
    "refresh_skipped_count": 0,
    "speculative_capped_count": 0,
    "enqueue_error_count": 0,
    "truncated_body_count": 0,
}
_LIST_RECORD = {**_RECORD, "max_urls": 0, "unexplained_skip_count": 0}


def _context(**changes: object) -> dict[str, object]:
    return {
        "run_id": RUN,
        "run_status": "complete",
        "completion_state": "complete",
        "snapshot_consistency": "stable",
        "mode": "open",
        "created_at": 1,
        "updated_at": 2,
        "seed_count": 1,
        "seed_hosts": ["example.com"],
        "snapshot_count": 10,
        "html_count": 10,
        "parsed_html_count": 10,
        "unparsed_html_count": 0,
        "extraction_state_unknown_html_count": 0,
        "challenged_count": 0,
        "rate_limited_count": 0,
        "error_response_count": 0,
        "refused_count": 0,
        "frontier_queued": 0,
        "frontier_pending": 0,
        "frontier_done": 10,
        "unfetched_url_count": 0,
        "crawl_record": dict(_RECORD),
        **changes,
    }


def _check(audit: dict[str, object], identifier: str) -> dict[str, object]:
    checks = audit["checks"]
    assert isinstance(checks, list)
    return next(check for check in checks if check["id"] == identifier)


def _integrity(context: dict[str, object] | None) -> dict[str, object]:
    return _check(build_technical_audit(crawl_run_id=RUN, reports={}, run_context=context), "audit-run-integrity")


def test_a_whole_uncapped_run_passes_without_any_report_or_network() -> None:
    check = _integrity(_context())
    assert check["status"] == "pass" and check["coverage_state"] == "complete"
    assert check["denominator"] == 10 and check["evidence"] == []
    assert check["input_provenance"] == [{"kind": "run_context"}]


def _list_context(**changes: object) -> dict[str, object]:
    base = {"mode": "list", "frontier_done": 0, "missing_seed_url_count": 0, "crawl_record": dict(_LIST_RECORD)}
    return _context(**{**base, **changes})


def test_list_run_passes_only_with_positive_evidence() -> None:
    assert _integrity(_list_context())["status"] == "pass"


@pytest.mark.parametrize(
    "changes",
    [
        # Enough responses for the seed count, but nothing says how the run went.
        {"crawl_record": None},
        # Two rows from one redirect cover the total while a listed URL is absent.
        {"missing_seed_url_count": 1},
        {"missing_seed_url_count": None},
        {"crawl_record": {**_LIST_RECORD, "resume": True}},
        {"crawl_record": {**_LIST_RECORD, "unexplained_skip_count": 1}},
        {"crawl_record": {key: value for key, value in _LIST_RECORD.items() if key != "unexplained_skip_count"}},
    ],
)
def test_list_run_without_that_evidence_is_partial(changes) -> None:
    assert _integrity(_list_context(**changes))["status"] == "partial"


def test_listed_urls_blocked_by_robots_txt_do_not_stop_a_list_run_passing() -> None:
    record = {**_LIST_RECORD, "blocked_count": 2}
    check = _integrity(_list_context(crawl_record=record))
    assert check["status"] == "pass", check["evidence"]
    assert "blocked by robots.txt and not fetched: 2" in str(check["interpretation"])


def test_exhausted_server_errors_are_partial_and_named() -> None:
    failed = [{"url": f"{BASE}/down", "status": 502}]
    check = _integrity(_context(error_response_count=30, error_responses=failed))
    assert check["status"] == "partial"
    assert check["evidence"] == [
        {
            "condition": "304, 408, 429, 5xx or status-less responses, so untested",
            "observed": 30,
            "expected": 0,
            "examples": failed,
        }
    ]
    assert _integrity(_context(error_response_count=None))["status"] == "partial"


def test_a_run_that_was_only_refused_is_not_a_pass() -> None:
    assert _integrity(_context(snapshot_count=2, refused_count=2))["status"] == "partial"
    # One private URL among answered ones is a valid answer.
    assert _integrity(_context(refused_count=1))["status"] == "pass"


def test_robots_blocked_listed_urls_are_not_missing_responses() -> None:
    asked: list[object] = []

    class Reports(CrawlReports):
        async def _fetch(self, query: str, *args: object) -> list[dict[str, object]]:
            asked.append(args[1])
            return [{"stored_seed_url_count": 1}]

    reports = Reports(_ContextStore())  # type: ignore[arg-type]
    seeds = [f"{BASE}/ok", f"{BASE}/private", f"{BASE}/gone"]
    missing = asyncio.run(reports._missing_seed_url_count(RUN, seeds, [f"{BASE}/private"]))
    # /private is explained; /gone has neither a response nor a reason.
    assert missing == 1 and asked == [[f"{BASE}/gone", f"{BASE}/ok"]]


def test_a_truncated_live_sample_is_untested() -> None:
    cut = _response(_PAGE, b"<html><head><title>A</title>", "text/html")
    cut.body_truncated = True
    audit = _site_audit(responses={_PAGE: cut})
    check = _check(audit, "sitemap-integrity")
    assert check["status"] == "partial" and check["coverage_state"] == "partial"
    assert "cut off" in str(check["interpretation"])


@pytest.mark.parametrize("header", ["content-type", "Content-Type"])
def test_live_sample_content_type_is_read_whatever_its_case(header) -> None:
    response = _response(_PAGE, b"<html><head><title>A</title></head></html>", "text/html")
    response.headers = {header: "text/html"}
    check = _check(_site_audit(responses={_PAGE: response}), "sitemap-integrity")
    assert check["status"] == "pass", check["interpretation"]


def test_noindex_header_on_a_non_html_sitemap_url_is_a_finding() -> None:
    response = _response(_PAGE, b"%PDF-1.4", "application/pdf")
    response.headers = {"Content-Type": "application/pdf", "X-Robots-Tag": "noindex"}
    check = _check(_site_audit(responses={_PAGE: response}), "sitemap-integrity")
    assert check["status"] == "finding"


def test_robots_blocked_urls_are_disclosed_and_do_not_stop_a_pass() -> None:
    record = {**_RECORD, "blocked_count": 3}
    check = _integrity(_context(crawl_record=record))
    assert check["status"] == "pass"
    assert "blocked by robots.txt and not fetched: 3" in str(check["interpretation"])
    assert check["verified_evidence"][0]["robots_blocked_count"] == 3
    # The blocked total never explains away a URL that was not matched by identity.
    assert _integrity(_context(unfetched_url_count=3, crawl_record=record))["status"] == "partial"


@pytest.mark.parametrize("missing", sorted(_RECORD))
def test_every_missing_end_record_field_is_unknown_and_named(missing) -> None:
    record = {key: value for key, value in _RECORD.items() if key != missing}
    check = _integrity(_context(crawl_record=record))
    assert check["status"] == "partial"
    assert any(missing in str(row["observed"]) for row in check["evidence"])


@pytest.mark.parametrize("unparsed", [1, 2])
def test_any_unparsed_html_is_partial_with_the_count(unparsed) -> None:
    check = _integrity(_context(html_count=1000, unparsed_html_count=unparsed))
    assert check["status"] == "partial"
    assert check["evidence"] == [{"condition": "HTML responses not parsed", "observed": unparsed, "expected": 0}]


@pytest.mark.parametrize(
    "changes",
    [
        {"run_status": "interrupted", "completion_state": "interrupted"},
        {"run_status": "failed", "completion_state": "failed"},
        {"run_status": "running", "completion_state": "running"},
        {"run_status": "complete_with_errors", "completion_state": "complete_with_errors"},
        {"run_status": "partial_budget_exhausted", "completion_state": "partial_budget_exhausted"},
        {"snapshot_consistency": "changed_during_collection"},
        {"frontier_queued": 1},
        {"frontier_pending": 1},
        {"unfetched_url_count": 1},
        {"challenged_count": 1},
        {"rate_limited_count": 1},
        {"unparsed_html_count": 1},
        {"unparsed_html_count": None},
        {"html_count": None},
        {"extraction_state_unknown_html_count": None},
        {"crawl_record": {**_RECORD, "enqueue_error_count": 1}},
        {"crawl_record": {**_RECORD, "truncated_body_count": 1}},
        {"extraction_state_unknown_html_count": 1},
        {"collected_features_mixed": ["content_hashing"]},
        {"crawl_record": {**_RECORD, "resume": True}},
        {"crawl_record": {**_RECORD, "max_urls": 10}},
        {"crawl_record": {**_RECORD, "persist_error_count": 1}},
        {"crawl_record": {**_RECORD, "refresh_skipped_count": 1}},
        {"crawl_record": {**_RECORD, "speculative_capped_count": 1}},
        # Unknown evidence is not healthy either.
        {"crawl_record": None},
        {"crawl_record": {"max_urls": 500}},
        {"crawl_record": {"resume": False}},
        {"unfetched_url_count": None},
        {"frontier_done": None},
        {"snapshot_count": None},
        {"snapshot_count": 0},
        {"parsed_html_count": None},
        {"snapshot_consistency": None},
        {"created_at": None},
        {"mode": "unknown"},
        {"run_id": "another-run"},
    ],
)
def test_partial_resumed_capped_errored_or_unrecorded_runs_never_pass(changes) -> None:
    check = _integrity(_context(**changes))
    assert check["status"] == "partial", changes
    assert check["coverage_state"] != "complete"
    assert check["affected_count"] >= 1


def test_missing_run_context_is_unavailable_and_integrity_rows_reach_the_workbook() -> None:
    assert _integrity(None)["status"] == "unavailable"
    audit = build_technical_audit(crawl_run_id=RUN, reports={}, run_context=_context(frontier_queued=5))
    assert "Run integrity" in audit_sheet_tables(audit)


def test_without_the_flag_the_reason_names_the_command() -> None:
    audit = build_technical_audit(crawl_run_id=RUN, reports={}, run_context=_context())
    for identifier in ("robots-controls", "sitemap-integrity"):
        check = _check(audit, identifier)
        assert check["status"] == "unavailable"
        assert "--fetch-current-robots-sitemaps" in str(check["interpretation"])
        assert str(check["qualification"]).startswith("requires_explicit_current_fetch")
    variants = _check(audit, "url-host-and-variants")
    assert variants["status"] == "unavailable"
    assert "technical-audit-observations" in str(variants["interpretation"])
    assert "technical-audit-questions" in str(variants["interpretation"])


_SITEMAP = f"{BASE}/sitemap.xml"
_PAGE = f"{BASE}/a"
_GOOD_PAGE = {"initial_status_code": 200, "final_status_code": 200, "overall_indexable": True}


def _urlset(*locs: str) -> bytes:
    body = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'.encode()


def _site_audit_records(
    *,
    robots: str = f"User-agent: *\nSitemap: {_SITEMAP}\n",
    robots_status: int = 200,
    sitemap_status: int = 200,
    locs: tuple[str, ...] = (_PAGE,),
    pages: dict[str, dict[str, object]] | None = None,
    responses: dict[str, object] | None = None,
    **bounds: int,
) -> list[dict[str, object]]:
    defaults = {_SITEMAP: _response(_SITEMAP, _urlset(*locs), "application/xml", status=sitemap_status)}
    for url in discover_sitemap_paths(BASE)[1:]:
        defaults[url] = _response(url, b"", "text/plain", status=404)
    for url in (_PAGE,):
        defaults[url] = _response(url, b"<title>A</title>", "text/html")
    rules = _RobotsRules("example.com", robots, status=robots_status)
    engine = _Engine({**defaults, **(responses or {})}, rules)
    historical = {_PAGE: _GOOD_PAGE} if pages is None else pages
    for url, page in historical.items():
        page.setdefault("canonical_urls_json", json.dumps([url]))
    collected = asyncio.run(
        collect_current_site_files(
            engine,  # type: ignore[arg-type]
            seed_origins=[BASE],
            allowed_hosts=set(),
            historical_pages=historical,
            **bounds,
        )
    )
    records, _ = project_current_site_files(collected)
    return records


def _site_audit(*, context: dict[str, object] | None = None, **arguments) -> dict[str, object]:
    records = _site_audit_records(**arguments)
    return build_technical_audit(
        crawl_run_id=RUN, reports={"current-site-files": records}, run_context=context or _context()
    )


def _statuses(audit: dict[str, object]) -> tuple[object, object]:
    return _check(audit, "robots-controls")["status"], _check(audit, "sitemap-integrity")["status"]


def test_clean_current_site_files_pass_on_a_complete_run() -> None:
    audit = _site_audit()
    assert _statuses(audit) == ("pass", "pass")
    sitemap = _check(audit, "sitemap-integrity")
    assert sitemap["denominator"] == 1 and sitemap["coverage_state"] == "complete"
    assert sitemap["input_provenance"][0]["kind"] == "current_site_fetch"


def test_an_unfinished_run_cannot_pass_current_site_checks() -> None:
    context = _context(run_status="interrupted", completion_state="interrupted")
    assert _statuses(_site_audit(context=context)) == ("partial", "partial")


@pytest.mark.parametrize("status", [403, 429, 500, 503, 0])
def test_unreadable_robots_is_not_healthy(status) -> None:
    audit = _site_audit(robots="", robots_status=status)
    robots, sitemap = _statuses(audit)
    assert robots == "partial"
    assert sitemap != "pass"


@pytest.mark.parametrize(
    "robots",
    [
        "<!doctype html><title>soft 404</title>",
        f"User-agent: *\nDisallow: /\nSitemap: {_SITEMAP}\n",
        f"User-agent: Googlebot\nDisallow: /a\nSitemap: {_SITEMAP}\n",
        f"User-agent: *\n{_SITEMAP}\n",
    ],
)
def test_robots_problems_are_findings(robots) -> None:
    check = _check(_site_audit(robots=robots), "robots-controls")
    assert check["status"] == "finding" and check["affected_count"] >= 1


def test_missing_robots_file_is_a_finding_and_no_indexable_pages_is_not_healthy() -> None:
    assert _check(_site_audit(robots="", robots_status=404), "robots-controls")["status"] == "finding"
    assert _check(_site_audit(pages={}), "robots-controls")["status"] == "partial"


@pytest.mark.parametrize(
    "page",
    [
        {**_GOOD_PAGE, "final_status_code": 404},
        {**_GOOD_PAGE, "initial_status_code": 301},
        {**_GOOD_PAGE, "overall_indexable": False},
        {**_GOOD_PAGE, "canonical_urls_json": json.dumps([f"{BASE}/other"])},
    ],
)
def test_bad_sitemap_entries_are_findings(page) -> None:
    check = _check(_site_audit(pages={_PAGE: dict(page)}), "sitemap-integrity")
    assert check["status"] == "finding" and check["evidence"][0]["url"] == _PAGE


@pytest.mark.parametrize(
    "page",
    [
        {**_GOOD_PAGE, "final_status_code": None},
        {**_GOOD_PAGE, "overall_indexable": None},
        {**_GOOD_PAGE, "canonical_urls_json": None},
    ],
)
def test_unknown_saved_facts_about_a_sitemap_url_are_not_healthy(page) -> None:
    assert _check(_site_audit(pages={_PAGE: dict(page)}), "sitemap-integrity")["status"] == "partial"


def test_uncrawled_sitemap_url_and_failed_fetches_are_not_healthy() -> None:
    uncrawled = _site_audit(locs=(_PAGE, f"{BASE}/new"), responses={f"{BASE}/new": None})
    assert _check(uncrawled, "sitemap-integrity")["status"] == "partial"
    assert _check(_site_audit(responses={_SITEMAP: None}), "sitemap-integrity")["status"] != "pass"
    assert _check(_site_audit(sitemap_status=503), "sitemap-integrity")["status"] != "pass"
    assert _check(_site_audit(sitemap_status=404), "sitemap-integrity")["status"] == "finding"


@pytest.mark.parametrize(
    "context",
    [
        _context(crawl_record={**_RECORD, "resume": True}),
        _context(unfetched_url_count=1),
        _context(crawl_record=None),
        None,
    ],
)
def test_current_site_checks_cannot_pass_when_run_integrity_did_not(context) -> None:
    records = _site_audit_records()
    audit = build_technical_audit(crawl_run_id=RUN, reports={"current-site-files": records}, run_context=context)
    for identifier in ("robots-controls", "sitemap-integrity"):
        check = _check(audit, identifier)
        assert check["status"] == "partial" and check["coverage_state"] != "complete", identifier


@pytest.mark.parametrize(
    "arguments",
    [
        {"max_live_samples": 0},
        # Robots-disallowed samples are never requested, so none is obtained.
        {"robots": f"User-agent: *\nDisallow: /a\nSitemap: {_SITEMAP}\n"},
    ],
)
def test_no_live_sample_is_never_a_pass(arguments) -> None:
    check = _check(_site_audit(**arguments), "sitemap-integrity")
    assert check["status"] != "pass" and check["coverage_state"] == "partial"


def test_truncated_sitemap_with_a_defect_reports_both() -> None:
    audit = _site_audit(
        locs=(_PAGE, f"{BASE}/b"),
        pages={_PAGE: {**_GOOD_PAGE, "final_status_code": 404}},
        max_urls=1,
    )
    check = _check(audit, "sitemap-integrity")
    assert check["status"] == "finding" and check["coverage_state"] == "partial"
    assert "bounded or incomplete" in str(check["interpretation"])


@pytest.mark.parametrize("status", [403, 429])
def test_refused_robots_leaves_sitemaps_partial(status) -> None:
    assert _check(_site_audit(robots="", robots_status=status), "sitemap-integrity")["status"] == "partial"


def test_empty_sitemap_population_is_not_a_pass() -> None:
    audit = _site_audit(robots="User-agent: *\n", locs=())
    assert _check(audit, "sitemap-integrity")["status"] == "unavailable"


def test_unrecorded_facts_are_not_clean() -> None:
    records = _site_audit_records()
    inventory = records[1]
    for key in ("looks_like_html", "root_allowed"):
        inventory["robots_documents"][0].pop(key)
    inventory["entries"][0]["historical_initial_status"] = None
    audit = build_technical_audit(crawl_run_id=RUN, reports={"current-site-files": records}, run_context=_context())
    assert _statuses(audit) == ("partial", "partial")


def test_page_with_unknown_indexability_is_counted_as_not_evaluated() -> None:
    pages = {_PAGE: dict(_GOOD_PAGE), f"{BASE}/unknown": {**_GOOD_PAGE, "overall_indexable": None}}
    assert _check(_site_audit(pages=pages), "robots-controls")["status"] == "partial"


class _Reports(CrawlReports):
    context: dict[str, object] = {}

    async def _run_id(self) -> str:
        return RUN

    async def technical_audit_context(self) -> dict[str, object]:
        return dict(self.context)


class _Store:
    async def get_crawl_run(self, run_id: str) -> dict[str, object]:
        return {"status": "complete", "updated_at": 2}

    async def close(self) -> None:
        return None


def _run_cli(monkeypatch, tmp_path: Path, extra: list[str], **context: object) -> tuple[int, list[str], dict]:
    collected: list[str] = []

    async def nothing(reports, name, args):
        return []

    async def heading(reports, has_links_json):
        return {}

    async def inventory(reports):
        return []

    async def collect(engine, **kwargs):
        collected.extend(kwargs["seed_origins"])
        return {"record_type": "coverage", "complete": False, "robots_documents": []}

    _Reports.context = _context(**context)
    monkeypatch.setattr("crawler_cli.__main__.CrawlReports", _Reports)
    monkeypatch.setattr(_Reports, "heading_link_population", heading)
    monkeypatch.setattr(_Reports, "current_site_join_inventory", inventory)
    monkeypatch.setattr("crawler_cli.__main__._store_from_args", lambda args: _Store())
    monkeypatch.setattr("crawler_cli.__main__._fetch_report", nothing)
    monkeypatch.setattr("crawler_cli.__main__.collect_current_site_files", collect)
    out = tmp_path / "audit.json"
    args = _build_parser().parse_args(["technical-audit", "--crawl-run-id", RUN, "--out", str(out), *extra])
    code = asyncio.run(_dispatch(args))
    return code, collected, json.loads(out.read_text()) if out.exists() else {}


def test_cli_makes_no_current_fetch_by_default(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("crawler_cli.__main__.CrawlEngine", lambda *a, **k: pytest.fail("no engine without the flag"))
    code, collected, audit = _run_cli(monkeypatch, tmp_path, [], seed_origins=[BASE])
    assert code == 0 and collected == []
    assert _check(audit, "audit-run-integrity")["status"] == "pass"


def test_cli_flag_collects_for_the_run_origins(monkeypatch, tmp_path) -> None:
    code, collected, audit = _run_cli(monkeypatch, tmp_path, ["--fetch-current-robots-sitemaps"], seed_origins=[BASE])
    assert code == 0 and collected == [BASE]
    assert audit["source_coverage"]["current-site-files"]["available"] is True


@pytest.mark.parametrize(
    ("extra", "context"),
    [
        (["--fetch-current-robots-sitemaps"], {"seed_origins": []}),
        (["--fetch-current-robots-sitemaps"], {"seed_origins": [BASE], "authorization_scope_active": True}),
        (["--fetch-current-robots-sitemaps"], {"seed_origins": [BASE], "portal_connection_policy_active": True}),
        (["--scope-manifest", "scope.json"], {"seed_origins": [BASE]}),
    ],
)
def test_cli_refuses_a_fetch_it_cannot_authorise(monkeypatch, tmp_path, extra, context) -> None:
    code, collected, _ = _run_cli(monkeypatch, tmp_path, extra, **context)
    assert code != 0 and collected == []


class _ContextStore:
    async def get_crawl_run(self, run_id: str) -> dict[str, object]:
        return {
            "status": "complete",
            "mode": "open",
            "seed_urls": ["https://user:secret@Example.com/private?token=1"],
            "config": {"authorization_scope": {"hosts": ["example.com"]}, "portal_connection_policy": False},
        }

    async def frontier_stats(self, *, run_id: str) -> tuple[int, int, int]:
        return (0, 0, 1)


def test_context_carries_origins_scope_guards_and_the_end_of_crawl_record() -> None:
    class Reports(CrawlReports):
        async def _run_id(self) -> str:
            return RUN

        async def _fetch(self, query: str, *args: object) -> list[dict[str, object]]:
            if "FROM crawl_metadata" in query:
                assert args == (f"{RUN}:crawl_open",)
                record = {**_RECORD, "run_id": RUN, "seed_urls": ["secret"], "resume": True}
                record["robots_blocked_urls"] = ["https://example.com/blocked?secret"]
                return [{"value_json": json.dumps(record)}]
            if "unfetched_url_count" in query:
                # Run-scoped exclusions only; blocked URLs are matched by identity.
                assert "run_url_sources" in query and "FROM url_sources" not in query
                assert args[2] == ["https://example.com/blocked?secret"]
                return [{"unfetched_url_count": 2}]
            return []

    context = asyncio.run(Reports(_ContextStore()).technical_audit_context())  # type: ignore[arg-type]
    assert context["seed_origins"] == ["https://Example.com"]
    assert "secret" not in json.dumps(context)
    assert context["authorization_scope_active"] is True and context["authorization_scope_digest"]
    assert context["crawl_record"] == {**_RECORD, "resume": True}
    assert context["unfetched_url_count"] == 2


def test_findings_alongside_untested_urls_are_marked_partial_coverage() -> None:
    audit = _site_audit(
        locs=(_PAGE, f"{BASE}/new"),
        pages={_PAGE: {**_GOOD_PAGE, "final_status_code": 404}},
        responses={f"{BASE}/new": None},
    )
    check = _check(audit, "sitemap-integrity")
    assert check["status"] == "finding" and check["coverage_state"] == "partial"
    assert check["tested_count"] == 1 and check["denominator"] == 2


def test_origins_outside_the_run_boundary_are_unknown_and_never_requested() -> None:
    other = "https://elsewhere.example/page"
    check = _check(_site_audit(pages={_PAGE: dict(_GOOD_PAGE), other: dict(_GOOD_PAGE)}), "robots-controls")
    assert check["status"] == "partial" and check["affected_count"] == 0
    assert [row["source_url"] for row in check["verified_evidence"]] == [f"{BASE}/robots.txt"]


class _Robots:
    class cache:
        @staticmethod
        def is_failed(origin: str) -> bool:
            return origin == "https://down.example"


@pytest.mark.parametrize("mode", ["list", "open"])
def test_the_engine_records_which_urls_robots_txt_blocked(monkeypatch, mode) -> None:
    allowed, blocked, down = f"{BASE}/ok", f"{BASE}/private", "https://down.example/"
    engine = CrawlEngine(CrawlConfig(skip_sitemaps=True, discover_sitemaps=False, allowed_hosts=["down.example"]))
    engine.store = MemoryStore()

    async def crawl(url, **kwargs):
        if url == allowed:
            return engine._skip_result(url, "fetch_error:Timeout")
        return engine._skip_result(url, "robots_txt_disallow", allowed_by_robots=False)

    monkeypatch.setattr(engine, "crawl", crawl)
    monkeypatch.setattr(engine, "_robots", _Robots())
    engine.config.frontier_max_retries = 0
    seeds = [allowed, blocked, down]
    if mode == "list":
        asyncio.run(engine.crawl_list(seeds, run_id=RUN))
        record = engine.store.run_metadata[(RUN, "crawl_list")]
        assert record["resume"] is False and record["skipped_count"] == 3
        # Only the fetch error and the unreadable robots.txt are unexplained.
        assert record["unexplained_skip_count"] == 2
    else:
        engine.config.same_host_only = False
        asyncio.run(engine.crawl_open(seeds, run_id=RUN))
        record = engine.store.run_metadata[(RUN, "crawl_open")]
        assert record["enqueue_error_count"] == 0
    # An unreadable robots.txt is a failure, not a rule, so down.example is not "blocked".
    assert record["robots_blocked_urls"] == [blocked]


def test_the_context_reads_every_end_record_field_integrity_requires() -> None:
    assert set(_LIST_RECORD) <= set(_CRAWL_END_FIELDS)


def test_the_coverage_queries_never_carry_page_bodies_between_rows() -> None:
    queries: list[str] = []

    class Reports(CrawlReports):
        async def _run_id(self) -> str:
            return RUN

        async def _fetch(self, query: str, *args: object) -> list[dict[str, object]]:
            queries.append(query)
            if "information_schema.columns" in query:
                return [{"column_name": name} for name in ("content_extracted", "images_json")]
            return []

    asyncio.run(Reports(_ContextStore()).technical_audit_context())  # type: ignore[arg-type]
    coverage = next(query for query in queries if "AS snapshot_count" in query)
    # A whole-row projection in a reused CTE would materialise every stored body.
    assert not re.search(r"\b[a-z]\.\*|SELECT\s+\*", " ".join(queries))
    assert re.findall(r"html_compressed(?! IS NOT NULL)", " ".join(queries)) == []
    assert "WITH " not in coverage
    # Without OFFSET 0 PostgreSQL inlines the lateral subqueries and re-parses headers per FILTER.
    assert re.search(r"OFFSET 0\s*\)\s*served", coverage)
    # One population rule, evaluated once per statement.
    assert coverage.count(EXTRACTION_ELIGIBILITY_SQL) == 1


@pytest.mark.parametrize("initial", [200, 304])
def test_a_304_saved_response_is_untested_not_a_finding(initial) -> None:
    page = {**_GOOD_PAGE, "initial_status_code": initial, "final_status_code": 304}
    check = _check(_site_audit(pages={_PAGE: page}), "sitemap-integrity")
    assert check["status"] == "partial" and check["affected_count"] == 0, check["evidence"]


def test_a_304_live_sample_is_untested_not_a_finding() -> None:
    response = _response(_PAGE, b"", "text/html", status=304)
    check = _check(_site_audit(responses={_PAGE: response}), "sitemap-integrity")
    assert check["status"] == "partial" and check["affected_count"] == 0, check["evidence"]


def test_a_redirect_that_ends_in_304_is_still_a_redirect_finding() -> None:
    page = {**_GOOD_PAGE, "initial_status_code": 301, "final_status_code": 304}
    assert _check(_site_audit(pages={_PAGE: page}), "sitemap-integrity")["status"] == "finding"


def test_a_repeated_sitemap_url_says_which_kind_of_repeat_it_is() -> None:
    within = _check(_site_audit(locs=(_PAGE, _PAGE)), "sitemap-integrity")
    assert "listed more than once in the same sitemap file" in str(within["evidence"])
    other = f"{BASE}/other.xml"
    across = _site_audit(
        robots=f"User-agent: *\nSitemap: {_SITEMAP}\nSitemap: {other}\n",
        responses={other: _response(other, _urlset(_PAGE, f"{BASE}/only-here"), "application/xml")},
    )
    assert "listed in two different sitemap files" in str(_check(across, "sitemap-integrity")["evidence"])


@pytest.mark.parametrize("status", [0, 304, 408, 429, 500, 502, 524])
def test_untested_statuses_are_never_findings(status) -> None:
    saved = _site_audit(pages={_PAGE: {**_GOOD_PAGE, "initial_status_code": status, "final_status_code": status}})
    live = _site_audit(responses={_PAGE: _response(_PAGE, b"", "text/html", status=status)})
    declared = _site_audit(sitemap_status=status)
    for audit in (saved, live, declared):
        check = _check(audit, "sitemap-integrity")
        assert check["status"] == "partial" and check["affected_count"] == 0, check["evidence"]
    robots = _check(_site_audit(robots="", robots_status=status), "robots-controls")
    assert robots["status"] == "partial"


def test_cross_file_and_same_file_repeats_are_both_reported_once_per_url() -> None:
    other = f"{BASE}/other.xml"
    audit = _site_audit(
        robots=f"User-agent: *\nSitemap: {_SITEMAP}\nSitemap: {other}\n",
        responses={other: _response(other, _urlset(_PAGE, _PAGE), "application/xml")},
    )
    check = _check(audit, "sitemap-integrity")
    assert "two different sitemap files" in str(check["evidence"])
    assert "more than once in the same sitemap file" in str(check["evidence"])
    assert check["affected_count"] == 1


@pytest.mark.parametrize("initial", [0, 304, 408, 429, 503])
def test_an_untested_first_response_is_not_judged_by_what_followed(initial) -> None:
    page = {**_GOOD_PAGE, "initial_status_code": initial, "final_status_code": 404}
    check = _check(_site_audit(pages={_PAGE: page}), "sitemap-integrity")
    assert check["status"] == "partial" and check["affected_count"] == 0, check["evidence"]


def test_python_and_sql_agree_on_untested_statuses() -> None:
    statuses = [None, *range(1000)]
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE responses (status INTEGER)")
        db.executemany("INSERT INTO responses VALUES (?)", [(status,) for status in statuses])
        rows = db.execute(f"SELECT status, {untested_status_sql('status')} FROM responses").fetchall()

    assert {status: bool(untested) for status, untested in rows} == {s: _untested_status(s) for s in statuses}
    assert untested_status_sql("s.final_status_code") in EXTRACTION_ELIGIBILITY_SQL
