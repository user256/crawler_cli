"""Producers for the probe-backed observation kinds (ticket 409).

Offline: the engine runs for real (robots, scope, rate and circuit controls)
with only its backend fetch replaced, and every bundle goes back through the
question runner.
"""

from __future__ import annotations

import asyncio
from collections import Counter
import contextlib
import dataclasses
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from crawler_cli import __main__ as cli
from crawler_cli.audit_observations import (
    attach_observations,
    collection,
    collection_from_exposure_inventory,
    load_observation_bundle,
    new_bundle,
)
from crawler_cli import audit_probes, audit_render_probes
from crawler_cli.audit_probes import ExternalLinks, ProbeInputError
from crawler_cli.audit_render_probes import PageProbe, select_render_pages
from crawler_cli.backends import PlaywrightBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.engine import CrawlEngine
from crawler_cli.models import FetchResponse
from crawler_cli.response_headers import ResponseHeaders
from crawler_cli.technical_audit import build_technical_audit
from crawler_cli.technical_audit_questions import answer_questions, load_question_registry
from test_technical_audit_observed_answers import _context

REGISTRY = load_question_registry()
# A run that passes audit-run-integrity, without which no probe answer is Healthy.
CONTEXT = _context(
    run_id="qa",
    html_count=1,
    parsed_html_count=1,
    seed_hosts=["example.com"],
    seed_origins=["https://example.com"],
    coverage={"successful_html_count": 1},
)
PROFILE = {"canonical_host": "https://example.com", "nonproduction_hosts": ["staging.example.com"], "templates": {}}


def page(url: str, status: int = 200, body: str = "<html><body>ok</body></html>", headers=None, **extra):
    return FetchResponse(
        url=url,
        requested_url=url,
        status=status,
        headers={"content-type": "text/html", **(headers or {})},
        body=body.encode(),
        text=body,
        **extra,
    )


def site(routes: dict[str, object], requests: list[str] | None = None):
    """A fake backend fetch; unknown robots.txt is a 404, unknown pages are 404."""

    async def fetch(self, url: str, purpose: str):
        if requests is not None:
            requests.append(url)
        outcome = routes.get(url)
        if outcome is None:
            return page(url, 404, "not found")
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(self, url)
        return dataclasses.replace(outcome, url=url, requested_url=url)

    return patch.object(CrawlEngine, "_fetch_unscoped", fetch)


def manifest(tmp_path: Path, *origins: str) -> str:
    target = tmp_path / "manifest.json"
    target.write_text(
        json.dumps(
            {
                "schema_version": "crawler-cli/scope-manifest/1",
                "authorization_reference": "TEST-1",
                "operator": "tester",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2099-01-01T00:00:00Z",
                "allowed_origins": list(origins),
                "allowed_path_prefixes": ["/"],
            }
        )
    )
    return str(target)


