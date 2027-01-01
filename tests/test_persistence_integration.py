"""Integration tests for AsyncpgStore against a real PostgreSQL database.

These tests are skipped when CRAWLER_CLI_TEST_DSN is not set.  In CI they
run against a postgres:16 service container.

The DSN's database name must start with ``crawler_cli_test_`` (conftest
refuses anything else; ticket 422). Local recipe: docs/testing-with-postgres.md.
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from crawler_cli.detection.analytics import AnalyticsDetectionResult, AnalyticsHit
from crawler_cli.extract import extract_links, extract_page_data
from crawler_cli.hashing import sha256_hash, simhash64
from crawler_cli.models import DiscoveredLink, ExtractedContent, HreflangLink, RobotsDirectives
from crawler_cli.models import (
    CrawlResult,
    CssUrlCandidate,
    FetchResponse,
    JavaScriptUrlCandidate,
    RenderUrlCandidate,
)
from crawler_cli import CrawlConfig, CrawlEngine
from crawler_cli.intent_overlap import compute_exclusion
from crawler_cli.persistence import AsyncpgStore, CRAWL_TABLES, SCHEMA_STATEMENTS
from crawler_cli.reports import SNAPSHOT_OPTIONAL_COLUMNS, CrawlReports
from crawler_cli.technical_audit_evidence import HEADING_LINK_XPATH_PATTERN
from crawler_cli.transport_security import transport_security_report


_DSN = os.environ.get("CRAWLER_CLI_TEST_DSN", "")

pytestmark = pytest.mark.integration


@pytest.fixture
def dsn() -> str:
    if not _DSN:
        pytest.skip("CRAWLER_CLI_TEST_DSN not set")
    return _DSN


@pytest_asyncio.fixture
async def store(dsn: str) -> AsyncpgStore:
    s = AsyncpgStore(dsn)
    await s.initialize()
    yield s
    await s.truncate_crawl_tables()
    await s.close()


async def _drop_all_crawl_tables(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f"DROP TABLE IF EXISTS {', '.join(CRAWL_TABLES)} CASCADE")
    finally:
        await conn.close()


class FakeBackend:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages

    async def fetch(self, url: str) -> FetchResponse:
        html = self.pages[url]
        return FetchResponse(
            url=url,
            requested_url=url,
            status=200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            body=html.encode("utf-8"),
            text=html,
        )


@pytest.mark.asyncio
async def test_initialize_is_idempotent(store: AsyncpgStore) -> None:
    """Running initialize() twice must not raise."""
    await store.initialize()
    await store.initialize()


@pytest.mark.asyncio
async def test_technical_audit_context_reads_the_end_record_and_unfetched_urls(store: AsyncpgStore) -> None:
    """Ticket 430: excluded URLs are not errors; failed ones are, and the page limit and resume are read back."""
    run_id = "run-integrity"
    seed, failed, asset = (f"https://integrity.example/{path}" for path in ("", "failed", "logo.png"))
    await store.create_crawl_run(run_id, seed_urls=[seed], config_hash="integrity", config={})
    await store.enqueue_frontier([(seed, 0, None, 0.0), (failed, 1, seed, 0.0)])
    await store.persist(
        CrawlResult(
            requested_url=seed,
            final_url=seed,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="test",
            extracted=None,
            raw_html="<html></html>",
        )
    )
    blocked, stale = (f"https://integrity.example/{path}" for path in ("blocked", "stale"))
    # An earlier run excluded "stale"; that says nothing about this run's failure to fetch it.
    await store.create_crawl_run("earlier", seed_urls=[seed], config_hash="earlier", config={})
    await store.record_sources_bulk([(stale, "static_asset")], source="link")
    store.set_active_crawl_run(run_id)
    await store.enqueue_frontier([(blocked, 1, seed, 0.0), (stale, 1, seed, 0.0)])
    await store.record_sources_bulk([(asset, "static_asset")], source="link")
    await store.frontier_mark_done([seed, failed, asset, blocked, stale])
    await store.save_metadata(
        "crawl_open", {"max_urls": 10, "resume": True, "seed_urls": [seed], "robots_blocked_urls": [blocked]}
    )
    await store.update_crawl_run_status(run_id, "complete")

    context = await CrawlReports(store, run_id=run_id).technical_audit_context()

    assert context["unfetched_url_count"] == 2  # failed and stale
    assert context["crawl_record"] == {"max_urls": 10, "resume": True}
    assert context["missing_seed_url_count"] is None
    assert context["seed_origins"] == ["https://integrity.example"]


async def _serve_fixture_site():
    """A local site with every kind of answer a complete crawl must accept."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    def page(body: str, content_type: str = "text/html", status: int = 200):
        async def handler(request):
            return web.Response(text=body, content_type=content_type, status=status)

        return handler

    async def moved(request):
        raise web.HTTPMovedPermanently("/new")

    links = ("/ok", "/old", "/gone", "/gone-text", "/report.pdf", "/private")
    home = "".join(f'<a href="{link}">{link}</a>' for link in links)
    app = web.Application()
    app.router.add_get("/robots.txt", page("User-agent: *\nDisallow: /private\n", "text/plain"))
    app.router.add_get("/", page(f"<html><head><title>Home</title></head><body>{home}</body></html>"))
    app.router.add_get("/ok", page("<html><head><title>Ok</title></head><body>ok</body></html>"))
    app.router.add_get("/old", moved)
    app.router.add_get("/new", page("<html><head><title>New</title></head><body>new</body></html>"))
    app.router.add_get("/gone", page("<html><body>not here</body></html>", status=404))
    app.router.add_get("/gone-text", page("not here", "text/plain", 404))
    app.router.add_get("/report.pdf", page("%PDF-1.4 " + "x" * 2000, "application/pdf"))
    app.router.add_get("/private", page("<html><body>private</body></html>"))
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


@pytest.mark.parametrize("mode", ["open", "list"])
@pytest.mark.asyncio
async def test_a_fresh_complete_crawl_passes_run_integrity(store: AsyncpgStore, tmp_path: Path, mode: str) -> None:
    """Ticket 430: redirects, 404s, non-HTML files and robots-blocked URLs do not stop a pass."""
    from crawler_cli.__main__ import _build_parser, _dispatch

    server = await _serve_fixture_site()
    run_id = f"integrity-{mode}"
    engine = CrawlEngine(
        CrawlConfig(
            max_concurrency=1,
            discover_sitemaps=False,
            follow_asset_links=True,
            destination_guard="off",
        ),
        store=store,
    )
    try:
        root = str(server.make_url("/"))
        if mode == "open":
            job = await engine.crawl_open([root], max_urls=100, run_id=run_id)
        else:
            paths = ("", "ok", "old", "gone", "gone-text", "report.pdf", "private")
            job = await engine.crawl_list([root + path for path in paths], run_id=run_id)
    finally:
        await engine.close()
        await server.close()
    assert job.blocked_count == 1

    assert store.pool is not None
    out = tmp_path / "audit.json"
    args = _build_parser().parse_args(
        ["technical-audit", "--postgres-dsn", store.dsn, "--crawl-run-id", run_id, "--out", str(out)]
    )
    await _dispatch(args)
    checks = json.loads(out.read_text(encoding="utf-8"))["checks"]
    integrity = next(check for check in checks if check["id"] == "audit-run-integrity")
    assert integrity["status"] == "pass", integrity["evidence"]
    assert "blocked by robots.txt and not fetched: 1" in integrity["interpretation"]


@pytest.mark.asyncio
async def test_technical_audit_counts_responses_by_what_was_served(store: AsyncpgStore) -> None:
    """Ticket 430: only HTML needs parsing; every final 5xx and 429 is an untested URL."""
    run_id = "served"
    base = "https://served.example"
    await store.create_crawl_run(run_id, seed_urls=[f"{base}/"], config_hash="served", config={})
    responses = [
        # path, status, headers
        ("unparsed", 200, {"content-type": "text/html; charset=utf-8"}),
        ("xhtml", 200, {"Content-Type": "application/xhtml+xml"}),
        ("untyped", 200, {"Content-Length": "12"}),
        ("empty", 200, {"Content-Length": "0"}),
        ("no-content", 204, {}),
        ("data.json", 200, {"Content-Type": "application/json"}),
        ("text", 404, {"Content-Type": "text/plain"}),
        ("e500", 500, {"Content-Type": "text/plain"}),
        ("e502", 502, {"Content-Type": "text/plain"}),
        ("e524", 524, {"Content-Type": "text/plain"}),
        ("e429", 429, {"Content-Type": "text/plain"}),
        ("e410", 410, {"Content-Type": "text/plain"}),
        # Valid answers without a content type are not HTML waiting to be parsed.
        ("bare404", 404, {"Content-Length": "9"}),
        ("bare410", 410, {}),
        ("bare401", 401, {}),
        ("bare403", 403, {}),
        # Nothing was served: the crawler keeps no earlier body to reuse.
        ("c304", 304, {}),
        ("c304html", 304, {"Content-Type": "text/html"}),
        ("c000", 0, {}),
        # An HTML label on an unanswered response leaves nothing to parse.
        ("busy-html", 503, {"Content-Type": "text/html"}),
    ]
    for path, status, headers in responses:
        await store.persist(
            CrawlResult(
                requested_url=f"{base}/{path}",
                final_url=f"{base}/{path}",
                status=status,
                headers=headers,
                content_type=None,
                fetch_backend="test",
                extracted=None,
                raw_html=None,
            )
        )
    await store.update_crawl_run_status(run_id, "complete")

    context = await CrawlReports(store, run_id=run_id).technical_audit_context()

    assert context["unparsed_html_count"] == 3  # unparsed, xhtml and untyped
    assert context["error_response_count"] == 8
    assert context["error_responses"] == [
        {"url": f"{base}/{path}", "status": status}
        for path, status in (
            ("busy-html", 503),
            ("c000", 0),
            ("c304", 304),
            ("c304html", 304),
            ("e429", 429),
            ("e500", 500),
            ("e502", 502),
            ("e524", 524),
        )
    ]
    assert context["refused_count"] == 2


@pytest.mark.asyncio
async def test_technical_audit_marks_legacy_snapshot_reports_unavailable(store: AsyncpgStore, tmp_path: Path) -> None:
    """Older run snapshots omit newer fields; audit coverage must degrade safely."""
    from crawler_cli.__main__ import _build_parser, _dispatch

    run_id = "legacy-technical-audit"
    url = "https://legacy-audit.example/"
    await store.create_crawl_run(run_id, seed_urls=[url], config_hash="legacy", config={})
    await store.persist(
        CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="test",
            extracted=None,
            raw_html="<html><body>legacy snapshot</body></html>",
        )
    )
    await store.update_crawl_run_status(run_id, "complete")
    assert store.pool is not None
    out = tmp_path / "legacy-technical-audit.json"
    args = _build_parser().parse_args(
        ["technical-audit", "--postgres-dsn", store.dsn, "--crawl-run-id", run_id, "--out", str(out)]
    )
    try:
        async with store.pool.acquire() as conn:
            await conn.execute("ALTER TABLE page_run_snapshots DROP COLUMN content_extracted")
        reports = CrawlReports(store, run_id=run_id)
        history = await reports.current_site_join_inventory()
        assert len(history) == 1
        assert history[0]["content_extracted"] is None

        # Drop every other column a migration added after the table first shipped.
        async with store.pool.acquire() as conn:
            await conn.execute(
                "ALTER TABLE page_run_snapshots "
                + ", ".join(
                    f"DROP COLUMN {column}" for column in SNAPSHOT_OPTIONAL_COLUMNS if column != "content_extracted"
                )
            )
        assert await _dispatch(args) == 0
        payload = json.loads(out.read_text())
        assert not any(payload["run_context"]["schema_capabilities"][column] for column in SNAPSHOT_OPTIONAL_COLUMNS)
        checks = {check["id"]: check for check in payload["checks"]}
        for check_id in (
            "orphan-candidates",
            "internal-link-targets",
            "internal-authority",
            "image-markup",
            "metadata-duplicates-aliases",
            "hreflang-html-http",
            "performance-distribution",
        ):
            assert checks[check_id]["status"] in {"partial", "unavailable"}, check_id
    finally:
        # Restore the shared integration schema even when an assertion fails.
        await store.initialize()


@pytest.mark.asyncio
async def test_heading_link_regex_behaves_the_same_in_postgres(store: AsyncpgStore) -> None:
    """HEADING_LINK_XPATH_PATTERN is used as a PostgreSQL ~* regex and a Python re (ticket 421)."""
    import re

    xpaths = [
        "/html/body/h2/a",
        "/html/body/div[2]/h3[4]/span/a",
        "/HTML/BODY/H2/A",
        "/[document]/html/body/h3",
        "/html/body/h1/a",
        "/html/body/h4/a",
        "/html/body/h23/a",
        "/html/body/div/a/h3",
        "/html/body/p/a",
    ]
    assert store.pool is not None
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT x, x ~* $2 AS matched FROM unnest($1::TEXT[]) AS x", xpaths, HEADING_LINK_XPATH_PATTERN
        )
    postgres = {row["x"]: row["matched"] for row in rows}
    python = {x: re.search(HEADING_LINK_XPATH_PATTERN, x, re.IGNORECASE) is not None for x in xpaths}
    assert postgres == python
    assert [x for x in xpaths if python[x]] == xpaths[:4] + ["/html/body/div/a/h3"]


@pytest.mark.asyncio
async def test_q39_counts_links_inside_and_wrapping_a_heading(store: AsyncpgStore, tmp_path: Path) -> None:
    """Both heading-link shapes reach the Q39 population and its failure filter (ticket 421)."""
    from crawler_cli.__main__ import _build_parser, _dispatch
    from crawler_cli.technical_audit_questions import answer_questions, load_question_registry

    run_id = "heading-links"
    site = "https://headings.example"
    source = f"{site}/blog"
    # links_json keeps the card's image link for /card; the heading-wrapping
    # anchor to the same target exists only in the stored HTML.
    html = (
        "<html><head><title>Blog</title></head><body>"
        '<h2><a href="/inside">Inside</a></h2>'
        '<div><a href="/card"><img src="c.png" alt="Card"></a><a href="/card"><h3>Card</h3></a></div>'
        '<a href="/plain">Plain</a>'
        "</body></html>"
    )

    def page(url: str, status: int, body: str) -> CrawlResult:
        return CrawlResult(
            requested_url=url,
            final_url=url,
            status=status,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="test",
            extracted=extract_page_data(body, url, {}),
            raw_html=body,
            discovered_links=extract_links(body, url),
        )

    await store.create_crawl_run(run_id, seed_urls=[source], config_hash="headings", config={})
    await store.persist(page(source, 200, html))
    await store.persist(page(f"{site}/inside", 200, "<html><head><title>Inside</title></head><body>i</body></html>"))
    await store.persist(page(f"{site}/card", 404, "<html><head><title>Gone</title></head><body>g</body></html>"))
    await store.update_crawl_run_status(run_id, "complete")

    reports = CrawlReports(store, run_id=run_id)
    population = await reports.heading_link_population(has_links_json=True)
    assert population == {"heading_link_count": 2, "heading_link_tested_count": 2, "heading_link_wrapping_count": 1}

    out = tmp_path / "headings-audit.json"
    args = _build_parser().parse_args(
        ["technical-audit", "--postgres-dsn", store.dsn, "--crawl-run-id", run_id, "--out", str(out)]
    )
    assert await _dispatch(args) == 0
    audit = json.loads(out.read_text())
    assert audit["run_context"]["heading_link_count"] == 2
    q39 = next(answer for answer in answer_questions(audit, load_question_registry(), None) if answer["id"] == "Q39")
    assert (q39["answer"], q39["affected_count"], q39["denominator"]) == ("Yes", 1, 2)
    assert q39["rows"][0]["target_url"] == f"{site}/card"


@pytest.mark.asyncio
async def test_initialize_does_not_add_legacy_run_to_run_scoped_database(store: AsyncpgStore) -> None:
    """A later crawl setup must not mirror the first real run into ``legacy``."""
    url = "https://run-scoped.example/"
    result = CrawlResult(
        requested_url=url,
        final_url=url,
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="test",
        extracted=None,
        raw_html="<html><body>first run</body></html>",
    )
    await store.create_crawl_run("real-run-one", seed_urls=[url], config_hash="one", config={})
    await store.persist(result)

    # This is what a second CLI/GUI crawl does before it creates its own run.
    await store.initialize()
    assert await store.resolve_reporting_run_id() == "real-run-one"

    await store.create_crawl_run("real-run-two", seed_urls=[url], config_hash="two", config={})
    await store.persist(result)
    await store.initialize()

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        runs = await conn.fetch("SELECT run_id FROM crawl_runs ORDER BY run_id")
        legacy_snapshots = await conn.fetchval("SELECT COUNT(*) FROM page_run_snapshots WHERE run_id = 'legacy'")
    assert [row["run_id"] for row in runs] == ["real-run-one", "real-run-two"]
    assert legacy_snapshots == 0


@pytest.mark.asyncio
async def test_initialize_backfills_a_pre_snapshot_database_once(dsn: str) -> None:
    """A genuine pre-095 current-state database still receives its legacy run."""
    await _drop_all_crawl_tables(dsn)
    source = AsyncpgStore(dsn)
    await source.initialize()
    url = "https://pre-snapshot.example/"
    await source.create_crawl_run("temporary-run", seed_urls=[url], config_hash="old", config={})
    await source.persist(
        CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="test",
            # A pre-095 current-state database contained extracted page rows;
            # use one so this fixture exercises the legacy snapshot query
            # rather than only a metadata-only fetch.
            extracted=ExtractedContent(
                title="Pre-snapshot state",
                meta_description=None,
                meta_robots=RobotsDirectives(),
                x_robots_tag=RobotsDirectives(),
                canonical=None,
                x_canonical=None,
                hreflang_links=[],
                html_lang="en",
                headings={"h1": ["Pre-snapshot state"], "h2": []},
                text="pre-snapshot state",
                word_count=2,
                metadata={},
            ),
            raw_html="<html><body>pre-snapshot state</body></html>",
        )
    )
    assert source.pool is not None
    async with source.pool.acquire() as conn:
        # Keep the old mutable tables but remove all run-aware structures, as
        # they would be on a database created before ticket 095.
        await conn.execute("TRUNCATE TABLE crawl_runs CASCADE")
        await conn.execute("DROP TABLE page_run_snapshots")
    await source.close()

    upgraded = AsyncpgStore(dsn)
    await upgraded.initialize()
    try:
        assert await upgraded.resolve_reporting_run_id() == "legacy"
        assert upgraded.pool is not None
        async with upgraded.pool.acquire() as conn:
            first_count = await conn.fetchval("SELECT COUNT(*) FROM page_run_snapshots WHERE run_id = 'legacy'")
        await upgraded.initialize()
        async with upgraded.pool.acquire() as conn:
            second_count = await conn.fetchval("SELECT COUNT(*) FROM page_run_snapshots WHERE run_id = 'legacy'")
        assert first_count == 1
        assert second_count == first_count
    finally:
        await upgraded.truncate_crawl_tables()
        await upgraded.close()


@pytest.mark.asyncio
async def test_initialize_migrates_legacy_frontier_to_run_scoped_unique(dsn: str) -> None:
    legacy_url = "https://legacy.example/"
    conn = await asyncpg.connect(dsn)
    try:
        table_list = ", ".join(CRAWL_TABLES)
        await conn.execute(f"DROP TABLE IF EXISTS {table_list} CASCADE")
        await conn.execute(SCHEMA_STATEMENTS[0])
        url_id = await conn.fetchval(
            """
            INSERT INTO urls (url, kind, classification, first_seen, last_seen)
            VALUES ($1, 'html', 'internal', 1, 1)
            RETURNING id
            """,
            legacy_url,
        )
        await conn.execute(
            """
            CREATE TABLE frontier (
                id SERIAL PRIMARY KEY,
                url_id INTEGER NOT NULL UNIQUE REFERENCES urls(id),
                depth INTEGER NOT NULL,
                parent_id INTEGER REFERENCES urls(id),
                status TEXT NOT NULL CHECK (status IN ('queued','pending','done')),
                enqueued_at INTEGER,
                updated_at INTEGER,
                priority_score DOUBLE PRECISION DEFAULT 0.0,
                sitemap_priority DOUBLE PRECISION DEFAULT 0.5,
                inlinks_count INTEGER DEFAULT 0,
                content_type_score DOUBLE PRECISION DEFAULT 1.0,
                reset_count INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                retry_at INTEGER DEFAULT 0
            )
            """
        )
        await conn.execute(
            """
            INSERT INTO frontier (url_id, depth, status, enqueued_at, updated_at)
            VALUES ($1, 0, 'done', 1, 1)
            """,
            int(url_id),
        )
    finally:
        await conn.close()

    store = AsyncpgStore(dsn)
    await store.initialize()
    try:
        assert await store.frontier_stats(run_id="legacy") == (0, 0, 1)
        await store.create_crawl_run(
            "pg-post-migration-run",
            seed_urls=[legacy_url],
            config_hash="post-migration",
            config={"seed_urls": [legacy_url]},
        )
        assert await store.enqueue_frontier([(legacy_url, 0, None)], run_id="pg-post-migration-run") == 1
        assert await store.frontier_stats(run_id="legacy") == (0, 0, 1)
        assert await store.frontier_stats(run_id="pg-post-migration-run") == (1, 0, 0)
    finally:
        await store.truncate_crawl_tables()
        await store.close()


@pytest.mark.asyncio
async def test_frontier_round_trip(store: AsyncpgStore) -> None:
    inserted = await store.enqueue_frontier(
        [("https://example.com/a", 0, None), ("https://example.com/b", 1, "https://example.com/a")],
        source="seed",
    )
    assert inserted == 2

    batch = await store.frontier_next_batch(10)
    assert len(batch) == 2
    urls = {item[0] for item in batch}
    assert "https://example.com/a" in urls
    assert "https://example.com/b" in urls

    await store.frontier_mark_done(["https://example.com/a", "https://example.com/b"])
    queued, pending, done = await store.frontier_stats()
    assert done == 2
    assert queued == 0
    assert pending == 0


@pytest.mark.asyncio
async def test_frontier_run_scope_allows_unrelated_new_seed(store: AsyncpgStore) -> None:
    await store.create_crawl_run(
        "pg-old-run",
        seed_urls=["https://old.example/"],
        config_hash="old",
        config={"seed_urls": ["https://old.example/"]},
    )
    await store.enqueue_frontier([("https://old.example/", 0, None)], run_id="pg-old-run")
    await store.frontier_mark_done(["https://old.example/"], run_id="pg-old-run")

    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, default_open_crawl_limit=1, discover_sitemaps=False, respect_robots_txt=False),
        store=store,
    )
    engine.backend = FakeBackend({"https://new.example/": "<html><body>new</body></html>"})
    job = await engine.crawl_open(["https://new.example/"], max_urls=1, run_id="pg-new-run")

    assert job.run_id == "pg-new-run"
    assert [result.final_url for result in job.results] == ["https://new.example/"]
    assert await store.frontier_stats(run_id="pg-old-run") == (0, 0, 1)
    assert await store.frontier_stats(run_id="pg-new-run") == (0, 0, 1)


@pytest.mark.asyncio
async def test_open_crawl_postgres_valid_resume_selected_run(store: AsyncpgStore) -> None:
    pages = {
        "https://resume.example/a": "<html><body>a</body></html>",
        "https://resume.example/b": "<html><body>b</body></html>",
    }
    config = CrawlConfig(
        max_concurrency=1,
        default_open_crawl_limit=1,
        discover_sitemaps=False,
        respect_robots_txt=False,
    )
    first = CrawlEngine(config, store=store)
    first.backend = FakeBackend(pages)

    first_job = await first.crawl_open(list(pages), max_urls=1, run_id="pg-resume-run")

    assert first_job.run_id == "pg-resume-run"
    assert len(first_job.results) == 1
    assert await store.frontier_stats(run_id="pg-resume-run") == (1, 0, 1)

    second = CrawlEngine(config, store=store)
    second.backend = FakeBackend(pages)
    second_job = await second.crawl_open(list(pages), max_urls=2, run_id="pg-resume-run", resume=True)

    assert second_job.run_id == "pg-resume-run"
    assert len(second_job.results) == 1
    assert await store.frontier_stats(run_id="pg-resume-run") == (0, 0, 2)


@pytest.mark.asyncio
async def test_frontier_same_url_can_be_claimed_in_distinct_runs(store: AsyncpgStore) -> None:
    url = "https://same.example/"
    await store.create_crawl_run("pg-run-a", seed_urls=[url], config_hash="a", config={"seed_urls": [url]})
    await store.create_crawl_run("pg-run-b", seed_urls=[url], config_hash="b", config={"seed_urls": [url]})
    assert await store.enqueue_frontier([(url, 0, None)], run_id="pg-run-a") == 1
    assert await store.enqueue_frontier([(url, 0, None)], run_id="pg-run-b") == 1

    assert await store.frontier_next_batch(1, run_id="pg-run-a") == [(url, 0, None, 0)]
    assert await store.frontier_stats(run_id="pg-run-a") == (0, 1, 0)
    assert await store.frontier_stats(run_id="pg-run-b") == (1, 0, 0)

    await store.frontier_reset_all_pending_to_queued(run_id="pg-run-a")

    assert await store.frontier_stats(run_id="pg-run-a") == (1, 0, 0)
    assert await store.frontier_next_batch(1, run_id="pg-run-b") == [(url, 0, None, 0)]
    assert await store.frontier_stats(run_id="pg-run-a") == (1, 0, 0)
    assert await store.frontier_stats(run_id="pg-run-b") == (0, 1, 0)