async def observe(tmp_path: Path, *flags: str, context=None, html=(), rows=()):
    """Run the command; return ``(exit code, bundle or None, stderr)``."""

    async def iter_run_html(*, run_id=None):
        for item in html:
            yield item

    store = SimpleNamespace(close=AsyncMock(), iter_run_html=iter_run_html)
    reports = SimpleNamespace(
        _run_id=AsyncMock(return_value="qa"),
        technical_audit_context=AsyncMock(return_value=context or CONTEXT),
        current_site_join_inventory=AsyncMock(return_value=list(rows)),
    )
    target = tmp_path / "observations.json"
    args = cli._build_parser().parse_args(
        ["technical-audit-observations", "--crawl-run-id", "qa", "--out", str(target), "--probe-delay", "0", *flags]
    )
    stderr = io.StringIO()
    with (
        patch.object(cli, "_store_from_args", return_value=store),
        patch.object(cli, "CrawlReports", return_value=reports),
        contextlib.redirect_stderr(stderr),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        code = await cli._run_technical_audit_observations(args)
    bundle = load_observation_bundle(target) if target.exists() else None
    return code, bundle, stderr.getvalue()


def answers(bundle: dict, profile: dict = PROFILE) -> dict[str, dict]:
    audit = attach_observations(build_technical_audit(crawl_run_id="qa", reports={}, run_context=CONTEXT), [bundle])
    return {row["id"]: row for row in answer_questions(audit, REGISTRY, profile)}


def only(bundle: dict) -> dict:
    (item,) = bundle["collections"]
    return item


def profile_file(tmp_path: Path, profile: dict = PROFILE) -> str:
    target = tmp_path / "profile.json"
    target.write_text(json.dumps(profile))
    return str(target)


# --- host-probe ------------------------------------------------------------------


async def host_run(tmp_path: Path, routes, requests=None, origins=("https://staging.example.com",)):
    with site(routes, requests):
        code, bundle, stderr = await observe(
            tmp_path,
            "--probe-hosts",
            "--site-profile",
            profile_file(tmp_path),
            "--scope-manifest",
            manifest(tmp_path, *origins),
        )
    assert code == 0, stderr
    return bundle


@pytest.mark.asyncio
async def test_exposed_host_is_recorded_and_answers_q27_and_q77(tmp_path: Path) -> None:
    url = "https://staging.example.com/"
    bundle = await host_run(tmp_path, {url: page(url)})
    item = only(bundle)
    # Only the profile list was looked at: other hosts were never searched for.
    assert item["coverage_state"] == "partial"
    record = item["records"][0]
    assert (record["status"], record["noindex"], record["robots_blocked"]) == (200, False, False)
    assert record["canonical_to_main_host"] is False and record["auth_required"] is False
    result = answers(bundle)
    assert result["Q27"]["status"] != "Healthy" and result["Q27"]["status"] != "Pending"
    assert result["Q77"]["status"] != "Pending"


@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        (page("u", 403, "denied"), "blocked"),
        (page("u", 429, "slow down"), "rate_limited"),
        (page("u", 503, "oops"), "server_error"),
        (page("u", 403, "x", {"cf-mitigated": "challenge"}), "challenged"),
        (TimeoutError(), "timeout"),
        (ConnectionError(), "transport_error"),
    ],
)
@pytest.mark.asyncio
async def test_unanswered_host_is_never_clean(tmp_path: Path, outcome, state: str) -> None:
    bundle = await host_run(tmp_path, {"https://staging.example.com/": outcome})
    item = only(bundle)
    assert item["coverage_state"] == "partial"
    assert item["records"][0]["state"] == state and item["records"][0]["status"] is None
    assert {answers(bundle)[qid]["status"] for qid in ("Q27", "Q77")} == {"Pending"}


@pytest.mark.asyncio
async def test_robots_disallowed_host_is_not_requested(tmp_path: Path) -> None:
    requests: list[str] = []
    robots = page("https://staging.example.com/robots.txt", 200, "User-agent: *\nDisallow: /")
    bundle = await host_run(tmp_path, {"https://staging.example.com/robots.txt": robots}, requests)
    assert only(bundle)["records"][0]["state"] == "robots_disallowed"
    assert "https://staging.example.com/" not in requests
    assert answers(bundle)["Q27"]["status"] == "Pending"


@pytest.mark.asyncio
async def test_host_outside_the_manifest_is_neither_resolved_nor_requested(tmp_path: Path) -> None:
    requests: list[str] = []
    bundle = await host_run(tmp_path, {}, requests, origins=("https://example.com",))
    assert only(bundle)["records"][0]["state"] == "not_authorised"
    assert requests == []
    assert answers(bundle)["Q77"]["status"] == "Pending"


@pytest.mark.asyncio
async def test_live_probes_that_need_a_manifest_refuse_before_any_request(tmp_path: Path) -> None:
    for flags in (["--probe-hosts", "--site-profile", profile_file(tmp_path)], ["--recheck-external-links"]):
        requests: list[str] = []
        with site({}, requests):
            code, bundle, stderr = await observe(tmp_path, *flags)
        assert code != 0 and bundle is None and "requires --scope-manifest" in stderr and requests == []


@pytest.mark.asyncio
async def test_a_scoped_crawl_run_needs_the_manifest_for_any_live_probe(tmp_path: Path) -> None:
    policy = tmp_path / "paths.json"
    policy.write_text('{"protected": ["/admin/"]}')
    code, _, stderr = await observe(
        tmp_path, "--probe-utility-paths", str(policy), context={**CONTEXT, "authorization_scope_active": True}
    )
    assert code != 0 and "--scope-manifest" in stderr


# --- utility-path-probe ------------------------------------------------------------


async def utility_run(tmp_path: Path, policy: dict, routes, *flags: str, requests=None):
    target = tmp_path / "paths.json"
    target.write_text(json.dumps(policy))
    with site(routes, requests):
        code, bundle, stderr = await observe(tmp_path, "--probe-utility-paths", str(target), *flags)
    assert code == 0, stderr
    return bundle


@pytest.mark.asyncio
async def test_utility_paths_separate_exposure_denial_and_unproven(tmp_path: Path) -> None:
    base = "https://example.com"
    routes = {
        f"{base}/secret/": page(f"{base}/secret/", body="<h1>Draft budget</h1>"),
        f"{base}/admin/": page(f"{base}/admin/", 302, "", {"location": "/login?next=/admin/"}),
        f"{base}/cms/": page(f"{base}/cms/", body="<input type='password'>"),
        f"{base}/preview/": page(f"{base}/preview/"),
    }
    policy = {
        "protected": [
            {"path": "/secret/", "protected_content_marker": "Draft budget"},
            "/admin/",
            "/cms/",
        ],
        "public-utility": ["/preview/", "/missing/"],
    }
    requests: list[str] = []
    bundle = await utility_run(tmp_path, policy, routes, requests=requests)
    assert not any("/login" in url for url in requests)
    records = {row["url"].removeprefix(base): row for row in only(bundle)["records"]}
    assert records["/secret/"]["exposes_content"] is True
    assert records["/admin/"]["auth_required"] is True and records["/admin/"]["exposes_content"] is False
    # A 200 login page without a marker proves nothing either way.
    assert records["/cms/"]["state"] == "inconclusive" and "exposes_content" not in records["/cms/"]
    assert (records["/preview/"]["noindex"], records["/preview/"]["robots_blocked"]) == (False, False)
    assert "noindex" not in records["/missing/"]
    assert only(bundle)["coverage_state"] == "partial"
    assert answers(bundle)["Q102"]["status"] not in {"Healthy", "Pending"}


@pytest.mark.asyncio
async def test_utility_path_cap_and_failures_keep_q102_below_healthy(tmp_path: Path) -> None:
    policy = {"protected": ["/a/", "/b/"]}
    routes = {"https://example.com/a/": page("u", 401, "")}
    bundle = await utility_run(tmp_path, policy, routes, "--utility-paths-max", "1")
    item = only(bundle)
    assert item["coverage_state"] == "partial" and item["population"]["omitted_count"] == 1
    assert answers(bundle)["Q102"]["status"] != "Healthy"
    failed = await utility_run(tmp_path, policy, {url: TimeoutError() for url in ("https://example.com/a/",)})
    assert only(failed)["records"][0]["state"] == "timeout"


@pytest.mark.asyncio
async def test_all_paths_denied_can_be_healthy(tmp_path: Path) -> None:
    bundle = await utility_run(tmp_path, {"protected": ["/a/"]}, {"https://example.com/a/": page("u", 401, "")})
    assert only(bundle)["coverage_state"] == "complete"
    assert answers(bundle)["Q102"]["status"] == "Healthy"


# --- external-link-recheck -----------------------------------------------------------


async def link_run(tmp_path: Path, anchors: str, routes, *flags: str, requests=None, origins=("https://other.test",)):
    with site(routes, requests):
        code, bundle, stderr = await observe(
            tmp_path,
            "--recheck-external-links",
            "--scope-manifest",
            manifest(tmp_path, "https://example.com", *origins),
            *flags,
            html=[("https://example.com/", f"<html><body>{anchors}</body></html>")],
        )
    assert code == 0, stderr
    return bundle