@pytest.mark.asyncio
async def test_persist_crawl_result_basic(store: AsyncpgStore) -> None:
    result = CrawlResult(
        requested_url="https://example.com/",
        final_url="https://example.com/",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=None,
        raw_html="<html><title>Test</title></html>",
    )
    await store.persist(result)


@pytest.mark.asyncio
async def test_javascript_url_candidates_persist_and_report_by_run(store: AsyncpgStore) -> None:
    source_url = "https://example.com/source"
    result = CrawlResult(
        requested_url=source_url,
        final_url=source_url,
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="Source",
            meta_description=None,
            meta_robots=RobotsDirectives(),
            x_robots_tag=RobotsDirectives(),
            canonical=None,
            x_canonical=None,
            hreflang_links=[],
            html_lang="en",
            headings={"h1": ["Source"], "h2": []},
            text="source",
            word_count=1,
            metadata={},
        ),
        raw_html="<html><title>Source</title></html>",
        javascript_url_candidates=[
            JavaScriptUrlCandidate(
                url="https://example.com/hidden",
                source_kind="external_script",
                script_source="https://example.com/app.js",
                script_index=None,
                literal_kind="root_relative",
                classification="page",
                follow_eligible=True,
                occurrence_count=2,
            )
        ],
        css_url_candidates=[
            CssUrlCandidate(
                url="https://example.com/image.webp",
                source_kind="external_stylesheet",
                stylesheet_source="https://example.com/app.css",
                style_index=None,
                token_kind="url",
                classification="asset",
                follow_eligible=False,
            )
        ],
        render_url_candidates=[
            RenderUrlCandidate(
                url="https://example.com/api/data",
                source_kind="render_network",
                classification="api",
                follow_eligible=False,
                resource_type="fetch",
                outcome="finished",
                status=200,
            )
        ],
        render_discovery_attempted=True,
        render_discovery_complete=False,
        render_discovery_skip_reason="render_settle_timeout",
    )
    await store.persist(result)

    rows = await CrawlReports(store).javascript_url_candidates()
    css_rows = await CrawlReports(store).css_url_candidates()
    render_rows = await CrawlReports(store).render_url_candidates()
    render_attempt_rows = await CrawlReports(store).render_attempts()

    assert rows == [
        {
            "source_url": source_url,
            "candidate_url": "https://example.com/hidden",
            "source_kind": "external_script",
            "script_source": "https://example.com/app.js",
            "script_index": None,
            "literal_kind": "root_relative",
            "classification": "page",
            "follow_eligible": True,
            "occurrence_count": 2,
            "confidence": "low",
            "confidence_weight": 0.15,
            "resolution_base": "document",
        }
    ]
    assert css_rows == [
        {
            "source_url": source_url,
            "candidate_url": "https://example.com/image.webp",
            "source_kind": "external_stylesheet",
            "stylesheet_source": "https://example.com/app.css",
            "style_index": None,
            "token_kind": "url",
            "classification": "asset",
            "follow_eligible": False,
            "occurrence_count": 1,
            "confidence": "high",
            "confidence_weight": 0.6,
            "resolution_base": "asset",
        }
    ]
    assert render_rows == [
        {
            "source_url": source_url,
            "candidate_url": "https://example.com/api/data",
            "source_kind": "render_network",
            "classification": "api",
            "follow_eligible": False,
            "resource_type": "fetch",
            "method": "GET",
            "outcome": "finished",
            "status": 200,
            "occurrence_count": 1,
            "confidence": "high",
        }
    ]
    assert render_attempt_rows == [
        {
            "url": source_url,
            "render_discovery_attempted": True,
            "render_discovery_complete": False,
            "render_discovery_skip_reason": "render_settle_timeout",
        }
    ]


@pytest.mark.asyncio
async def test_record_sources_bulk_deduplicates(store: AsyncpgStore) -> None:
    pairs = [
        ("https://example.com/p1", "sitemap_a.xml"),
        ("https://example.com/p2", "sitemap_a.xml"),
        ("https://example.com/p1", "sitemap_a.xml"),  # duplicate
    ]
    await store.record_sources_bulk(pairs, source="sitemap")
    urls = await store.urls_with_source("sitemap")
    assert "https://example.com/p1" in urls
    assert "https://example.com/p2" in urls


@pytest.mark.asyncio
async def test_source_evidence_is_scoped_to_the_active_run(store: AsyncpgStore) -> None:
    url = "https://example.com/landing"
    await store.create_crawl_run("source-run-a", seed_urls=[url], config_hash="a", config={})
    await store.record_sources_bulk([(url, "https://referrer.example/a")], source="backlink")
    await store.create_crawl_run("source-run-b", seed_urls=[url], config_hash="b", config={})
    await store.record_sources_bulk([(url, "https://referrer.example/b")], source="backlink")

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT rus.run_id, rus.detail
            FROM run_url_sources rus
            JOIN urls u ON u.id = rus.url_id
            WHERE u.url = $1 AND rus.source = 'backlink'
            ORDER BY rus.run_id
            """,
            url,
        )
    assert [(row["run_id"], row["detail"]) for row in rows] == [
        ("source-run-a", "https://referrer.example/a"),
        ("source-run-b", "https://referrer.example/b"),
    ]


@pytest.mark.asyncio
async def test_web_vitals_round_trip(store: AsyncpgStore) -> None:
    """CWV columns persist and read back via the worst_cwv_pages report (ticket 046)."""
    from crawler_cli.reports import CrawlReports

    result = CrawlResult(
        requested_url="https://example.com/slow",
        final_url="https://example.com/slow",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="playwright",
        extracted=None,
        raw_html="<html></html>",
        lcp_ms=2500.0,
        cls=0.12,
        inp_ms=190.0,
    )
    await store.persist(result)

    rows = await CrawlReports(store).worst_cwv_pages(limit=10)
    by_url = {r["url"]: r for r in rows}
    assert "https://example.com/slow" in by_url
    assert by_url["https://example.com/slow"]["lcp_ms"] == 2500.0
    assert by_url["https://example.com/slow"]["cls"] == 0.12
    assert by_url["https://example.com/slow"]["inp_ms"] == 190.0


@pytest.mark.asyncio
async def test_json_ld_compatibility_persistence_and_run_scoped_report(store: AsyncpgStore) -> None:
    url = "https://example.com/schema"
    html = """
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"Thing","name":"A &amp;amp; B"}
    </script>
    """
    await store.persist(
        CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="aiohttp",
            extracted=extract_page_data(html, url, {}),
            raw_html=html,
        )
    )

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT sd.parser_mode, sd.compatibility_diagnostics
            FROM schema_data sd
            JOIN urls u ON u.id = sd.url_id
            WHERE u.url = $1
            """,
            url,
        )
    assert row is not None
    assert row["parser_mode"] == "google-single-html-unescape-v1"
    assert json.loads(row["compatibility_diagnostics"])[0]["code"] == "jsonld_possible_double_escape"

    report_rows = await CrawlReports(store).schema_compatibility()
    assert len(report_rows) == 1
    assert report_rows[0]["url"] == url
    assert report_rows[0]["diagnostic_code"] == "jsonld_possible_double_escape"
    assert report_rows[0]["json_pointer"] == "/name"
    assert report_rows[0]["is_valid"] is True


@pytest.mark.asyncio
async def test_intent_signature_backfill_round_trip(store: AsyncpgStore) -> None:
    """backfill_intent_signatures persists signatures and re-runs write zero (ticket 076)."""
    from crawler_cli.intent_signature import backfill_intent_signatures

    body = "<article><p>" + ("Real widget content here. " * 40) + "</p></article>"
    result = CrawlResult(
        requested_url="https://sig.example/a",
        final_url="https://sig.example/a",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="Alpha Widgets | Sig Example",
            meta_description="Best widgets around",
            meta_robots=RobotsDirectives(),
            x_robots_tag=RobotsDirectives(),
            canonical=None,
            x_canonical=None,
            hreflang_links=[],
            html_lang="en",
            headings={"h1": ["Alpha Widgets"], "h2": []},
            text="Alpha Widgets body",
            word_count=200,
            metadata={},
        ),
        raw_html=f"<html><head><title>Alpha Widgets | Sig Example</title></head><body>{body}</body></html>",
    )
    await store.persist(result)

    first = await backfill_intent_signatures(store)
    assert first.processed == 1
    assert first.updated == 1

    hashes = await store.existing_signature_hashes()
    assert len(hashes) == 1

    # Re-run on unchanged crawl rewrites zero hashes (ticket-114 zero-re-embed).
    second = await backfill_intent_signatures(store)
    assert second.updated == 0
    assert second.unchanged == 1


@pytest.mark.asyncio
async def test_signature_embedding_hash_gating_round_trip(store: AsyncpgStore) -> None:
    """Local signature embedding gates on signature_hash+model via the real DB join (ticket 077)."""
    from crawler_cli.intent_signature import backfill_intent_signatures
    from crawler_cli.embeddings import generate_signature_embeddings_for_store

    body = "<article><p>" + ("Widget review copy here. " * 40) + "</p></article>"
    result = CrawlResult(
        requested_url="https://emb.example/a",
        final_url="https://emb.example/a",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="Widgets",
            meta_description="md",
            meta_robots=RobotsDirectives(),
            x_robots_tag=RobotsDirectives(),
            canonical=None,
            x_canonical=None,
            hreflang_links=[],
            html_lang="en",
            headings={"h1": ["Widgets"], "h2": []},
            text="body",
            word_count=200,
            metadata={},
        ),
        raw_html=f"<html><head><title>Widgets</title></head><body>{body}</body></html>",
    )
    await store.persist(result)
    await backfill_intent_signatures(store)

    def fake_encoder(texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    first = await generate_signature_embeddings_for_store(store, model="local-test", encoder=fake_encoder)
    assert first.processed == 1

    # Vector stored with signature_hash + dim.
    assert await store.embedding_models() == ["local-test"]

    # Unchanged crawl -> zero re-embeds (hash gating through the DB join).
    second = await generate_signature_embeddings_for_store(store, model="local-test", encoder=fake_encoder)
    assert second.processed == 0
    assert second.skipped == 1


@pytest.mark.asyncio
async def test_hreflang_identity_round_trip(store: AsyncpgStore) -> None:
    """build_and_store_identity groups crawler-captured hreflang edges (ticket 078)."""
    from crawler_cli.hreflang_groups import build_and_store_identity

    def _page(url: str, alt: str, alt_code: str, lang: str) -> CrawlResult:
        return CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="aiohttp",
            extracted=ExtractedContent(
                title="t",
                meta_description="m",
                meta_robots=RobotsDirectives(),
                x_robots_tag=RobotsDirectives(),
                canonical=None,
                x_canonical=None,
                hreflang_links=[HreflangLink(hreflang=alt_code, href=alt, source="html_head")],
                html_lang=lang,
                headings={"h1": ["h"], "h2": []},
                text="body",
                word_count=120,
                metadata={},
            ),
            raw_html="<html></html>",
        )

    await store.persist(_page("https://hf.example/en", "https://hf.example/fr", "fr", "en"))
    await store.persist(_page("https://hf.example/fr", "https://hf.example/en", "en", "fr"))

    result = await build_and_store_identity(store)
    assert result.groups == 1
    summary = await store.hreflang_group_summary()
    assert summary["groups"] == 1
    assert summary["grouped_urls"] >= 2