@pytest.mark.asyncio
async def test_broken_external_link_is_confirmed_by_two_requests(tmp_path: Path) -> None:
    requests: list[str] = []
    bundle = await link_run(
        tmp_path,
        '<a href="https://other.test/gone" rel="nofollow">a</a><a href="/internal">b</a>'
        '<a href="https://other.test/ok#frag">c</a>',
        {"https://other.test/ok": page("u")},
        requests=requests,
    )
    records = {row["target_url"]: row for row in only(bundle)["records"]}
    assert (
        records["https://other.test/gone"]["status"] == 404 and records["https://other.test/gone"]["rel"] == "nofollow"
    )
    assert records["https://other.test/ok"]["status"] == 200 and records["https://other.test/ok"]["rel"] is None
    assert requests.count("https://other.test/gone") == 2
    assert only(bundle)["coverage_state"] == "complete"
    assert answers(bundle)["Q28"]["status"] == "Issue"


@pytest.mark.asyncio
async def test_intermittent_blocked_unauthorised_and_capped_links_are_untested(tmp_path: Path) -> None:
    seen: list[str] = []

    def flaky(_engine, url):
        seen.append(url)
        return page(url, 404 if len(seen) == 1 else 503)

    requests: list[str] = []
    bundle = await link_run(
        tmp_path,
        '<a href="https://other.test/a-flaky">1</a><a href="https://other.test/b-blocked">2</a>'
        '<a href="https://other.test/c-capped">3</a><a href="https://unlisted.test/x">4</a>',
        {"https://other.test/a-flaky": flaky, "https://other.test/b-blocked": page("u", 403, "")},
        "--external-links-max",
        "2",
        requests=requests,
    )
    states = {row["target_url"]: (row["state"], row["status"]) for row in only(bundle)["records"]}
    assert states == {
        "https://other.test/a-flaky": ("inconclusive", None),
        "https://other.test/b-blocked": ("blocked", None),
        "https://other.test/c-capped": ("capped", None),
        "https://unlisted.test/x": ("out_of_scope", None),
    }
    assert not any("unlisted.test" in url or "c-capped" in url for url in requests)
    assert only(bundle)["coverage_state"] == "partial"
    assert answers(bundle)["Q28"]["status"] == "Pending"


def test_external_links_keep_the_least_qualified_rel_per_source() -> None:
    links = ExternalLinks({})
    links.add_page(
        "https://www.example.com/p",
        '<a href="https://o.test/x">bare</a><a rel="sponsored" href="https://o.test/x">ok</a>'
        '<a href="https://example.com/own">own</a><a href="mailto:a@b.test">mail</a>',
    )
    assert links.targets == {"https://o.test/x": {"https://www.example.com/p": None}}


# --- render-trace and mobile-render ------------------------------------------------

ROWS = [{"url": f"https://example.com/news/{n}", "kind": "html", "final_status_code": 200} for n in range(4)]
TRACE = {
    "api_request_count": 60,
    "uncacheable_api_urls": [],
    "images_total": 0,
    "images_missing_dimensions": 0,
    "critical_origins": [],
    "preconnect_origins": [],
}
OVERLAY = {"overlay_viewport_share": 0.9, "overlay_kind": "cookie-consent"}


def browser(data: dict | None):
    def respond(engine, url):
        probe = engine.backend.page_probe
        probe.data = None if data is None else dict(OVERLAY if probe.mobile else data)
        return page(url, render_settled=True, raw_text="<main>one two</main>", lcp_ms=900.0, cls=0.0)

    return respond


async def render_run(tmp_path: Path, routes, *flags: str, started=None):
    resolved = AsyncMock(return_value=["93.184.216.34"])
    with (
        site(routes),
        patch.object(PlaywrightBackend, "_ensure_started", started or AsyncMock()),
        patch("crawler_cli.audit_probes.resolve_destination", resolved),
    ):
        code, bundle, stderr = await observe(tmp_path, *flags, rows=ROWS)
    assert code == 0, stderr
    return bundle