@pytest.mark.asyncio
async def test_full_intent_overlap_pipeline(store: AsyncpgStore, tmp_path) -> None:
    """crawl -> signatures -> (fake) embeddings -> groups -> intent-overlap end to end (ticket 079)."""
    from crawler_cli.intent_signature import backfill_intent_signatures
    from crawler_cli.embeddings import generate_signature_embeddings_for_store
    from crawler_cli.hreflang_groups import build_and_store_identity
    from crawler_cli.intent_overlap import run_intent_overlap

    def _page(url: str, title: str, body_word: str) -> CrawlResult:
        body = "<article><p>" + (f"{body_word} content here. " * 40) + "</p></article>"
        return CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="aiohttp",
            extracted=ExtractedContent(
                title=title,
                meta_description="m",
                meta_robots=RobotsDirectives(),
                x_robots_tag=RobotsDirectives(),
                canonical=None,
                x_canonical=None,
                hreflang_links=[],
                html_lang="en",
                headings={"h1": [title], "h2": []},
                text="b",
                word_count=200,
                metadata={},
            ),
            raw_html=f"<html><head><title>{title}</title></head><body>{body}</body></html>",
        )

    await store.persist(_page("https://io.example/a", "Alpha", "widget"))
    await store.persist(_page("https://io.example/b", "Beta", "widget"))
    await store.persist(_page("https://io.example/c", "Gamma", "sailboat"))
    await backfill_intent_signatures(store)
    await build_and_store_identity(store)

    # Deterministic fake vectors: a/b identical, c orthogonal.
    vectors = {
        "https://io.example/a": [1.0, 0.0, 0.0],
        "https://io.example/b": [1.0, 0.0, 0.0],
        "https://io.example/c": [0.0, 1.0, 0.0],
    }

    # Encode with url-aware vectors by embedding one page at a time.
    for url, vec in vectors.items():
        await generate_signature_embeddings_for_store(
            store, model="local-test", encoder=lambda texts, v=vec: [v for _ in texts], urls=[url]
        )

    run = await run_intent_overlap(store, out_dir=str(tmp_path), lang_split=False, run_args={"threshold": 0.85})
    # a and b are duplicates; c is alone.
    assert run.result.summary["duplicate_pages"] == 2
    assert run.result.summary["overlap_pairs"] == 1
    assert (tmp_path / "pages.csv").exists()
    assert (tmp_path / "run_manifest.json").exists()
    with open(tmp_path / "pages.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows
    assert {"main_text_words", "main_text_chars", "signature_words", "signature_chars"} <= set(rows[0])
    assert any(int(row["main_text_words"]) > 0 for row in rows if row["main_text_words"])
    assert any(int(row["signature_chars"]) > 0 for row in rows if row["signature_chars"])


@pytest.mark.asyncio
async def test_urls_fetched_since_staleness(store: AsyncpgStore) -> None:
    """urls_fetched_since returns only successfully-fetched URLs within the window (ticket 080)."""
    import time

    result = CrawlResult(
        requested_url="https://fresh.example/p",
        final_url="https://fresh.example/p",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=None,
        raw_html="<html></html>",
    )
    await store.persist(result)
    now = int(time.time())

    # Recent cutoff -> the freshly-persisted 200 page is "fresh".
    fresh = await store.urls_fetched_since(["https://fresh.example/p", "https://never.example/x"], now - 86400)
    assert fresh == {"https://fresh.example/p"}

    # Cutoff in the future -> nothing counts as fresh.
    none_fresh = await store.urls_fetched_since(["https://fresh.example/p"], now + 86400)
    assert none_fresh == set()


@pytest.mark.asyncio
async def test_truncate_only_touches_crawl_tables(store: AsyncpgStore) -> None:
    """truncate_crawl_tables must not drop tables that don't belong to it."""
    await store.enqueue_frontier([("https://example.com/", 0, None)], source="seed")
    await store.truncate_crawl_tables()
    queued, pending, done = await store.frontier_stats()
    assert queued == 0 and pending == 0 and done == 0


@pytest.mark.asyncio
async def test_persist_recrawl_replaces_page_scoped_facts(store: AsyncpgStore) -> None:
    first = CrawlResult(
        requested_url="https://example.com/page",
        final_url="https://example.com/page",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="First",
            meta_description="First description",
            meta_robots=RobotsDirectives(raw=["index", "follow"]),
            x_robots_tag=RobotsDirectives(raw=["max-snippet:50"]),
            canonical="https://example.com/first-canonical",
            x_canonical="https://example.com/first-header-canonical",
            hreflang_links=[
                HreflangLink("en-gb", "https://example.com/uk", "html_head"),
                HreflangLink("en-us", "https://example.com/us", "http_header"),
            ],
            html_lang="en",
            headings={"h1": ["First H1"], "h2": ["First H2"]},
            text="first page",
            word_count=2,
            metadata={},
            schema_data=[
                {
                    "type": "Article",
                    "format": "json-ld",
                    "raw_data": '{"@type":"Article","headline":"First"}',
                    "parsed_data": {"@type": "Article", "headline": "First"},
                    "position": 0,
                    "is_valid": True,
                    "validation_errors": [],
                    "severity": "info",
                }
            ],
        ),
        raw_html="<html><head><title>First</title></head><body>first</body></html>",
        discovered_links=[
            DiscoveredLink(
                href="https://example.com/linked-a",
                anchor_text="Link A",
                xpath="/html/body/a[1]",
                is_image=False,
            )
        ],
        detected_analytics=AnalyticsDetectionResult(
            hits=[
                AnalyticsHit(
                    vendor="gtm",
                    category="tag_manager",
                    identifier="GTM-ONE",
                    evidence_type="script_src",
                    evidence_snippet="googletagmanager one",
                    confidence=1.0,
                )
            ]
        ),
    )
    second = CrawlResult(
        requested_url="https://example.com/page",
        final_url="https://example.com/page",
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="Second",
            meta_description="Second description",
            meta_robots=RobotsDirectives(raw=["noindex"]),
            x_robots_tag=RobotsDirectives(raw=[]),
            canonical="https://example.com/second-canonical",
            x_canonical=None,
            hreflang_links=[
                HreflangLink("fr-fr", "https://example.com/fr", "html_head"),
            ],
            html_lang="fr",
            headings={"h1": ["Second H1"], "h2": []},
            text="second page",
            word_count=2,
            metadata={},
            schema_data=[],
        ),
        raw_html="<html><head><title>Second</title></head><body>second</body></html>",
        discovered_links=[
            DiscoveredLink(
                href="https://example.com/linked-b",
                anchor_text="Link B",
                xpath="/html/body/a[2]",
                is_image=False,
            )
        ],
        detected_analytics=AnalyticsDetectionResult(
            hits=[
                AnalyticsHit(
                    vendor="ga4",
                    category="analytics",
                    identifier="G-SECOND",
                    evidence_type="script_src",
                    evidence_snippet="googletagmanager second",
                    confidence=1.0,
                )
            ]
        ),
    )

    await store.persist(first)
    await store.persist(second)

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        counts = {
            "robots_directives": await conn.fetchval(
                """
                SELECT COUNT(*) FROM robots_directives rd
                JOIN urls u ON u.id = rd.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "canonical_urls": await conn.fetchval(
                """
                SELECT COUNT(*) FROM canonical_urls cu
                JOIN urls u ON u.id = cu.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "hreflang_html_head": await conn.fetchval(
                """
                SELECT COUNT(*) FROM hreflang_html_head hh
                JOIN urls u ON u.id = hh.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "hreflang_http_header": await conn.fetchval(
                """
                SELECT COUNT(*) FROM hreflang_http_header hh
                JOIN urls u ON u.id = hh.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "schema_data": await conn.fetchval(
                """
                SELECT COUNT(*) FROM schema_data sd
                JOIN urls u ON u.id = sd.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "page_schema_references": await conn.fetchval(
                """
                SELECT COUNT(*) FROM page_schema_references psr
                JOIN urls u ON u.id = psr.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "internal_links": await conn.fetchval(
                """
                SELECT COUNT(*) FROM internal_links il
                JOIN urls u ON u.id = il.source_url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
            "page_analytics_hits": await conn.fetchval(
                """
                SELECT COUNT(*) FROM page_analytics_hits pah
                JOIN pages p ON p.id = pah.page_id
                JOIN urls u ON u.id = p.url_id
                WHERE u.url = $1
                """,
                "https://example.com/page",
            ),
        }
        canonical_target = await conn.fetchval(
            """
            SELECT target.url
            FROM canonical_urls cu
            JOIN urls source ON source.id = cu.url_id
            JOIN urls target ON target.id = cu.canonical_url_id
            WHERE source.url = $1 AND cu.source = 'html_head'
            """,
            "https://example.com/page",
        )
        analytics_vendor = await conn.fetchval(
            """
            SELECT av.vendor
            FROM page_analytics_hits pah
            JOIN analytics_vendors av ON av.id = pah.vendor_id
            JOIN pages p ON p.id = pah.page_id
            JOIN urls u ON u.id = p.url_id
            WHERE u.url = $1
            """,
            "https://example.com/page",
        )

    assert counts == {
        "robots_directives": 1,
        "canonical_urls": 1,
        "hreflang_html_head": 1,
        "hreflang_http_header": 0,
        "schema_data": 0,
        "page_schema_references": 0,
        "internal_links": 1,
        "page_analytics_hits": 1,
    }
    assert canonical_target == "https://example.com/second-canonical"
    assert analytics_vendor == "ga4"


def _amp_page(url: str, *, amphtml: str | None = None, canonical: str | None = None) -> CrawlResult:
    return CrawlResult(
        requested_url=url,
        final_url=url,
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="t",
            meta_description="m",
            meta_robots=RobotsDirectives(),
            x_robots_tag=RobotsDirectives(),
            canonical=canonical,
            x_canonical=None,
            amphtml=amphtml,
            hreflang_links=[],
            html_lang="en",
            headings={"h1": ["t"], "h2": []},
            text="b",
            word_count=10,
            metadata={},
        ),
        raw_html="<html><head><title>t</title></head><body>b</body></html>",
    )


@pytest.mark.asyncio
async def test_amphtml_edge_persisted(store: AsyncpgStore) -> None:
    """A <link rel=amphtml> edge lands in the amphtml_urls table (ticket 103)."""
    await store.persist(_amp_page("https://amp.example/foo", amphtml="https://amp.example/foo/amp"))
    assert store.pool is not None
    async with store.pool.acquire() as conn:
        target = await conn.fetchval(
            """
            SELECT t.url
            FROM amphtml_urls au
            JOIN urls s ON s.id = au.url_id
            JOIN urls t ON t.id = au.amphtml_url_id
            WHERE s.url = $1 AND au.source = 'html_head'
            """,
            "https://amp.example/foo",
        )
    assert target == "https://amp.example/foo/amp"


@pytest.mark.asyncio
async def test_classify_amp_variants_marks_variant_kind_and_hygiene(store: AsyncpgStore) -> None:
    """classify_amp_variants classifies via positive evidence paths and records
    the canonical-hygiene rows (tickets 103 / 108)."""
    # Base page declaring an amphtml edge to an otherwise unshaped target.
    await store.persist(_amp_page("https://amp.example/base", amphtml="https://amp.example/base/amp"))
    # AMP page confirmed by canonical-to-base (base also crawled).
    await store.persist(_amp_page("https://amp.example/base/amp", canonical="https://amp.example/base"))
    # AMP page confirmed by signature-hash match but with NO canonical -> hygiene.
    await store.persist(_amp_page("https://amp.example/blog"))
    await store.persist(_amp_page("https://amp.example/blog/amp"))
    # Literal /amp with crawled base but no amphtml/canonical/signature evidence.
    await store.persist(_amp_page("https://amp.example/ordinary"))
    await store.persist(_amp_page("https://amp.example/ordinary/amp"))
    # A decoy: slug ends in "amp" but is a real page -> must NOT be classified.
    await store.persist(_amp_page("https://amp.example/revamp"))

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        id_rows = await conn.fetch(
            "SELECT id, url FROM urls WHERE url = ANY($1::text[])",
            [
                "https://amp.example/blog",
                "https://amp.example/blog/amp",
            ],
        )
    ids = {r["url"]: int(r["id"]) for r in id_rows}
    await store.store_intent_signatures_bulk(
        [
            {
                "url_id": ids["https://amp.example/blog"],
                "main_text": "blog body",
                "extraction_method": "test",
                "signal_confidence": "high",
                "signature_hash": "blog-sig",
                "signature_model_input": "test",
            },
            {
                "url_id": ids["https://amp.example/blog/amp"],
                "main_text": "blog body amp",
                "extraction_method": "test",
                "signal_confidence": "high",
                "signature_hash": "blog-sig",
                "signature_model_input": "test",
            },
        ]
    )

    hygiene = await store.classify_amp_variants()
    hygiene_by_url = {row["url"]: row for row in hygiene}

    assert set(hygiene_by_url) == {
        "https://amp.example/base/amp",
        "https://amp.example/blog/amp",
    }
    # Missing-canonical AMP page surfaces with its paired base.
    blog_amp = hygiene_by_url["https://amp.example/blog/amp"]
    assert blog_amp["issue"] == "missing-canonical"
    assert blog_amp["base_url"] == "https://amp.example/blog"
    assert blog_amp["has_canonical"] is False
    assert blog_amp["confirmed_by"] == "signature-hash"
    # AMP page that canonicals to its base is healthy (no issue).
    assert hygiene_by_url["https://amp.example/base/amp"]["issue"] == ""
    assert hygiene_by_url["https://amp.example/base/amp"]["confirmed_by"] in {
        "amphtml-target",
        "canonical-to-base",
    }

    async with store.pool.acquire() as conn:
        amp_kinds = await conn.fetch("SELECT url, variant_kind FROM urls WHERE variant_kind IS NOT NULL ORDER BY url")
    marked = {r["url"]: r["variant_kind"] for r in amp_kinds}
    assert marked == {
        "https://amp.example/base/amp": "amp",
        "https://amp.example/blog/amp": "amp",
    }
    # Base-exists alone and /revamp decoy were never marked.
    assert "https://amp.example/ordinary/amp" not in marked
    assert "https://amp.example/revamp" not in marked


@pytest.mark.asyncio
async def test_snapshot_analysis_excludes_amp_variant_without_canonical(store: AsyncpgStore) -> None:
    """AMP classification survives the snapshot analysis path (ticket 120)."""
    base_url = "https://amp.example/snapshot-base"
    amp_url = f"{base_url}/amp"
    await store.persist(_amp_page(base_url, amphtml=amp_url))
    await store.persist(_amp_page(amp_url))

    hygiene = await store.classify_amp_variants()
    assert {row["url"] for row in hygiene} == {amp_url}
    assert hygiene[0]["issue"] == "missing-canonical"

    rows = await store.fetch_analysis_rows()
    amp_row = next(row for row in rows if row["url"] == amp_url)
    assert amp_row["variant_kind"] == "amp"
    assert compute_exclusion(amp_row) == "amp-variant"


@pytest.mark.asyncio
async def test_classify_amp_variants_clears_stale_labels(store: AsyncpgStore) -> None:
    """Recomputation clears variant_kind when a page no longer classifies (ticket 108)."""
    await store.persist(_amp_page("https://amp.example/stale/amp", canonical="https://amp.example/stale"))
    hygiene = await store.classify_amp_variants()
    assert [row["url"] for row in hygiene] == ["https://amp.example/stale/amp"]

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM canonical_urls WHERE url_id = (SELECT id FROM urls WHERE url = $1)",
            "https://amp.example/stale/amp",
        )

    hygiene_after = await store.classify_amp_variants()
    assert hygiene_after == []
    async with store.pool.acquire() as conn:
        kind = await conn.fetchval(
            "SELECT variant_kind FROM urls WHERE url = $1",
            "https://amp.example/stale/amp",
        )
    assert kind is None


@pytest.mark.asyncio
async def test_challenge_persist_records_metadata_without_content(store: AsyncpgStore) -> None:
    """Unresolved bot challenges audit to page_metadata but never write content (ticket 089)."""
    url = "https://challenge.example/"
    result = CrawlResult(
        requested_url=url,
        final_url=url,
        status=403,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=None,
        raw_html=None,
        skip_reason="bot_challenge",
        challenge="cloudflare",
        ttfb_seconds=0.1,
        total_duration_seconds=0.2,
    )
    await store.persist(result)

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        meta = await conn.fetchrow(
            """
            SELECT pm.initial_status_code, pm.challenge, pm.skip_reason, pm.ttfb_seconds
            FROM page_metadata pm
            JOIN urls u ON u.id = pm.url_id
            WHERE u.url = $1
            """,
            url,
        )
        content_count = await conn.fetchval(
            "SELECT COUNT(*) FROM content c JOIN urls u ON u.id = c.url_id WHERE u.url = $1",
            url,
        )
        pages_count = await conn.fetchval(
            "SELECT COUNT(*) FROM pages p JOIN urls u ON u.id = p.url_id WHERE u.url = $1",
            url,
        )
        links_count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM internal_links il
            JOIN urls u ON u.id = il.source_url_id
            WHERE u.url = $1
            """,
            url,
        )

    assert meta is not None
    assert meta["initial_status_code"] == 403
    assert meta["challenge"] == "cloudflare"
    assert meta["skip_reason"] == "bot_challenge"
    assert meta["ttfb_seconds"] == pytest.approx(0.1)
    assert content_count == 0
    assert pages_count == 0
    assert links_count == 0


@pytest.mark.asyncio
async def test_run_snapshots_keep_historical_analysis_values(store: AsyncpgStore) -> None:
    """A selected run reads its own values, never mutable current-state rows."""
    url = "https://history.example/page"

    def page(title: str, canonical: str, alternate: str) -> CrawlResult:
        return CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"content-type": "text/html"},
            content_type="text/html",
            fetch_backend="aiohttp",
            extracted=ExtractedContent(
                title=title,
                meta_description=f"{title} description",
                meta_robots=RobotsDirectives(),
                x_robots_tag=RobotsDirectives(),
                canonical=canonical,
                x_canonical=None,
                hreflang_links=[HreflangLink(hreflang="fr", href=alternate, source="html_head")],
                html_lang="en",
                headings={"h1": [title], "h2": []},
                text=title,
                word_count=10,
                metadata={},
            ),
            raw_html=f"<html><title>{title}</title><body>{title}</body></html>",
        )

    await store.create_crawl_run("snapshot-a", seed_urls=[url], config_hash="a", config={})
    await store.persist(page("before", "https://history.example/old", "https://history.example/fr-old"))
    await store.create_crawl_run("snapshot-b", seed_urls=[url], config_hash="b", config={})
    await store.persist(page("after", "https://history.example/new", "https://history.example/fr-new"))

    a_rows = await store.fetch_analysis_rows(run_id="snapshot-a")
    b_rows = await store.fetch_analysis_rows(run_id="snapshot-b")
    assert a_rows[0]["title"] == "before"
    assert a_rows[0]["canonical_url"] == "https://history.example/old"
    assert b_rows[0]["title"] == "after"
    assert b_rows[0]["canonical_url"] == "https://history.example/new"
    assert await store.fetch_hreflang_edges(run_id="snapshot-a") == [(url, "https://history.example/fr-old", "fr")]
    assert await store.fetch_hreflang_edges(run_id="snapshot-b") == [(url, "https://history.example/fr-new", "fr")]

    with pytest.raises(ValueError, match="multiple crawl runs"):
        await store.resolve_reporting_run_id()
    assert await store.resolve_reporting_run_id("snapshot-a") == "snapshot-a"
    with pytest.raises(ValueError, match="multiple crawl runs"):
        await CrawlReports(store).indexability_reasons()
    a_report_rows = await CrawlReports(store, run_id="snapshot-a").indexability_reasons()
    assert [row["url"] for row in a_report_rows] == [url]


@pytest.mark.asyncio
async def test_analytics_reports_read_the_selected_run_snapshot(store: AsyncpgStore) -> None:
    """Later analytics detection must not rewrite an earlier run's reports."""
    url = "https://analytics-history.example/page"

    def page(identifier: str) -> CrawlResult:
        result = _amp_page(url)
        result.detected_analytics = AnalyticsDetectionResult(
            hits=[
                AnalyticsHit(
                    vendor="ga4",
                    category="analytics",
                    identifier=identifier,
                    evidence_type="script_src",
                    evidence_snippet=identifier,
                    confidence=1.0,
                )
            ]
        )
        return result

    await store.create_crawl_run("analytics-a", seed_urls=[url], config_hash="a", config={})
    await store.persist(page("G-OLD"))
    await store.create_crawl_run("analytics-b", seed_urls=[url], config_hash="b", config={})
    await store.persist(page("G-NEW"))

    reports_a = CrawlReports(store, run_id="analytics-a")
    reports_b = CrawlReports(store, run_id="analytics-b")
    assert [row["identifier"] for row in await reports_a.analytics_per_page(url)] == ["G-OLD"]
    assert [row["evidence_snippet"] for row in await reports_a.analytics_per_page(url)] == ["G-OLD"]
    assert [row["identifier"] for row in await reports_b.analytics_per_page(url)] == ["G-NEW"]
    assert await reports_a.pages_missing_expected_id("G-OLD") == []
    assert [row["url"] for row in await reports_a.pages_missing_expected_id("G-NEW")] == [url]


@pytest.mark.asyncio
async def test_challenge_persist_does_not_overwrite_prior_content(store: AsyncpgStore) -> None:
    """A later challenge must not wipe a previously successful page snapshot (ticket 089)."""
    url = "https://challenge.example/kept"
    first = CrawlResult(
        requested_url=url,
        final_url=url,
        status=200,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=ExtractedContent(
            title="Keep Me",
            meta_description=None,
            meta_robots=RobotsDirectives(raw=["index"]),
            x_robots_tag=RobotsDirectives(raw=[]),
            canonical=None,
            x_canonical=None,
            hreflang_links=[],
            html_lang="en",
            headings={"h1": ["Keep Me"], "h2": []},
            text="real body",
            word_count=2,
            metadata={},
        ),
        raw_html="<html><head><title>Keep Me</title></head><body><h1>Keep Me</h1></body></html>",
        discovered_links=[
            DiscoveredLink(
                href="https://challenge.example/other",
                anchor_text="Other",
                xpath="/html/body/a[1]",
                is_image=False,
            )
        ],
    )
    await store.persist(first)

    blocked = CrawlResult(
        requested_url=url,
        final_url=url,
        status=403,
        headers={"content-type": "text/html"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=None,
        raw_html=None,
        skip_reason="bot_challenge",
        challenge="cloudflare",
    )
    await store.persist(blocked)

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        title = await conn.fetchval(
            "SELECT c.title FROM content c JOIN urls u ON u.id = c.url_id WHERE u.url = $1",
            url,
        )
        link_count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM internal_links il
            JOIN urls u ON u.id = il.source_url_id
            WHERE u.url = $1
            """,
            url,
        )
        meta = await conn.fetchrow(
            """
            SELECT pm.challenge, pm.skip_reason, pm.final_status_code
            FROM page_metadata pm
            JOIN urls u ON u.id = pm.url_id
            WHERE u.url = $1
            """,
            url,
        )

    assert title == "Keep Me"
    assert link_count == 1
    assert meta is not None
    assert meta["challenge"] == "cloudflare"
    assert meta["skip_reason"] == "bot_challenge"
    assert meta["final_status_code"] == 403


@pytest.mark.asyncio
async def test_engine_challenge_hard_stop_end_to_end(store: AsyncpgStore) -> None:
    """Engine + Postgres: unresolved challenge is blocked, not crawled content (ticket 074/089)."""

    class ChallengedBackend:
        async def fetch(self, url: str) -> FetchResponse:
            html = (
                "<html><head><title>Just a moment...</title></head>"
                "<body>__cf_chl_opt<a href='/next'>n</a></body></html>"
            )
            return FetchResponse(
                url=url,
                requested_url=url,
                status=403,
                headers={"content-type": "text/html"},
                body=html.encode(),
                text=html,
            )

        async def fetch_resilient(self, url: str) -> FetchResponse:
            return await self.fetch(url)

        async def close(self) -> None:
            return None

    engine = CrawlEngine(
        CrawlConfig(
            respect_robots_txt=False,
            detect_challenges=True,
            challenge_escalate_to_browser=False,
            discover_sitemaps=False,
            max_concurrency=1,
        ),
        store=store,
    )
    engine.backend = ChallengedBackend()
    result = await engine.crawl("https://challenge-e2e.example/")

    assert result.challenge == "cloudflare"
    assert result.skip_reason == "bot_challenge"
    assert result.extracted is None
    assert result.discovered_links == []

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        meta = await conn.fetchrow(
            """
            SELECT pm.challenge, pm.skip_reason FROM page_metadata pm
            JOIN urls u ON u.id = pm.url_id WHERE u.url = $1
            """,
            "https://challenge-e2e.example/",
        )
        content_count = await conn.fetchval(
            "SELECT COUNT(*) FROM content c JOIN urls u ON u.id = c.url_id WHERE u.url = $1",
            "https://challenge-e2e.example/",
        )
    assert meta is not None
    assert meta["challenge"] == "cloudflare"
    assert meta["skip_reason"] == "bot_challenge"
    assert content_count == 0


@pytest.mark.asyncio
async def test_fetch_pages_for_comparison_reconstructs_rows(store: AsyncpgStore) -> None:
    """Ticket 122: a stored crawl run can be pulled back as comparison-grade
    CrawlResult rows (final_url, status, title, h1, hashes)."""
    url = "https://cmp.example/page"
    html = "<html><head><title>Page Title</title><link rel='canonical' href='https://cmp.example/page'></head>"
    html += "<body><h1>Main Heading</h1><p>Some body content for hashing here.</p></body></html>"
    config = CrawlConfig(
        max_concurrency=1,
        default_open_crawl_limit=1,
        discover_sitemaps=False,
        respect_robots_txt=False,
        enable_content_hashing=True,
    )
    engine = CrawlEngine(config, store=store)
    engine.backend = FakeBackend({url: html})
    await engine.crawl_open([url], max_urls=1, run_id="cmp-run")

    run_id = await store.resolve_reporting_run_id("cmp-run")
    rows = await store.fetch_pages_for_comparison(run_id=run_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.final_url == url
    assert row.status == 200
    assert row.extracted is not None
    assert row.extracted.title == "Page Title"
    assert row.extracted.headings["h1"] == ["Main Heading"]
    assert row.extracted.canonical == "https://cmp.example/page"
    assert row.content_hash_sha256 is not None
    # Simhash comes back in unsigned form, consistent with fetch-time values.
    assert row.content_hash_simhash is not None and row.content_hash_simhash >= 0

    # URL filtering returns only requested URLs.
    filtered = await store.fetch_pages_for_comparison(urls=["https://cmp.example/absent"], run_id=run_id)
    assert filtered == []


def _load_gui_server():
    """Load crawler_gui/server.py (not an importable package) by path."""
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[1] / "crawler_gui" / "server.py"
    spec = importlib.util.spec_from_file_location("crawler_gui_server", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Register before exec: dataclasses resolve field types via sys.modules.
    sys.modules["crawler_gui_server"] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_crawler_gui_bridge_serves_run_scoped_paginated_snapshots(store: AsyncpgStore, dsn: str) -> None:
    """Ticket 125: the GUI bridge lists runs, scopes snapshots to the selected
    run, paginates every page of a run, and resolves the internal link graph."""
    gui_server = _load_gui_server()
    base = "https://gui.example/"
    other = "https://gui.example/other"
    pages = {
        base: "<html><head><title>Home</title></head><body><h1>Home</h1>"
        f"<a href='{other}'>Other page</a></body></html>",
        other: "<html><head><title>Other</title></head><body><h1>Other</h1></body></html>",
    }
    config = CrawlConfig(
        max_concurrency=1,
        default_open_crawl_limit=2,
        discover_sitemaps=False,
        respect_robots_txt=False,
    )
    engine = CrawlEngine(config, store=store)
    engine.backend = FakeBackend(pages)
    await engine.crawl_open([base], max_urls=2, run_id="gui-run")

    live = gui_server.LiveStore(dsn)
    await live.connect()
    try:
        assert live.has_run_snapshots is True

        runs = await live.runs()
        run = next(r for r in runs if r["id"] == "gui-run")
        assert run["urls"] == 2  # per-run count, not a global table count
        assert run["runScoped"] is True

        # An unknown run is a 404 rather than a silent fallback to another run.
        with pytest.raises(gui_server.web.HTTPNotFound):
            await live.snapshot("no-such-run", 10)

        # Page one of two: the window is partial and says so.
        first = await live.snapshot("gui-run", 1, 0)
        assert len(first["pages"]) == 1
        assert first["live"]["totalPages"] == 2
        assert first["live"]["hasMore"] is True
        assert first["live"]["offset"] == 0
        assert first["crawl"]["progress"]["total"] == 2
        # The overview describes the whole run, not just the 1-page window, so
        # it stays correct while the grid pages through a large run.
        summary = {row["label"]: row["count"] for row in first["overview"]["summary"]}
        assert summary["Total URLs Crawled"] == 2
        assert first["issues"][0]["count"] == 0  # both pages indexable

        # Page two completes the run: no page is unreachable.
        second = await live.snapshot("gui-run", 1, 1)
        assert len(second["pages"]) == 1
        assert second["live"]["hasMore"] is False
        assert second["pages"][0]["address"] != first["pages"][0]["address"]

        full = await live.snapshot("gui-run", 100, 0)
        assert {page["address"] for page in full["pages"]} == {base, other}
        assert full["live"]["hasMore"] is False

        # Link graph: the seed links to /other, so /other has a real inlink.
        by_url = {page["address"]: page for page in full["pages"]}
        assert by_url[other]["internalInlinks"] == 1
        assert by_url[other]["inlinks"][0]["sourceUrl"] == base
        assert any(link["targetUrl"] == other for link in by_url[base]["outlinks"])
        # The fake backend records no timing, so the field stays absent rather
        # than being fabricated as 0.
        assert by_url[base]["responseTimeMs"] is None

        # With a duration actually stored, it surfaces as milliseconds.
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("UPDATE page_run_snapshots SET total_duration_seconds = 0.5 WHERE run_id = 'gui-run'")
        finally:
            await conn.close()
        timed = await live.snapshot("gui-run", 100, 0)
        assert all(page["responseTimeMs"] == 500 for page in timed["pages"])
    finally:
        await live.close()


@pytest.mark.asyncio
async def test_fetch_pages_for_comparison_include_html_enables_remap(store: AsyncpgStore) -> None:
    """Ticket 123 B: --replace can only take effect on a store-backed side if the
    loader hands back HTML to re-hash; stored hashes are un-remapped."""
    from crawler_cli.comparison import can_rehash, compare_deep
    from crawler_cli.remap import Remap

    url = "https://dev.cmp.example/page"
    html = (
        "<html><head><title>T</title></head><body><h1>H</h1>"
        "<p>Contact us at dev.cmp.example for details about this page.</p></body></html>"
    )
    config = CrawlConfig(
        max_concurrency=1,
        default_open_crawl_limit=1,
        discover_sitemaps=False,
        respect_robots_txt=False,
        enable_content_hashing=True,
    )
    engine = CrawlEngine(config, store=store)
    engine.backend = FakeBackend({url: html})
    await engine.crawl_open([url], max_urls=1, run_id="remap-run")
    run_id = await store.resolve_reporting_run_id("remap-run")

    # Without include_html the row carries no content, so a remap cannot apply.
    without_html = await store.fetch_pages_for_comparison(run_id=run_id)
    assert without_html[0].raw_html is None
    assert not can_rehash(without_html[0])

    with_html = await store.fetch_pages_for_comparison(run_id=run_id, include_html=True)
    assert with_html[0].raw_html is not None
    assert can_rehash(with_html[0])

    # The remapped store-backed side now hashes identically to the prod page.
    prod_html = html.replace("dev.cmp.example", "cmp.example")
    prod = CrawlResult(
        requested_url="https://cmp.example/page",
        final_url="https://cmp.example/page",
        status=200,
        headers={},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=with_html[0].extracted,
        raw_html=prod_html,
        content_hash_sha256=sha256_hash(prod_html),
        content_hash_simhash=simhash64(prod_html),
    )
    remap = Remap.from_specs(["dev.cmp.example=cmp.example"])
    diff = compare_deep(with_html, [prod], remap=remap)
    assert diff.remap_fallback_paths == []
    assert diff.content_verdicts["/page"] == "identical"

    # ...whereas the HTML-less side silently falls back and is flagged.
    fallback_diff = compare_deep(without_html, [prod], remap=remap)
    assert fallback_diff.remap_fallback_paths == ["/page"]


@pytest.mark.asyncio
async def test_persist_comparison_session_roundtrips_new_columns(store: AsyncpgStore) -> None:
    """Ticket 123 C: the ticket-122 content_verdict / simhash_distance columns
    are actually written and readable."""
    rows = [
        {
            "path": "/a",
            "baseline_url": "https://base/a",
            "candidate_url": "https://cand/a",
            "exists_on_baseline": True,
            "exists_on_candidate": True,
            "content_verdict": "near",
            "simhash_distance": 3,
        },
        {
            "path": "/b",
            "baseline_url": "https://base/b",
            "candidate_url": None,
            "exists_on_baseline": True,
            "exists_on_candidate": False,
            "content_verdict": "missing",
            "simhash_distance": None,
        },
    ]
    session_id = await store.persist_comparison_session(baseline_label="base", candidate_label="cand", rows=rows)
    assert store.pool is not None
    async with store.pool.acquire() as conn:
        persisted = await conn.fetch(
            "SELECT path, content_verdict, simhash_distance FROM crawl_comparison_urls "
            "WHERE session_id = $1 ORDER BY path",
            session_id,
        )
    assert [(r["path"], r["content_verdict"], r["simhash_distance"]) for r in persisted] == [
        ("/a", "near", 3),
        ("/b", "missing", None),
    ]


@pytest.mark.asyncio
async def test_render_comparison_candidates_and_session_are_scoped_to_one_run(store: AsyncpgStore) -> None:
    """Ticket 160: live render rechecks select one run and persist no HTML."""
    url = "https://render-history.example/products/widget?token=SUPERSECRET123"
    await store.create_crawl_run("render-source", seed_urls=[url], config_hash="render", config={})
    await store.persist(
        CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers={"Content-Type": "text/html"},
            content_type="text/html",
            fetch_backend="aiohttp",
            extracted=ExtractedContent(
                title="Widget",
                meta_description=None,
                meta_robots=RobotsDirectives(),
                x_robots_tag=RobotsDirectives(),
                canonical=None,
                x_canonical=None,
                hreflang_links=[],
                html_lang="en",
                headings={"h1": ["Widget"], "h2": []},
                text="Widget",
                word_count=1,
                metadata={},
            ),
            raw_html="<html><body>stored historical body must not be copied</body></html>",
        )
    )

    assert await store.fetch_render_comparison_candidates(run_id="render-source") == [{"url": url, "html_lang": "en"}]
    session_id = await store.persist_render_comparison_session(
        source_crawl_run_id="render-source",
        schema_version="crawler-cli/render-comparison/1",
        ruleset_version="render-parity/1",
        input_metadata={"sampling_basis": "path_strata", "selected_urls": [url]},
        summary={"states": {"complete": 1}, "findings": {"canonical_changed": 1}},
        results=[
            {
                "url": url,
                "state": "complete",
                "state_reason": None,
                "primary_summary": "canonical_changed",
                "observed_at": "2026-08-25T12:00:00+00:00",
                "raw_html": "<html>stored historical body must not be copied</html>",
                "signals": {"canonical": {"raw": "/old", "rendered": "/new"}},
                "findings": [
                    {
                        "code": "canonical_changed",
                        "severity": "high",
                        "field": "canonical",
                        "explanation": "Canonical differs.",
                    }
                ],
            }
        ],
    )
    assert store.pool is not None
    async with store.pool.acquire() as conn:
        session = await conn.fetchrow(
            "SELECT source_crawl_run_id, input_json FROM render_comparison_sessions WHERE id = $1", session_id
        )
        result = await conn.fetchrow(
            "SELECT url, evidence_json FROM render_comparison_results WHERE session_id = $1", session_id
        )
        findings = await conn.fetchval(
            "SELECT COUNT(*) FROM render_comparison_findings f "
            "JOIN render_comparison_results r ON r.id = f.result_id WHERE r.session_id = $1",
            session_id,
        )
    assert session is not None and session["source_crawl_run_id"] == "render-source"
    assert session is not None and "SUPERSECRET123" not in json.dumps(session["input_json"])
    assert result is not None and "SUPERSECRET123" not in json.dumps(dict(result))
    assert result is not None and "stored historical body" not in json.dumps(result["evidence_json"])
    assert findings == 1


@pytest.mark.asyncio
async def test_compare_urls_persist_writes_a_session(store: AsyncpgStore, dsn: str, tmp_path) -> None:
    """Ticket 123 C: `compare-urls --persist` is exercised end-to-end."""
    from crawler_cli.__main__ import _build_parser, _dispatch
    from crawler_cli.serialization import serialize_crawl_result

    def _page(requested, final, chain):
        html = "<html><body><p>migrated page body</p></body></html>"
        return CrawlResult(
            requested_url=requested,
            final_url=final,
            status=200,
            headers={},
            content_type="text/html",
            fetch_backend="aiohttp",
            extracted=None,
            raw_html=html,
            content_hash_sha256=sha256_hash(html),
            content_hash_simhash=simhash64(html),
            redirect_chain=chain,
        )

    src = tmp_path / "src.json"
    tgt = tmp_path / "tgt.json"
    pairs = tmp_path / "pairs.csv"
    for path, results in (
        (src, [_page("https://old/a", "https://new/a", [{"url": "https://old/a", "status": 301}])]),
        (tgt, [_page("https://new/a", "https://new/a", [])]),
    ):
        path.write_text(
            json.dumps({"mode": "list", "seed_urls": [], "results": [serialize_crawl_result(r) for r in results]}),
            encoding="utf-8",
        )
    pairs.write_text("source_url,target_url\nhttps://old/a,https://new/a\n", encoding="utf-8")

    args = _build_parser().parse_args(
        [
            "compare-urls",
            "--pairs",
            str(pairs),
            "--source-artifact",
            str(src),
            "--target-artifact",
            str(tgt),
            "--persist",
            "--postgres-dsn",
            dsn,
        ]
    )
    assert await _dispatch(args) == 0

    assert store.pool is not None
    async with store.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT path, candidate_url, redirect_chain, content_verdict FROM crawl_comparison_urls "
            "ORDER BY id DESC LIMIT 1"
        )
    assert row is not None
    assert row["path"] == "https://old/a"
    assert row["candidate_url"] == "https://new/a"
    assert "redirect_ok" in row["redirect_chain"]
    assert row["content_verdict"] == "identical"


@pytest.mark.asyncio
async def test_source_reconciliation_inventory_is_run_scoped(store: AsyncpgStore, tmp_path: Path) -> None:
    """Ticket 262: snapshots and sitemap provenance come only from the selected run."""
    from crawler_cli.__main__ import _build_parser, _dispatch

    root = "https://reconcile.example/"
    linked = "https://reconcile.example/linked"
    orphan = "https://reconcile.example/sitemap-orphan"
    other_run_only = "https://reconcile.example/other-run"
    await store.create_crawl_run("rec-run-b", seed_urls=[root], config_hash="b", config={})
    await store.enqueue_frontier([(other_run_only, 0, None)], source="sitemap", source_detail="old.xml")
    await store.create_crawl_run("rec-run-a", seed_urls=[root], config_hash="a", config={})
    await store.enqueue_frontier([(root, 0, None)], source="seed")
    await store.enqueue_frontier([(orphan, 0, None)], source="sitemap", source_detail="sitemap.xml")
    for url, html in (
        (root, f'<html><body><a href="{linked}">x</a></body></html>'),
        (linked, "<html><body>linked</body></html>"),
        (orphan, "<html><body>orphan</body></html>"),
    ):
        await store.persist(
            CrawlResult(
                requested_url=url,
                final_url=url,
                status=200,
                headers={"content-type": "text/html"},
                content_type="text/html",
                fetch_backend="test",
                extracted=extract_page_data(html, url, {}),
                raw_html=html,
                discovered_links=(
                    [DiscoveredLink(href=linked, anchor_text="x", xpath="/html/body/a[1]", is_image=False)]
                    if url == root
                    else []
                ),
            )
        )
    await store.frontier_next_batch(10)
    await store.frontier_mark_done([root, orphan])
    await store.update_crawl_run_status("rec-run-a", "complete")

    inventory = await CrawlReports(store, run_id="rec-run-a").source_reconciliation_inventory()
    assert [row["url"] for row in inventory["pages"]] == [root, linked, orphan]
    assert inventory["crawl_sitemap_urls"] == [{"url": orphan, "detail": "sitemap.xml"}]

    out = tmp_path / "reconciliation.json"
    args = _build_parser().parse_args(
        ["reconcile-sources", "--postgres-dsn", store.dsn, "--crawl-run-id", "rec-run-a", "--out", str(out)]
    )
    assert await _dispatch(args) == 0
    segments = {row["url"]: row["segment"] for row in json.loads(out.read_text())["urls"]}
    assert segments == {
        root: "crawled_unlinked_no_source",
        linked: "unmapped_in_sitemap",
        orphan: "sitemap_orphan",
    }


@pytest.mark.asyncio
async def test_second_crawl_in_same_database_reports_its_own_link_graph(store: AsyncpgStore) -> None:
    """B10: a second run of the same site must not report every page as an orphan."""
    pages = {
        "https://zero.example/": "<html><body><a href='/a'>A</a><a href='/b'>B</a></body></html>",
        "https://zero.example/a": "<html><body><a href='/'>Home</a><a href='/b'>B</a></body></html>",
        "https://zero.example/b": "<html><body><a href='/a'>A</a></body></html>",
    }
    config = CrawlConfig(
        max_concurrency=1,
        default_open_crawl_limit=10,
        discover_sitemaps=False,
        respect_robots_txt=False,
        analytics_detection=True,
        enable_content_hashing=True,
    )
    for run_id in ("zero-run-1", "zero-run-2"):
        engine = CrawlEngine(config, store=store)
        engine.backend = FakeBackend(pages)
        job = await engine.crawl_open(["https://zero.example/"], max_urls=10, run_id=run_id)
        assert len(job.results) == 3

    for run_id in ("zero-run-1", "zero-run-2"):
        reports = CrawlReports(store, run_id=run_id)
        assert await reports.orphan_pages() == []
        authority = {row["url"]: row for row in await reports.internal_authority()}
        assert set(authority) == set(pages)
        run = await store.get_crawl_run(run_id)
        assert run["config"]["collected_features"] == {
            "analytics_detection": True,
            "web_vitals": False,
            "content_hashing": True,
        }
        # Detection ran, so "no tags" is a real result, not "not collected".
        assert await reports.feature_not_collected("analytics_detection") is None
        assert await reports.feature_not_collected("content_hashing") is None


@pytest.mark.asyncio
async def test_redirect_snapshot_records_first_hop_status(store: AsyncpgStore) -> None:
    """B2: a followed 301 is stored as initial 301 / final 200, not 200 -> 200."""

    class RedirectBackend(FakeBackend):
        async def fetch(self, url: str) -> FetchResponse:
            response = await super().fetch("https://redir.example/new")
            response.requested_url = url
            response.redirect_chain = [{"url": url, "status": 301}]
            return response

    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, default_open_crawl_limit=1, discover_sitemaps=False, respect_robots_txt=False),
        store=store,
    )
    engine.backend = RedirectBackend({"https://redir.example/new": "<html><body>new</body></html>"})
    await engine.crawl_open(["https://redir.example/old"], max_urls=1, run_id="redir-run")
    async with store.pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT s.initial_status_code, s.final_status_code, f.url AS final_url
               FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id JOIN urls f ON f.id = s.final_url_id
               WHERE s.run_id = 'redir-run' AND u.url = 'https://redir.example/old'"""
        )
    assert dict(row) == {"initial_status_code": 301, "final_status_code": 200, "final_url": "https://redir.example/new"}


@pytest.mark.asyncio
async def test_bare_host_seed_stores_homepage_once(store: AsyncpgStore) -> None:
    """B3: seeding ``https://host`` must not store the homepage twice."""
    pages = {
        "https://bare.example/": "<html><body><a href='https://bare.example'>Home</a><a href='/a'>A</a></body></html>",
        "https://bare.example/a": "<html><body><a href='https://bare.example'>Home</a></body></html>",
    }
    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, default_open_crawl_limit=10, discover_sitemaps=False, respect_robots_txt=False),
        store=store,
    )
    engine.backend = FakeBackend(pages)
    await engine.crawl_open(["https://bare.example"], max_urls=10, run_id="bare-run")
    async with store.pool.acquire() as conn:
        urls = [
            row["url"]
            for row in await conn.fetch(
                "SELECT u.url FROM page_run_snapshots s JOIN urls u ON u.id = s.url_id"
                " WHERE s.run_id = 'bare-run' ORDER BY u.url"
            )
        ]
    assert urls == ["https://bare.example/", "https://bare.example/a"]
    assert await CrawlReports(store, run_id="bare-run").orphan_pages() == []


@pytest.mark.asyncio
async def test_asset_links_are_recorded_not_fetched(store: AsyncpgStore) -> None:
    """B5: <a href="...jpg"> gallery links are not fetched as pages; PDFs still are."""
    pages = {
        "https://assets.example/": (
            "<html><body><a href='/cdn/shop/files/bottle.jpg?width=1000'>zoom</a>"
            "<a href='/guide.pdf'>guide</a><a href='/p'>p</a></body></html>"
        ),
        "https://assets.example/p": "<html><body>p</body></html>",
        "https://assets.example/guide.pdf": "%PDF-1.4",
    }
    fetched: list[str] = []

    class RecordingBackend(FakeBackend):
        async def fetch(self, url: str) -> FetchResponse:
            fetched.append(url)
            return await super().fetch(url)

    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, default_open_crawl_limit=10, discover_sitemaps=False, respect_robots_txt=False),
        store=store,
    )
    engine.backend = RecordingBackend(pages)
    await engine.crawl_open(["https://assets.example/"], max_urls=10, run_id="assets-run")
    assert sorted(fetched) == sorted(pages)
    assert not any("/cdn/" in url for url in fetched)


@pytest.mark.asyncio
async def test_internal_link_quality_ignores_external_links(store: AsyncpgStore) -> None:
    """B6: external outbound links stay inventory, not internal link-quality rows."""
    pages = {
        "https://ilq.example/": ("<html><body><a href='https://giftnote.com/x'></a><a href='/a'></a></body></html>"),
        "https://ilq.example/a": "<html><body><a href='/'>Home</a></body></html>",
    }
    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, default_open_crawl_limit=10, discover_sitemaps=False, respect_robots_txt=False),
        store=store,
    )
    engine.backend = FakeBackend(pages)
    await engine.crawl_open(["https://ilq.example/"], max_urls=10, run_id="ilq-run")
    rows = await CrawlReports(store, run_id="ilq-run").internal_link_quality()
    assert {(row["target_url"], row["issue"]) for row in rows} == {("https://ilq.example/a", "empty_anchor")}