@pytest.mark.asyncio
async def test_render_probes_produce_records_the_runner_answers(tmp_path: Path) -> None:
    routes = {row["url"]: browser(TRACE) for row in ROWS}
    bundle = await render_run(tmp_path, routes, "--render-trace", "--mobile-render", "--render-per-template", "4")
    trace, mobile = bundle["collections"]
    assert (trace["kind"], trace["coverage_state"]) == ("render-trace", "complete")
    assert (mobile["kind"], mobile["coverage_state"]) == ("mobile-render", "complete")
    assert trace["records"][0]["lcp_ms"] == 900.0
    assert mobile["records"][0]["raw_primary_words"] == 2
    result = answers(bundle)
    assert result["Q35"]["status"] == "Needs validation"
    assert result["Q95"]["status"] == "Needs validation"
    assert result["Q29"]["status"] != "Pending"


@pytest.mark.asyncio
async def test_render_sample_is_partial(tmp_path: Path) -> None:
    bundle = await render_run(tmp_path, {row["url"]: browser(TRACE) for row in ROWS}, "--render-trace")
    item = only(bundle)
    assert item["coverage_state"] == "partial" and len(item["records"]) == 3
    assert answers(bundle)["Q64"]["status"] != "Healthy"


@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        (lambda engine, url: page(url, render_settled=False), "timeout"),
        (lambda engine, url: page(url, 503, render_settled=True), "server_error"),
        (lambda engine, url: page(url, 403, render_settled=True), "blocked"),
        (TimeoutError(), "timeout"),
    ],
)
@pytest.mark.asyncio
async def test_unmeasured_renders_leave_questions_pending(tmp_path: Path, outcome, state: str) -> None:
    bundle = await render_run(tmp_path, {row["url"]: outcome for row in ROWS}, "--render-trace", "--mobile-render")
    for item in bundle["collections"]:
        assert item["coverage_state"] == "partial"
        assert item["records"][0]["state"] == state
    result = answers(bundle)
    assert {result[qid]["status"] for qid in ("Q29", "Q35", "Q64", "Q68", "Q69", "Q95")} == {"Pending"}


@pytest.mark.asyncio
async def test_missing_browser_records_unavailable_evidence(tmp_path: Path) -> None:
    started = AsyncMock(side_effect=RuntimeError("playwright backend requested but playwright is not installed"))
    bundle = await render_run(tmp_path, {}, "--render-trace", started=started)
    item = only(bundle)
    assert item["coverage_state"] == "partial" and "not installed" in item["scope"]
    assert {row["state"] for row in item["records"]} == {"unavailable"}
    assert answers(bundle)["Q35"]["status"] == "Pending"


def test_render_selection_is_round_robin_and_capped() -> None:
    rows = ROWS + [{"url": "https://example.com/guides/a", "kind": "html", "final_status_code": 200}]
    selected, eligible = select_render_pages(rows, None, per_template=2, max_pages=2)
    assert eligible == 5
    assert [url for url, _ in selected] == ["https://example.com/guides/a", "https://example.com/news/0"]


@pytest.mark.asyncio
async def test_page_probe_counts_requests_and_builds_critical_origins() -> None:
    probe = PageProbe(mobile=False)
    probe.on_request(SimpleNamespace(resource_type="fetch", url="https://example.com/api"))
    probe.on_request(SimpleNamespace(resource_type="font", url="https://fonts.test/f.woff2"))
    probe.on_response(
        SimpleNamespace(
            url="https://example.com/api",
            headers={"cache-control": "private"},
            request=SimpleNamespace(resource_type="fetch"),
        )
    )
    measured = {
        "blocking_urls": ["https://cdn.test/a.css"],
        "preconnect_urls": ["https://cdn.test/"],
        "lcp_element": {"type": "image", "src": "https://img.test/h.jpg"},
    }
    await probe.collect(SimpleNamespace(evaluate=AsyncMock(return_value=measured)))
    assert probe.data is not None
    assert probe.data["api_request_count"] == 1
    assert probe.data["uncacheable_api_urls"] == ["https://example.com/api"]
    assert probe.data["critical_origins"] == ["https://cdn.test", "https://fonts.test", "https://img.test"]
    assert probe.data["preconnect_origins"] == ["https://cdn.test"]


@pytest.mark.asyncio
async def test_clean_profile_hosts_alone_never_read_healthy(tmp_path: Path) -> None:
    url = "https://staging.example.com/"
    bundle = await host_run(tmp_path, {url: page(url, 401, "")})
    assert only(bundle)["records"][0]["state"] == "answered"
    assert {answers(bundle)[qid]["status"] for qid in ("Q27", "Q77")}.isdisjoint({"Healthy"})