@pytest.mark.asyncio
async def test_list_crawl_persists_run_scoped_snapshots(store: AsyncpgStore) -> None:
    """B8: --csv-file list mode gets its own run and per-run snapshots."""
    pages = {
        "https://list.example/": "<html><body><a href='/a'>A</a></body></html>",
        "https://list.example/a": "<html><body>a</body></html>",
    }
    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, discover_sitemaps=False, respect_robots_txt=False, csv_urls=list(pages)),
        store=store,
    )
    engine.backend = FakeBackend(pages)
    job = await engine.crawl_open([], run_id="list-run")
    assert job.mode == "list" and job.run_id == "list-run" and job.crawl_run_status == "complete"
    run = await store.get_crawl_run("list-run")
    assert run["mode"] == "list" and run["status"] == "complete"
    rows = await CrawlReports(store, run_id="list-run").indexability_reasons()
    assert [row["url"] for row in rows] == list(pages)


@pytest.mark.asyncio
async def test_indexability_report_returns_saved_directive_declarations(store: AsyncpgStore) -> None:
    """Ticket 184: the audit decides conflicts from declarations, not the allow/deny booleans."""
    url = "https://directives.example/"
    pages = {url: "<html><head><meta name='robots' content='noindex'></head><body>a</body></html>"}
    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, discover_sitemaps=False, respect_robots_txt=False, csv_urls=list(pages)),
        store=store,
    )
    engine.backend = FakeBackend(pages)
    await engine.crawl_open([], run_id="directive-run")
    [row] = await CrawlReports(store, run_id="directive-run").indexability_reasons()
    assert (row["html_meta_allows"], row["http_header_allows"]) == (False, True)
    assert row["directive_evidence"] == [
        {"channel": "html_meta", "user_agent": "*", "raw_value": "noindex", "directives": ["noindex"]}
    ]