def test_a_fully_requested_exposure_inventory_is_not_complete_host_coverage() -> None:
    artifact = {
        "schema_version": "crawler-cli/exposure-inventory/1",
        "candidates": [{"hostname": "staging.example.com", "state": "reachable", "http": {"status": 401}}],
    }
    assert collection_from_exposure_inventory(artifact)["coverage_state"] == "partial"


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", [{"raw_text": None}, {"raw_text": "<main>a", "raw_text_truncated": True}])
async def test_mobile_render_without_a_full_raw_baseline_is_incomplete(tmp_path: Path, gap: dict) -> None:
    def respond(engine, url):
        engine.backend.page_probe.data = {"overlay_viewport_share": 0.0, "overlay_kind": None}
        return page(url, render_settled=True, **gap)

    bundle = await render_run(
        tmp_path, {row["url"]: respond for row in ROWS}, "--mobile-render", "--render-per-template", "4"
    )
    item = only(bundle)
    assert item["coverage_state"] == "partial"
    assert {row["state"] for row in item["records"]} == {"inconclusive"}
    assert item["records"][0]["overlay_viewport_share"] == 0.0
    assert "rendered_primary_words" not in item["records"][0]
    assert answers(bundle)["Q95"]["status"] == "Pending"


@pytest.mark.parametrize("words", [(0, 0), (0, 40)])
def test_an_undefined_content_ratio_is_not_clean(words: tuple[int, int]) -> None:
    record = {"url": "https://example.com/", "overlay_viewport_share": 0.0}
    record.update(raw_primary_words=words[0], rendered_primary_words=words[1])
    bundle = new_bundle("qa", [collection("mobile-render", [record], source="t", scope="t", coverage_state="complete")])
    assert answers(bundle)["Q95"]["status"] == "Pending"
    record["overlay_viewport_share"] = 0.9
    bundle = new_bundle("qa", [collection("mobile-render", [record], source="t", scope="t", coverage_state="complete")])
    assert answers(bundle)["Q95"]["status"] == "Needs validation"


@pytest.mark.asyncio
async def test_render_refuses_to_run_behind_another_proxy() -> None:
    engine = CrawlEngine(CrawlConfig(backend="playwright", proxy="http://127.0.0.1:9"))
    probe = audit_render_probes.PageProbe(mobile=False)
    with pytest.raises(ProbeInputError):
        await audit_render_probes.collect_render_observations(
            engine, probe, [("https://example.com/", "home")], eligible_count=1, max_pages=1
        )


_VITALS = {"url": "https://example.com/a", "template": "a", "lcp_ms": 100, "cls": 0.0, "inp_ms": 10}


def _trace(*records: dict) -> dict:
    bundle = new_bundle(
        "qa", [collection("render-trace", list(records), source="t", scope="t", coverage_state="complete")]
    )
    return answers(bundle)


@pytest.mark.parametrize(
    "images",
    [
        [{}],
        [{"images_total": 10}],
        [{"images_missing_dimensions": 0}],
        [{"images_total": None, "images_missing_dimensions": 0}],
        [{"images_total": 4, "images_missing_dimensions": 0}, {}],
    ],
)
def test_absent_image_counts_are_never_healthy(images: list[dict]) -> None:
    assert _trace(*[{**_VITALS, **fields} for fields in images])["Q29"]["status"] != "Healthy"


def test_measured_image_counts_decide_q29() -> None:
    assert _trace({**_VITALS, "images_total": 0})["Q29"]["status"] == "Healthy"
    broken = {**_VITALS, "images_total": 10, "images_missing_dimensions": 9}
    assert _trace(broken, _VITALS)["Q29"]["status"] == "Needs validation"
    assert _trace(broken, _VITALS)["Q29"]["answer"] == "Yes"


def test_a_metric_missing_from_some_pages_is_not_healthy() -> None:
    record = {**_VITALS, "images_total": 0}
    partial = {key: value for key, value in record.items() if key != "lcp_ms"}
    assert _trace(record, partial)["Q29"]["status"] != "Healthy"