@pytest.mark.asyncio
async def test_bare_host_seed_is_flagged_as_seed_in_orphans(store: AsyncpgStore) -> None:
    """QA P3: the run keeps ``https://host`` but the page is ``https://host/``; it is still the seed."""
    pages = {"https://seedflag.example/": "<html><body>alone</body></html>"}
    engine = CrawlEngine(
        CrawlConfig(max_concurrency=1, default_open_crawl_limit=10, discover_sitemaps=False, respect_robots_txt=False),
        store=store,
    )
    engine.backend = FakeBackend(pages)
    await engine.crawl_open(["https://seedflag.example"], max_urls=10, run_id="seedflag-run")
    [row] = await CrawlReports(store, run_id="seedflag-run").orphan_pages()
    assert row["url"] == "https://seedflag.example/" and row["seed"] is True


@pytest.mark.asyncio
async def test_resume_with_collector_changed_marks_feature_mixed(store: AsyncpgStore) -> None:
    """QA P1: a resume that switches analytics off must not turn unscanned pages into findings."""
    pages = {
        "https://resumefeat.example/a": "<html><body>a</body></html>",
        "https://resumefeat.example/b": "<html><body>b</body></html>",
    }
    base = dict(max_concurrency=1, default_open_crawl_limit=1, discover_sitemaps=False, respect_robots_txt=False)
    first = CrawlEngine(CrawlConfig(analytics_detection=True, **base), store=store)
    first.backend = FakeBackend(pages)
    await first.crawl_open(list(pages), max_urls=1, run_id="resume-feat-run")
    second = CrawlEngine(CrawlConfig(analytics_detection=False, **base), store=store)
    second.backend = FakeBackend(pages)
    await second.crawl_open(list(pages), max_urls=2, run_id="resume-feat-run", resume=True)
    run = await store.get_crawl_run("resume-feat-run")
    assert run["config"]["collected_features"]["analytics_detection"] is False
    assert run["config"]["collected_features_mixed"] == ["analytics_detection"]
    reason = await CrawlReports(store, run_id="resume-feat-run").feature_not_collected("analytics_detection")
    assert reason is not None and "resumed with --analytics-detection changed" in reason


@pytest.mark.asyncio
async def test_follow_asset_links_change_blocks_resume(store: AsyncpgStore) -> None:
    """QA P2: --follow-asset-links changes the frontier, so a resume must match it."""
    from crawler_cli.engine import CrawlRunSelectionError

    pages = {"https://assetresume.example/a": "<html><body>a</body></html>"}
    base = dict(max_concurrency=1, default_open_crawl_limit=1, discover_sitemaps=False, respect_robots_txt=False)
    first = CrawlEngine(CrawlConfig(**base), store=store)
    first.backend = FakeBackend(pages)
    await first.crawl_open(list(pages), max_urls=1, run_id="asset-resume-run")
    second = CrawlEngine(CrawlConfig(follow_asset_links=True, **base), store=store)
    second.backend = FakeBackend(pages)
    with pytest.raises(CrawlRunSelectionError):
        await second.crawl_open(list(pages), max_urls=1, run_id="asset-resume-run", resume=True)