@pytest.mark.parametrize(
    "qid,fields",
    [
        ("Q35", {"api_request_count": 1}),
        ("Q64", {"critical_origins": None, "preconnect_origins": []}),
        ("Q64", {"critical_origins": ["https://fonts.example.net"]}),
    ],
)
def test_other_absent_trace_fields_are_untested(qid: str, fields: dict) -> None:
    assert _trace({**_VITALS, **fields})[qid]["status"] == "Pending"


_CLEAN = {
    "utility-path-probe": (
        "Q102",
        {"url": "https://example.com/admin/", "path_class": "protected", "status": 401, "exposes_content": False},
    ),
    "external-link-recheck": (
        "Q28",
        {"source_url": "https://example.com/", "target_url": "https://other.test/", "status": 200, "rel": None},
    ),
    "render-trace": ("Q29", {**_VITALS, "images_total": 0}),
    "mobile-render": (
        "Q95",
        {
            "url": "https://example.com/",
            "overlay_viewport_share": 0.0,
            "raw_primary_words": 5,
            "rendered_primary_words": 5,
        },
    ),
}


def _answer_for(kind: str, record: dict, context: dict) -> dict:
    bundle = new_bundle("qa", [collection(kind, [record], source="t", scope="t", coverage_state="complete")])
    audit = attach_observations(build_technical_audit(crawl_run_id="qa", reports={}, run_context=context), [bundle])
    question, _ = _CLEAN[kind]
    return {row["id"]: row for row in answer_questions(audit, REGISTRY, PROFILE)}[question]


@pytest.mark.parametrize("kind", sorted(_CLEAN))
def test_a_probe_cannot_pass_for_a_run_that_is_not_whole(kind: str) -> None:
    record = _CLEAN[kind][1]
    assert _answer_for(kind, record, CONTEXT)["status"] == "Healthy"
    for context in ({**CONTEXT, "error_response_count": 3}, {**CONTEXT, "frontier_pending": 2}):
        row = _answer_for(kind, record, context)
        assert row["status"] != "Healthy", row


@pytest.mark.parametrize("status", [304, 408, 429, 500, 503])
@pytest.mark.parametrize("kind", ["external-link-recheck", "utility-path-probe"])
def test_a_status_that_says_nothing_about_the_page_is_untested(kind: str, status: int) -> None:
    row = _answer_for(kind, {**_CLEAN[kind][1], "status": status}, CONTEXT)
    assert row["status"] == "Pending", row


@pytest.mark.parametrize("status", [304, 408, 500])
def test_an_untested_host_status_is_not_a_clean_host(status: int) -> None:
    record = {"host": "staging.example.com", "status": status, "discovered_via": "t"}
    bundle = new_bundle("qa", [collection("host-probe", [record], source="t", scope="t", coverage_state="complete")])
    assert answers(bundle)["Q27"]["status"] == "Pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,state", [(304, "inconclusive"), (408, "timeout"), (429, "rate_limited")])
async def test_probes_record_untested_statuses_as_unread(tmp_path: Path, status: int, state: str) -> None:
    bundle = await host_run(tmp_path, {"https://staging.example.com/": page("u", status)})
    (record,) = only(bundle)["records"]
    assert (record["state"], record["status"]) == (state, None)


_ATTEMPTS = {"broken": 404, "unauthorised": 401, "blocked": 403, "untested": 503, "working": 200, "timeout": None}
_CONFIRMATIONS = [
    ("broken", "broken", "answered", 404),
    ("broken", "unauthorised", "inconclusive", None),
    ("broken", "blocked", "inconclusive", None),
    ("broken", "untested", "inconclusive", None),
    ("broken", "timeout", "inconclusive", None),
    ("broken", "working", "answered", 200),
    # Only a broken status or a failed request is tried again.
    ("unauthorised", "broken", "blocked", None),
    ("blocked", "broken", "blocked", None),
    ("untested", "broken", "server_error", None),
    ("working", "broken", "answered", 200),
    # A failed request proves nothing, so one broken answer after it is not enough.
    ("timeout", "broken", "inconclusive", None),
    ("timeout", "blocked", "blocked", None),
    ("timeout", "untested", "server_error", None),
    ("timeout", "timeout", "timeout", None),
    ("timeout", "working", "answered", 200),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("first,retry,state,status", _CONFIRMATIONS)
async def test_a_link_is_broken_only_when_both_attempts_say_so(
    tmp_path: Path, first: str, retry: str, state: str, status: int | None
) -> None:
    attempts = [first, retry]

    def respond(_engine, url):
        code = _ATTEMPTS[attempts.pop(0)]
        if code is None:
            raise TimeoutError
        return page(url, code)

    bundle = await link_run(tmp_path, '<a href="https://other.test/x">x</a>', {"https://other.test/x": respond})
    (record,) = only(bundle)["records"]
    assert (record["state"], record["status"]) == (state, status), record
    confirmed = (first, retry) == ("broken", "broken")
    assert (answers(bundle)["Q28"]["answer"] == "Yes") is confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authorised,requested",
    [("http://example.com:8080", ["http://example.com:8080/admin/"]), ("https://example.com", [])],
)
async def test_utility_probes_use_the_runs_real_origin(tmp_path: Path, authorised: str, requested: list[str]) -> None:
    target = tmp_path / "paths.json"
    target.write_text(json.dumps({"protected": ["/admin/"]}))
    requests: list[str] = []
    with site({}, requests):
        code, bundle, stderr = await observe(
            tmp_path,
            "--probe-utility-paths",
            str(target),
            "--scope-manifest",
            manifest(tmp_path, authorised),
            context={**CONTEXT, "seed_origins": ["http://example.com:8080"]},
        )
    assert code == 0, stderr
    assert [url for url in requests if not url.endswith("/robots.txt")] == requested
    (record,) = only(bundle)["records"]
    assert record["url"] == "http://example.com:8080/admin/"


@pytest.mark.asyncio
async def test_live_probes_refuse_a_run_without_seed_origins(tmp_path: Path) -> None:
    target = tmp_path / "paths.json"
    target.write_text(json.dumps({"protected": ["/admin/"]}))
    context = {key: value for key, value in CONTEXT.items() if key != "seed_origins"}
    code, bundle, stderr = await observe(tmp_path, "--probe-utility-paths", str(target), context=context)
    assert code != 0 and bundle is None and "seed origins" in stderr


def test_every_render_that_reaches_a_proxy_limit_is_capped() -> None:
    probe = PageProbe(mobile=False)
    probe._proxy = SimpleNamespace(limit_counts=Counter({"connections": 5000}))

    async def lossy(_engine, url):
        probe._proxy.limit_counts["connections"] += 1
        return SimpleNamespace()

    with patch.object(audit_render_probes, "probe_url", lossy):
        for _ in range(2):
            outcome = asyncio.run(audit_render_probes._render(None, probe, "https://example.com/"))
            assert outcome[:2] == ("capped", "proxy_limit:connections")


@pytest.mark.parametrize(
    ("lines", "noindex"),
    [
        (["foobot: noindex"], False),
        (["foobot: none", "nofollow"], False),
        (["foobot: nofollow", "noindex"], True),
        (["googlebot: noindex"], True),
        (["unavailable_after: Fri, 31-Dec-99 23:59:59 GMT", "none"], True),
    ],
)
def test_repeated_x_robots_tag_lines_are_read_one_by_one(lines: list[str], noindex: bool) -> None:
    result = SimpleNamespace(
        headers=ResponseHeaders([("X-Robots-Tag", line) for line in lines]),
        final_url="https://example.com/",
        extracted=None,
        content_type="application/pdf",
        body_truncated=False,
    )
    assert audit_probes._noindex(result) is noindex


def test_repeated_cache_control_lines_still_mark_an_api_response_uncacheable() -> None:
    probe = audit_render_probes.PageProbe(mobile=False)
    probe.on_response(
        SimpleNamespace(
            request=SimpleNamespace(resource_type="fetch"),
            headers={"cache-control": "public, max-age=60\nno-store"},
            url="https://example.com/api",
        )
    )
    assert list(probe._uncacheable) == ["https://example.com/api"]