@pytest.mark.asyncio
async def test_resuming_a_legacy_run_marks_every_collector_mixed(store: AsyncpgStore) -> None:
    """QA round 2 P1: a run with no recorded collectors cannot become 'fully collected' by resuming."""
    url = "https://legacyresume.example/"
    pages = {url: "<html><body>x</body></html>"}
    base = dict(max_concurrency=1, default_open_crawl_limit=1, discover_sitemaps=False, respect_robots_txt=False)
    first = CrawlEngine(CrawlConfig(**base), store=store)
    first.backend = FakeBackend(pages)
    await first.crawl_open([url], max_urls=1, run_id="legacy-resume-run")
    run = await store.get_crawl_run("legacy-resume-run")
    legacy = {k: v for k, v in run["config"].items() if k != "collected_features"}
    await store.update_crawl_run_config("legacy-resume-run", legacy)
    second = CrawlEngine(CrawlConfig(analytics_detection=True, **base), store=store)
    second.backend = FakeBackend(pages)
    await second.crawl_open([url], max_urls=1, run_id="legacy-resume-run", resume=True)
    run = await store.get_crawl_run("legacy-resume-run")
    assert run["config"]["collected_features"] == {
        "analytics_detection": False,
        "web_vitals": False,
        "content_hashing": False,
    }
    assert run["config"]["collected_features_mixed"] == ["analytics_detection", "content_hashing", "web_vitals"]


@pytest.mark.asyncio
async def test_page_reports_skip_non_html_and_redirect_sources(store: AsyncpgStore) -> None:
    """Live Milroy's run: agents.md / sitemap.xml and a redirect source are not pages missing analytics."""

    class MixedBackend(FakeBackend):
        async def fetch(self, url: str) -> FetchResponse:
            if url.endswith("/agents.md"):
                return FetchResponse(url, url, 200, {"Content-Type": "text/markdown"}, b"# agents", "# agents")
            if url.endswith("/old"):
                response = await super().fetch("https://mixed.example/")
                response.requested_url = url
                response.redirect_chain = [{"url": url, "status": 301}]
                return response
            return await super().fetch(url)

    tag = "<script>gtag('config', 'G-ABC123');</script>"
    pages = {
        "https://mixed.example/": f"<html><head>{tag}</head><body><a href='/bare'>b</a></body></html>",
        "https://mixed.example/bare": "<html><body><a href='/'>home</a> no tags here</body></html>",
    }
    engine = CrawlEngine(
        CrawlConfig(
            max_concurrency=1,
            default_open_crawl_limit=10,
            discover_sitemaps=False,
            respect_robots_txt=False,
            analytics_detection=True,
        ),
        store=store,
    )
    engine.backend = MixedBackend(pages)
    # agents.md is a seed nothing links to: without the HTML filter it would be an orphan.
    await engine.crawl_open(
        ["https://mixed.example/", "https://mixed.example/old", "https://mixed.example/agents.md"],
        max_urls=10,
        run_id="mixed-run",
    )
    reports = CrawlReports(store, run_id="mixed-run")
    bare = [{"url": "https://mixed.example/bare"}]
    assert await reports.pages_missing_analytics() == bare
    assert await reports.pages_missing_analytics(vendor="ga4") == bare
    assert await reports.pages_missing_expected_id("G-ABC123") == bare
    assert "https://mixed.example/agents.md" not in {row["url"] for row in await reports.orphan_pages()}


@pytest.mark.asyncio
async def test_technical_audit_reads_comma_joined_headers_from_older_runs(store: AsyncpgStore) -> None:
    """Ticket 433: curl_cffi runs stored a repeated header as one comma-joined value."""
    run_id = "joined"
    base = "https://joined.example"
    await store.create_crawl_run(run_id, seed_urls=[f"{base}/"], config_hash="joined", config={})
    responses = [
        ("twice", {"content-type": "text/html, text/html"}),
        ("mixed", {"content-type": "application/json, text/html; charset=utf-8"}),
        ("empty", {"content-length": "0, 0"}),
        ("json", {"content-type": "application/json, application/json"}),
        ("conflicting-length", {"content-length": "0, 12"}),
    ]
    for path, headers in responses:
        await store.persist(
            CrawlResult(
                requested_url=f"{base}/{path}",
                final_url=f"{base}/{path}",
                status=200,
                headers=headers,
                content_type=None,
                fetch_backend="test",
                extracted=None,
                raw_html=None,
            )
        )
    await store.update_crawl_run_status(run_id, "complete")

    context = await CrawlReports(store, run_id=run_id).technical_audit_context()

    assert context["unparsed_html_count"] == 3  # twice, mixed and conflicting-length


@pytest.mark.asyncio
async def test_repeated_headers_survive_the_persistence_round_trip(store: AsyncpgStore) -> None:
    """Ticket 433: stored HSTS instances stay countable and conflicting headers stay visible."""
    from crawler_cli.response_headers import ResponseHeaders

    url = "https://repeat.example/"
    headers = ResponseHeaders(
        [
            ("content-type", "text/html"),
            ("content-length", "0"),
            ("content-length", "12"),
            ("strict-transport-security", "max-age=31536000"),
            ("strict-transport-security", "max-age=0"),
            ("link", f'<{url}>; rel="canonical"'),
            ("link", f'<{url}other>; rel="canonical"'),
        ]
    )
    await store.create_crawl_run("repeat", seed_urls=[url], config_hash="repeat", config={})
    await store.persist(
        CrawlResult(
            requested_url=url,
            final_url=url,
            status=200,
            headers=headers,
            content_type="text/html",
            fetch_backend="test",
            extracted=extract_page_data("<html></html>", url, headers),
            raw_html="<html></html>",
        )
    )
    await store.update_crawl_run_status("repeat", "complete")

    rows = await CrawlReports(store, run_id="repeat").https_response_headers()
    host = transport_security_report(rows)[1]
    assert (host["hsts"]["header_instances"], host["hsts"]["max_age"]) == (2, 31536000)
    assert "multiple_sts_header_instances_first_used" in host["warnings"]
    async with store.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT headers_json, canonical_evidence_json FROM page_run_snapshots")
    assert json.loads(row["headers_json"])["content-length"] == "0, 12"
    assert [item["href"] for item in json.loads(row["canonical_evidence_json"])] == [url, f"{url}other"]


@pytest.mark.asyncio
async def test_indexability_report_marks_which_responses_need_parsing(store):
    """Eligibility follows the response content type, not the URL kind."""
    run_id = "eligibility-run"
    html = "<html><body>ok</body></html>"
    await store.create_crawl_run(run_id, seed_urls=[], config_hash="eligibility", config={})
    for url, headers, status in (
        ("https://e.test/page", {"content-type": "text/html; charset=utf-8"}, 200),
        ("https://e.test/unlabelled", {}, 200),
        ("https://e.test/blank", {}, 404),
        ("https://e.test/unchanged", {"content-type": "text/html"}, 304),
    ):
        await store.persist(
            CrawlResult(
                requested_url=url,
                final_url=url,
                status=status,
                headers=headers,
                content_type=headers.get("content-type"),
                fetch_backend="test",
                extracted=extract_page_data(html, url, {}),
                raw_html=html,
            )
        )

    rows = {row["url"]: row for row in await CrawlReports(store, run_id=run_id).indexability_reasons()}
    assert {url: row["needs_extraction"] for url, row in rows.items()} == {
        "https://e.test/page": True,
        "https://e.test/unlabelled": True,
        "https://e.test/blank": False,
        "https://e.test/unchanged": True,
    }
    assert rows["https://e.test/unchanged"]["testable"] is False
    assert rows["https://e.test/page"]["html_stored"] is True


@pytest.mark.asyncio
async def test_indexability_report_counts_each_final_document_once(store):
    """A redirect to a failed snapshot stays eligible; one to a 2xx HTML snapshot does not."""
    run_id = "eligibility-redirect-run"
    site = "https://e.test"
    html = "<html><body>ok</body></html>"
    await store.create_crawl_run(run_id, seed_urls=[], config_hash="eligibility", config={})
    # In order: a redirect that carried content also writes the final URL's
    # snapshot, which a later direct fetch of that URL overwrites.
    for requested, final, status, extracted in (
        ("new", "new", 200, True),
        ("old", "new", 200, True),
        ("to-failed", "failed", 200, True),
        ("also-to-failed", "failed", 200, True),
        ("failed", "failed", 304, False),
        ("to-broken", "broken", 200, True),
        ("broken", "broken", 500, False),
        ("one-of-two", "unstored", 200, False),
        ("two-of-two", "unstored", 200, False),
    ):
        await store.persist(
            CrawlResult(
                requested_url=f"{site}/{requested}",
                final_url=f"{site}/{final}",
                status=status,
                headers={"content-type": "text/html"},
                content_type="text/html",
                fetch_backend="test",
                extracted=extract_page_data(html, f"{site}/{final}", {}) if extracted else None,
                raw_html=html,
            )
        )

    rows = await CrawlReports(store, run_id=run_id).indexability_reasons()
    eligible = {row["url"].removeprefix(f"{site}/") for row in rows if row["needs_extraction"]}
    assert len(eligible) == 4
    assert "new" in eligible and "old" not in eligible
    assert "failed" not in eligible and len(eligible & {"to-failed", "also-to-failed"}) == 1
    assert "broken" not in eligible and "to-broken" in eligible
    assert len(eligible & {"one-of-two", "two-of-two"}) == 1


@pytest.mark.asyncio
async def test_indexability_eligibility_by_final_document(store):
    """One row per document: (final status, content type, content length) of each source."""
    html, pdf, none = "text/html", "application/pdf", None
    # name -> sources in the order persisted, then the (eligible, testable) of the document.
    cases = {
        "ok": ([(200, html, none)], (1, True)),
        "unlabelled-ok": ([(200, none, none)], (1, True)),
        "xhtml": ([(200, "application/xhtml+xml", none)], (1, True)),
        "labelled-404": ([(404, html, none)], (1, True)),
        "labelled-403": ([(403, html, none)], (1, True)),
        "no-status": ([(None, none, none)], (1, False)),
        "timeout": ([(0, none, none)], (1, False)),
        "not-modified": ([(304, html, none)], (1, False)),
        "request-timeout": ([(408, none, none)], (1, False)),
        "rate-limited": ([(429, html, none)], (1, False)),
        "server-error": ([(500, html, none)], (1, False)),
        "unavailable-text": ([(503, "text/plain", none)], (1, False)),
        "pdf": ([(200, pdf, none)], (0, None)),
        "no-content": ([(204, html, none)], (0, None)),
        "reset-content": ([(205, none, none)], (0, None)),
        "declared-empty": ([(200, none, "0")], (0, None)),
        "unfollowed-redirect": ([(301, html, none)], (0, None)),
        "unlabelled-401": ([(401, none, none)], (0, None)),
        "unlabelled-403": ([(403, none, none)], (0, None)),
        "unlabelled-404": ([(404, none, none)], (0, None)),
        "unlabelled-410": ([(410, none, none)], (0, None)),
        "three-sources": ([(200, html, none)] * 3, (1, True)),
        "three-timeouts": ([(0, none, none)] * 3, (1, False)),
        "two-pdf": ([(200, pdf, none)] * 2, (0, None)),
        "one-answer-among-timeouts": ([(0, none, none), (200, html, none), (503, none, none)], (1, True)),
    }
    run_id = "eligibility-table-run"
    await store.create_crawl_run(run_id, seed_urls=[], config_hash="eligibility", config={})
    body = "<html><body>ok</body></html>"
    for name, (sources, _expected) in cases.items():
        final = f"https://e.test/{name}/final"
        for index, (status, content_type, length) in enumerate(sources):
            headers = {"content-type": content_type} if content_type else {}
            if length:
                headers["content-length"] = length
            # Distinct source URLs that all resolve to one final, with no content of their own.
            requested = final if len(sources) == 1 else f"https://e.test/{name}/{index}"
            await store.persist(
                CrawlResult(
                    requested_url=requested,
                    final_url=final,
                    status=status,
                    headers=headers,
                    content_type=content_type,
                    fetch_backend="test",
                    extracted=None,
                    raw_html=body,
                )
            )

    rows = await CrawlReports(store, run_id=run_id).indexability_reasons()
    for name, (_sources, expected) in cases.items():
        eligible = [row for row in rows if f"/{name}/" in row["url"] and row["needs_extraction"]]
        assert (len(eligible), eligible[0]["testable"] if eligible else None) == expected, name


@pytest.mark.asyncio
async def test_compare_renders_refuses_a_run_seeded_with_userinfo(store, capsys):
    from crawler_cli.__main__ import _build_parser, _run_compare_renders

    await store.create_crawl_run(
        "userinfo-run", seed_urls=["https://u:FAKEsecret7Qx9@example.test/"], config_hash="h", config={}
    )
    dsn = os.environ["CRAWLER_CLI_TEST_DSN"]
    args = _build_parser().parse_args(["compare-renders", "--crawl-run-id", "userinfo-run", "--postgres-dsn", dsn])

    assert await _run_compare_renders(args) == 2

    error = capsys.readouterr().err
    assert "cannot be reused" in error and "FAKEsecret7Qx9" not in error
