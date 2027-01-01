from __future__ import annotations

import asyncio
import gzip
import time
from types import SimpleNamespace

import aiohttp

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from crawler_cli.backends import AiohttpBackend, CurlCffiBackend, _decode_body, _read_budgeted_body, fetch_purpose
from crawler_cli.config import CrawlConfig
from crawler_cli.engine import CrawlEngine
from crawler_cli.current_site_files import build_site_file_scope, collect_current_site_files, project_current_site_files
from crawler_cli.technical_audit_run_checks import current_site_checks
from crawler_cli.models import FetchResponse
from crawler_cli.robots import RobotsPolicyCache, _RobotsRules
from crawler_cli.sitemap import SitemapParser, discover_sitemap_paths


BASE = "https://example.com"


class _Robots:
    def __init__(self, rules: _RobotsRules) -> None:
        self.rules = rules

    async def get_rules(self, _url: str) -> _RobotsRules:
        return self.rules

    async def check(self, url: str):
        from urllib.parse import urlsplit

        return self.rules.check(urlsplit(url).path or "/", "crawler_cli/0.1")


class _Engine:
    def __init__(self, responses: dict[str, FetchResponse], rules: _RobotsRules) -> None:
        self.responses = responses
        self.fetched: list[str] = []
        self._robots = _Robots(rules)
        self.config = SimpleNamespace(effective_user_agent=lambda _url: "crawler_cli/0.1")

    def _sitemap_url_reject_reason(self, url: str, seeds: list[str], *, check_path: bool = True):
        del check_path
        return None if url.startswith(f"{BASE}/") and seeds == [BASE] else "host_out_of_scope"

    async def _bounded_fetch_response(self, url: str, on_skip=None):
        self.fetched.append(url)
        response = self.responses.get(url)
        if isinstance(response, str):  # the reason the engine skipped it
            if on_skip is not None:
                on_skip(response)
            return None
        return response


def _response(url: str, body: bytes, content_type: str, status: int = 200) -> FetchResponse:
    return FetchResponse(
        url=url,
        requested_url=url,
        status=status,
        headers={"Content-Type": content_type, "ETag": '"fixture"'},
        body=body,
        text=body.decode("utf-8", errors="replace"),
        wire_bytes=len(body),
        decoded_bytes=len(body),
        elapsed_seconds=0.12,
    )


def test_current_sitemap_projection_keeps_raw_join_urls_out_of_public_evidence():
    records, graph_urls = project_current_site_files(
        {
            "record_type": "coverage",
            "observed_at": "2026-09-25T12:00:00+00:00",
            "entries": [{"url": "https://example.com/private?token"}],
            "_graph_join_urls": [
                {"url": "https://example.com/private?token=secret", "source": "sitemap"},
            ],
            "validation_candidates": [{"candidate_type": "fixture"}],
        }
    )

    assert records[0]["record_type"] == "coverage"
    assert records[1]["record_type"] == "inventory"
    assert "_graph_join_urls" not in records[1]
    assert records[2] == {"candidate_type": "fixture", "record_type": "candidate"}
    assert graph_urls == [{"url": "https://example.com/private?token=secret", "source": "sitemap"}]


@pytest.mark.asyncio
async def test_collects_nested_sitemaps_and_never_fetches_robots_blocked_documents():
    root = f"{BASE}/sitemap-index.xml"
    child = f"{BASE}/nested.xml.gz"
    blocked = f"{BASE}/private-child.xml"
    root_xml = f"""<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>{child}</loc></sitemap>
      <sitemap><loc>{blocked}</loc></sitemap>
    </sitemapindex>""".encode()
    child_xml = f"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>{BASE}/en/a</loc><lastmod>2026-01-01</lastmod></url>
      <url><loc>{BASE}/en/a</loc></url>
      <url><loc>{BASE}/fr/b</loc><lastmod>not-a-date</lastmod></url>
      <url><loc>https://outside.example/page</loc></url>
    </urlset>""".encode()
    responses = {
        root: _response(root, root_xml, "application/xml"),
        child: _response(child, gzip.compress(child_xml), "application/gzip"),
        f"{BASE}/robots.txt": _response(
            f"{BASE}/robots.txt",
            f"User-agent: *\nDisallow: /private\nSitemap: {root}\n".encode(),
            "text/plain",
        ),
    }
    rules = _RobotsRules(
        "example.com",
        f"User-agent: *\nDisallow: /private\nSitemap: {root}\n",
        status=200,
    )
    engine = _Engine(responses, rules)
    result = await collect_current_site_files(
        engine,  # type: ignore[arg-type]
        seed_origins=[BASE],
        allowed_hosts=set(),
        historical_pages={f"{BASE}/en/a": {"final_status_code": 200, "overall_indexable": True}},
        max_sitemaps=10,
        max_urls=20,
        max_live_samples=0,
    )

    assert root in engine.fetched and child in engine.fetched
    assert blocked not in engine.fetched
    assert any(row.get("state") == "robots_disallowed_not_fetched" for row in result["documents"])
    entries = result["entries"]
    assert len(entries) == 4
    assert entries[0]["historical_crawl"] == "crawled"
    assert entries[2]["historical_crawl"] == "not_crawled_in_selected_run"
    assert entries[3]["admission_state"] == "not_admitted"
    graph_urls = result["_graph_join_urls"]
    assert isinstance(graph_urls, list)
    assert sum(row["url"] == f"{BASE}/en/a" for row in graph_urls) == 2
    assert {row["source"] for row in graph_urls} == {"sitemap"}
    assert not any(row["url"].startswith("https://outside.example/") for row in graph_urls)
    assert all("_raw_url" not in row for row in entries)
    assert not any(url.endswith("/en/a") or url.endswith("/fr/b") for url in engine.fetched)
    assert result["duplicate_sitemap_url_count"] == 1
    assert any(item["candidate_type"] == "duplicate_sitemap_url" for item in result["validation_candidates"])
    assert any(item["candidate_type"] == "sitemap_lastmod_review" for item in result["validation_candidates"])


@pytest.mark.asyncio
async def test_malformed_declaration_unavailable_child_and_host_boundary_are_retained():
    malformed = f"{BASE}/stray.xml"
    unavailable = f"{BASE}/missing.xml"
    outside = "https://outside.example/sitemap.xml"
    robots_text = f"User-agent: *\n{malformed}\nSitemap: {unavailable}\nSitemap: {outside}\n"
    rules = _RobotsRules("example.com", robots_text, status=200)
    engine = _Engine(
        {
            f"{BASE}/robots.txt": _response(f"{BASE}/robots.txt", robots_text.encode(), "text/plain"),
            malformed: _response(
                malformed,
                b"<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9' />",
                "application/xml",
            ),
            unavailable: _response(unavailable, b"missing", "text/plain", status=503),
        },
        rules,
    )

    result = await collect_current_site_files(
        engine,  # type: ignore[arg-type]
        seed_origins=[BASE],
        allowed_hosts=set(),
        historical_pages={},
        max_sitemaps=10,
        max_urls=20,
        max_live_samples=0,
    )

    assert malformed in engine.fetched
    assert unavailable in engine.fetched
    assert outside not in engine.fetched
    assert any(
        row.get("candidate_type") == "malformed_bare_sitemap_declaration" for row in result["validation_candidates"]
    )
    assert any(row.get("reason") == "host_out_of_scope" for row in result["rejected_sitemaps"])
    assert any(row.get("state") == "http_error" for row in result["documents"])
    assert result["complete"] is False


def test_site_file_scope_blocks_unlisted_origins_and_honours_manifest_delegate():
    scope = build_site_file_scope([BASE], {"www.example.com"})

    assert scope.decide(f"{BASE}/robots.txt").allowed is True
    assert scope.decide("https://www.example.com/sitemap.xml").allowed is True
    assert scope.decide("https://other.example/sitemap.xml").allowed is False
    assert scope.decide("https://user:secret@example.com/sitemap.xml").allowed is False


@pytest.mark.asyncio
async def test_sitemap_fanout_is_bounded_before_unbounded_children_are_queued():
    root = f"{BASE}/sitemap-index.xml"
    xml = f"""<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>{BASE}/a.xml</loc></sitemap>
      <sitemap><loc>{BASE}/b.xml</loc></sitemap>
      <sitemap><loc>{BASE}/c.xml</loc></sitemap>
    </sitemapindex>""".encode()
    rules = _RobotsRules("example.com", f"User-agent: *\nSitemap: {root}\n", status=200)
    engine = _Engine(
        {
            root: _response(root, xml, "application/xml"),
            f"{BASE}/robots.txt": _response(f"{BASE}/robots.txt", b"", "text/plain"),
        },
        rules,
    )
    result = await collect_current_site_files(
        engine,  # type: ignore[arg-type]
        seed_origins=[BASE],
        allowed_hosts=set(),
        historical_pages={},
        max_sitemaps=2,
        max_urls=20,
        max_live_samples=0,
    )

    assert engine.fetched.count(root) == 1
    assert result["complete"] is False
    assert len(engine.fetched) <= 2
    assert any(row["reason"] == "max_sitemaps_budget" for row in result["rejected_sitemaps"])


def _cut(url: str, body: bytes, content_type: str) -> FetchResponse:
    response = _response(url, body, content_type)
    response.body_truncated = True
    return response


_URLSET = (
    b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>'
    + f"{BASE}/a".encode()
    + b"</loc></url></urlset>"
)
_INDEX = (
    b'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>'
    + f"{BASE}/child.xml".encode()
    + b"</loc></sitemap></sitemapindex>"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("skipped_by_engine", [True, False])
@pytest.mark.parametrize(
    ("name", "body", "content_type"),
    [
        ("map.txt", f"{BASE}/a\n".encode(), "text/plain"),
        ("map.xml.gz", gzip.compress(_URLSET), "application/gzip"),
        ("index.xml", _INDEX, "application/xml"),
    ],
)
async def test_a_truncated_sitemap_is_recorded_and_never_complete(skipped_by_engine, name, body, content_type):
    url = f"{BASE}/{name}"
    rules = _RobotsRules("example.com", f"User-agent: *\nSitemap: {url}\n", status=200)
    missing = {path: _response(path, b"", "text/plain", status=404) for path in discover_sitemap_paths(BASE)}
    response = "truncated:max_response_bytes" if skipped_by_engine else _cut(url, body, content_type)
    result = await collect_current_site_files(
        _Engine({**missing, url: response}, rules),  # type: ignore[arg-type]
        seed_origins=[BASE],
        allowed_hosts=set(),
        historical_pages={},
        max_live_samples=0,
    )
    document = next(row for row in result["documents"] if row["url"] == url)
    assert document["state"] == "truncated" and result["complete"] is False
    assert result["entries"] == []


@pytest.mark.asyncio
async def test_a_truncated_robots_txt_is_recorded_and_the_collection_is_incomplete():
    async def fetch(url: str, _purpose: str) -> FetchResponse:
        return _cut(url, b"User-agent: *\n", "text/plain")

    engine = _Engine({}, _RobotsRules("example.com", "", status=200))
    engine._robots = RobotsPolicyCache(CrawlConfig(), fetch_response=fetch)
    result = await collect_current_site_files(
        engine,  # type: ignore[arg-type]
        seed_origins=[BASE],
        allowed_hosts=set(),
        historical_pages={},
        max_live_samples=0,
    )
    assert result["robots_documents"][0]["truncated"] is True
    assert result["complete"] is False


async def _serve(routes: dict[str, tuple[bytes, str]], **headers: str) -> TestServer:
    app = web.Application()
    for path, (body, content_type) in routes.items():

        async def handler(_request, body=body, content_type=content_type):
            return web.Response(body=body, content_type=content_type, headers=headers)

        app.router.add_get(path, handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


_BINARY = "application/octet-stream"


def _local_config(guard: str, **changes) -> CrawlConfig:
    if guard != "off":
        changes.update(allow_private_network=True, allow_network_cidrs=("127.0.0.0/8",))
    return CrawlConfig(destination_guard=guard, **changes)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_class", [AiohttpBackend, CurlCffiBackend])
async def test_a_sniffed_body_says_it_was_cut_and_a_site_file_purpose_reads_it_whole(backend_class):
    body = b"x" * 2000
    server = await _serve({"/map": (body, _BINARY), "/tiny": (b"x" * 256, _BINARY)})
    backend = backend_class(CrawlConfig(destination_guard="off"))
    try:
        page = await backend.fetch(str(server.make_url("/map")))
        assert len(page.body) <= 256 and page.body_truncated is True and page.body_sniffed is True
        tiny = await backend.fetch(str(server.make_url("/tiny")))
        assert tiny.body_truncated is False and tiny.body_sniffed is False
        for purpose in ("sitemap", "robots"):
            whole = await backend.fetch_for_purpose(str(server.make_url("/map")), purpose)
            assert whole.body == body and whole.body_truncated is False
        # The purpose does not leak into the next page fetch.
        assert (await backend.fetch(str(server.make_url("/map")))).body_sniffed is True
    finally:
        await backend.close()
        await server.close()


@pytest.mark.asyncio
async def test_an_extensionless_binary_sitemap_is_collected_whole():
    locs = [f"http://127.0.0.1/page-{number}" for number in range(40)]
    xml = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    body = f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{xml}</urlset>'.encode()
    server = await _serve({"/map": (body, _BINARY)})
    origin = str(server.make_url("")).rstrip("/")
    engine = CrawlEngine(CrawlConfig(destination_guard="off"))
    try:
        response = await engine._bounded_fetch_response(f"{origin}/map")
        assert response is not None and response.body == body
    finally:
        await engine.close()
        await server.close()


@pytest.mark.asyncio
async def test_a_sniffed_binary_page_does_not_count_as_a_truncated_document():
    server = await _serve({"/report.pdf": (b"%PDF" + b"x" * 2000, "application/pdf")})
    engine = CrawlEngine(_local_config("pinned", challenge_escalate_to_browser=False))
    try:
        result = await engine.crawl(str(server.make_url("/report.pdf")))
    finally:
        await engine.close()
        await server.close()
    assert result.status == 200 and result.body_truncated is False and result.skip_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["off", "resolver"])
@pytest.mark.parametrize("compressed", [False, True])
async def test_robots_txt_is_capped_after_decoding(guard, compressed, caplog):
    body = b"User-agent: *\nDisallow: /a\n" + b"#" * 600_000
    headers = {"Content-Encoding": "gzip"} if compressed else {}
    server = await _serve({"/robots.txt": (gzip.compress(body) if compressed else body, "text/plain")}, **headers)
    config = _local_config(guard, max_response_bytes=1_000)
    engine = CrawlEngine(config)
    origin = str(server.make_url("")).rstrip("/")
    try:
        decision = await engine._robots.check(str(server.make_url("/b")))
    finally:
        await engine.close()
        await server.close()
    assert decision.allowed is False
    assert engine._robots.truncated_origins == {origin}
    assert "is over the" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["off", "resolver"])
async def test_robots_txt_up_to_500_kib_is_parsed_whatever_the_response_limit(guard):
    body = b"User-agent: *\n" + b"#" * 500_000 + b"\nDisallow: /a\n"
    server = await _serve({"/robots.txt": (body, _BINARY)})
    config = _local_config(guard, max_response_bytes=1_000)
    engine = CrawlEngine(config)
    try:
        blocked = await engine._robots.check(str(server.make_url("/a")))
        allowed = await engine._robots.check(str(server.make_url("/b")))
    finally:
        await engine.close()
        await server.close()
    assert blocked.allowed is False and allowed.allowed is True


@pytest.mark.asyncio
async def test_the_policy_read_path_takes_a_gzipped_sitemap_whole():
    """The path ``technical-audit`` uses (pinned destination guard)."""
    body = b"x" * 2000

    async def handler(_request):
        return web.Response(body=body, content_type="application/gzip")

    app = web.Application()
    app.router.add_get("/sitemap.xml.gz", handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(server.make_url("/sitemap.xml.gz")) as response:
                with fetch_purpose("sitemap"):
                    read, _, _, truncated, _ = await _read_budgeted_body(
                        response,
                        budget=None,
                        reservation=None,
                        max_response_bytes=10_000,
                        content_type="application/gzip",
                    )
    finally:
        await server.close()
    assert read == body and truncated is False


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_class", [AiohttpBackend, CurlCffiBackend])
async def test_a_chunked_binary_body_after_a_redirect_is_marked_or_read_whole(backend_class):
    """A first chunk under the sniff size says nothing about what follows it."""

    async def moved(_request):
        raise web.HTTPFound("/map")

    async def chunked(request):
        response = web.StreamResponse(headers={"content-type": _BINARY})
        await response.prepare(request)
        for _ in range(4):
            await response.write(b"x" * 100)
            await asyncio.sleep(0.02)
        await response.write_eof()
        return response

    app = web.Application()
    app.router.add_get("/start", moved)
    app.router.add_get("/map", chunked)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    backend = backend_class(CrawlConfig(destination_guard="off"))
    try:
        url = str(server.make_url("/start"))
        page = await backend.fetch(url)
        assert len(page.body) <= 256 and page.body_truncated is True and page.body_sniffed is True
        for purpose in ("sitemap", "robots"):
            whole = await backend.fetch_for_purpose(url, purpose)
            assert whole.body == b"x" * 400 and whole.body_truncated is False
    finally:
        await backend.close()
        await server.close()


def _urlset_of(*locs: str) -> bytes:
    body = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'.encode()


def _redirected(source: str, target: str, body: bytes) -> FetchResponse:
    response = _response(target, body, "application/xml")
    response.requested_url = source
    response.redirect_chain = [{"url": source, "status": 301}]
    return response


async def _collect(responses, robots_sitemaps=(), **bounds):
    rules = _RobotsRules(
        "example.com", "User-agent: *\n" + "".join(f"Sitemap: {url}\n" for url in robots_sitemaps), status=200
    )
    missing = {path: _response(path, b"", "text/plain", status=404) for path in discover_sitemap_paths(BASE)}
    return await collect_current_site_files(
        _Engine({**missing, **responses}, rules),  # type: ignore[arg-type]
        seed_origins=[BASE],
        allowed_hosts=set(),
        historical_pages={},
        max_live_samples=0,
        **bounds,
    )


_MAIN = f"{BASE}/sitemap.xml"
_LOCS = (f"{BASE}/a", f"{BASE}/b", f"{BASE}/c")


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [True, False])
async def test_paths_redirecting_to_a_sitemap_read_it_once(declared):
    body = _urlset_of(*_LOCS)
    index, wordpress = f"{BASE}/sitemap_index.xml", f"{BASE}/wp-sitemap.xml"
    responses = {_MAIN: _response(_MAIN, body, "application/xml")}
    responses.update({url: _redirected(url, _MAIN, body) for url in (index, wordpress)})
    # The caps allow exactly one copy.
    result = await _collect(responses, [wordpress] if declared else [], max_urls=4)

    assert result["sitemap_entry_count"] == 3 and result["duplicate_sitemap_url_count"] == 0
    assert result["complete"] is True
    [document] = [row for row in result["documents"] if row["state"] == "parsed"]
    assert document["final_url"] == _MAIN
    # The declared route is read first, ahead of the guessed paths.
    assert document["url"] == (wordpress if declared else _MAIN)
    assert document["discovery_source"] == ("robots_declared" if declared else "well_known_path")
    assert {row["url"] for row in document["aliases"]} == ({_MAIN, index} if declared else {index})


@pytest.mark.asyncio
async def test_aliases_do_not_use_up_the_sitemap_budget():
    body = _urlset_of(f"{BASE}/a")
    first, second = f"{BASE}/one.xml", f"{BASE}/two.xml"
    other = f"{BASE}/other.xml"
    responses = {
        first: _response(first, body, "application/xml"),
        second: _redirected(second, first, body),
        other: _response(other, _urlset_of(f"{BASE}/z"), "application/xml"),
    }
    result = await _collect(responses, [first, second, other], max_sitemaps=2)
    assert [row["url"] for row in result["entries"]] == [f"{BASE}/a", f"{BASE}/z"]


@pytest.mark.asyncio
async def test_identical_copies_at_guessed_paths_are_read_once():
    body = _urlset_of(*_LOCS)
    copy = f"{BASE}/wp-sitemap.xml"
    responses = {url: _response(url, body, "application/xml") for url in (_MAIN, copy)}
    result = await _collect(responses)
    assert result["sitemap_entry_count"] == 3 and result["duplicate_sitemap_url_count"] == 0


@pytest.mark.asyncio
async def test_identical_files_that_are_both_declared_are_still_two_files():
    body = _urlset_of(f"{BASE}/a")
    first, second = f"{BASE}/one.xml", f"{BASE}/two.xml"
    result = await _collect({url: _response(url, body, "application/xml") for url in (first, second)}, [first, second])
    assert result["duplicate_sitemap_url_count"] == 1


@pytest.mark.asyncio
async def test_a_declared_index_child_is_preferred_to_a_guessed_path():
    index, child = f"{BASE}/index.xml", f"{BASE}/child.xml"
    body = _urlset_of(f"{BASE}/a")
    index_body = (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<sitemap><loc>{child}</loc></sitemap></sitemapindex>"
    ).encode()
    responses = {
        index: _response(index, index_body, "application/xml"),
        child: _response(child, body, "application/xml"),
        _MAIN: _response(_MAIN, body, "application/xml"),
    }
    result = await _collect(responses, [index])
    [entry] = result["entries"]
    assert entry["source_sitemap"] == child


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_class", [AiohttpBackend, CurlCffiBackend])
async def test_a_cut_by_the_configured_limit_is_not_called_a_sniff(backend_class):
    server = await _serve({"/file": (b"x" * 2000, _BINARY)})
    backend = backend_class(CrawlConfig(destination_guard="off", max_response_bytes=100))
    try:
        response = await backend.fetch(str(server.make_url("/file")))
        assert len(response.body) == 100 and response.body_truncated is True
        assert response.body_sniffed is False
    finally:
        await backend.close()
        await server.close()


@pytest.mark.asyncio
async def test_the_policy_path_does_not_call_a_configured_cut_a_sniff():
    server = await _serve({"/file": (b"x" * 2000, _BINARY)})
    backend = AiohttpBackend(_local_config("pinned", max_response_bytes=100, challenge_escalate_to_browser=False))
    try:
        response = await backend.fetch_for_purpose(str(server.make_url("/file")), "initial")
        assert response.body_truncated is True and response.body_sniffed is False
    finally:
        await backend.close()
        await server.close()


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("text/html; Charset=ISO-8859-1", "café"),
        ('text/html; CHARSET="iso-8859-1"; x=y', "café"),
        ("text/html; charset=no-such-codec", "caf\ufffd"),
        ("text/html; charset=hex", "caf\ufffd"),
        ("text/html; charset=", "caf\ufffd"),
    ],
)
def test_the_charset_parameter_is_read_in_any_case_and_quoting(content_type, expected):
    assert _decode_body(b"caf\xe9", content_type) == expected


def _index_of(*children: str) -> bytes:
    body = "".join(f"<sitemap><loc>{child}</loc></sitemap>" for child in children)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</sitemapindex>'.encode()


_OTHER = f"{BASE}/main.xml"
_INDEXED = f"{BASE}/index.xml"
_HTML = b"<!doctype html><html><head><title>Home</title></head><body>Welcome</body></html>"


def _findings(result: dict[str, object]) -> dict[str, str]:
    records, _ = project_current_site_files(result)
    check = current_site_checks(records)["sitemap-integrity"]
    return {str(row["url"]): str(row["problem"]) for row in check.evidence}


# Every way a sitemap can be found, against every answer it can give. Each row is
# (locations read, substring of the finding or None, collection complete).
_BOTH = ["/m", "/t"]
_MAIN_ONLY = ["/m"]
_MATRIX = {
    ("declared", "own"): (_BOTH, None, True),
    ("listed", "own"): (_BOTH, None, True),
    ("guessed", "own"): (_BOTH, None, True),
    ("declared", "redirect"): (_MAIN_ONLY, None, True),
    ("listed", "redirect"): (_MAIN_ONLY, None, True),
    ("guessed", "redirect"): (_MAIN_ONLY, None, True),
    ("declared", "copy"): (["/m", "/m"], "two different sitemap files", True),
    ("listed", "copy"): (["/m", "/m"], "two different sitemap files", True),
    ("guessed", "copy"): (_MAIN_ONLY, None, True),
    ("declared", "html"): (_MAIN_ONLY, "HTML page", False),
    ("listed", "html"): (_MAIN_ONLY, "HTML page", False),
    ("guessed", "html"): (_MAIN_ONLY, None, True),
    ("declared", "404"): (_MAIN_ONLY, "HTTP 404", False),
    ("listed", "404"): (_MAIN_ONLY, "HTTP 404", False),
    ("guessed", "404"): (_MAIN_ONLY, None, True),
    ("declared", "untested"): (_MAIN_ONLY, None, False),
    ("listed", "untested"): (_MAIN_ONLY, None, False),
    ("guessed", "untested"): (_MAIN_ONLY, None, False),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("found_by", "answer"), list(_MATRIX))
async def test_every_way_of_finding_a_sitemap_against_every_answer(found_by, answer):
    locations, finding, complete = _MATRIX[found_by, answer]
    target = f"{BASE}/sitemap_index.xml" if found_by == "guessed" else f"{BASE}/target.xml"
    main = _urlset_of(f"{BASE}/m")
    replies = {
        "own": _response(target, _urlset_of(f"{BASE}/t"), "application/xml"),
        "redirect": _redirected(target, _OTHER, main),
        "copy": _response(target, main, "application/xml"),
        "html": _response(target, _HTML, "text/html"),
        "404": _response(target, b"gone", "text/plain", status=404),
        "untested": _response(target, b"busy", "text/plain", status=503),
    }
    responses = {_OTHER: _response(_OTHER, main, "application/xml"), target: replies[answer]}
    declared = [_OTHER]
    if found_by == "declared":
        declared.append(target)
    elif found_by == "listed":
        declared.append(_INDEXED)
        responses[_INDEXED] = _response(_INDEXED, _index_of(target), "application/xml")

    result = await _collect(responses, declared)

    assert [row["url"].removeprefix(BASE) for row in result["entries"]] == locations
    assert result["complete"] is complete
    findings = _findings(result)
    if finding is None:
        assert findings == {}
    else:
        [problem] = findings.values()
        assert finding in problem
    copies = [copy["url"] for row in result["documents"] for copy in row.get("identical_copies", [])]
    assert copies == ([target] if (found_by, answer) == ("guessed", "copy") else [])


@pytest.mark.asyncio
async def test_identical_copies_are_shown_in_the_check_output():
    body = _urlset_of(*_LOCS)
    copy = f"{BASE}/sitemap_index.xml"
    result = await _collect({url: _response(url, body, "application/xml") for url in (_MAIN, copy)})
    records, _ = project_current_site_files(result)
    check = current_site_checks(records)["sitemap-integrity"]
    assert "Identical copies at undeclared paths, counted once (1)" in check.interpretation
    assert copy in check.interpretation
    assert {"identical_copies_at_undeclared_paths": 1, "urls": [copy]} in check.verified_evidence


@pytest.mark.asyncio
async def test_a_guessed_copy_read_first_gives_way_to_the_listed_file():
    """The listed file is only discovered after the guessed one has been read."""
    child, index = f"{BASE}/child.xml", f"{BASE}/sitemap_index.xml"
    body = _urlset_of(f"{BASE}/a")
    responses = {
        _MAIN: _response(_MAIN, body, "application/xml"),
        index: _response(index, _index_of(child), "application/xml"),
        child: _response(child, body, "application/xml"),
    }
    result = await _collect(responses)
    [entry] = result["entries"]
    assert entry["source_sitemap"] == child


@pytest.mark.asyncio
async def test_a_guessed_path_that_turns_out_to_be_listed_is_judged_as_listed():
    index = f"{BASE}/sitemap_index.xml"
    result = await _collect({index: _response(index, _index_of(_MAIN), "application/xml")})
    assert "HTTP 404" in _findings(result)[_MAIN] and result["complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"Not found", b"<broken"])
async def test_a_guessed_path_that_is_neither_html_nor_a_sitemap_stays_incomplete(body):
    text = f"{BASE}/sitemap.txt"
    result = await _collect({text: _response(text, body, "text/plain")})
    assert result["complete"] is False


@pytest.mark.asyncio
async def test_a_huge_index_is_bounded_and_quick():
    body = _index_of(*(f"{BASE}/child-{number}.xml" for number in range(50_000)))
    started = time.monotonic()
    result = await _collect({_MAIN: _response(_MAIN, body, "application/xml")}, [_MAIN], max_sitemaps=20)
    assert time.monotonic() - started < 10
    assert result["complete"] is False
    assert len(result["rejected_sitemaps"]) <= 5 and len(result["documents"]) <= 40
    omitted = sum(row.get("omitted_count", 1) for row in result["rejected_sitemaps"])
    assert omitted >= 49_900


@pytest.mark.asyncio
async def test_files_that_differ_only_past_the_url_cap_are_not_merged():
    copy = f"{BASE}/sitemap_index.xml"
    responses = {
        _MAIN: _response(_MAIN, _urlset_of(*_LOCS), "application/xml"),
        copy: _response(copy, _urlset_of(*_LOCS, f"{BASE}/extra"), "application/xml"),
    }
    result = await _collect(responses, max_urls=2)
    assert not any(row.get("identical_copies") for row in result["documents"])


@pytest.mark.asyncio
async def test_overflow_counts_references_and_indexes_release_their_children(monkeypatch):
    documents = []
    parse = SitemapParser.parse

    def capture(self, *args):
        documents.append(parse(self, *args))
        return documents[-1]

    monkeypatch.setattr(SitemapParser, "parse", capture)
    kids = [f"{BASE}/kid-{number}.xml" for number in range(6)]
    result = await _collect(
        {url: _response(url, _index_of(*kids), "application/xml") for url in (_MAIN, _OTHER)},
        [_MAIN, _OTHER],
        max_sitemaps=2,
    )

    assert documents and all(document.children == [] for document in documents)
    assert [row["child_count"] for row in result["documents"] if row["url"] == _MAIN] == [6]
    # Four admitted, two turned away from each index: four references, not two files.
    overflow = [row for row in result["rejected_sitemaps"] if row["reason"] == "max_sitemaps_budget"]
    assert overflow[0]["omitted_count"] >= 4 + 4
    records, _ = project_current_site_files(result)
    check = current_site_checks(records)["sitemap-integrity"]
    assert "sitemap references omitted (max_sitemaps_budget)" in check.interpretation


@pytest.mark.asyncio
async def test_sitemaps_differing_only_by_query_value_stay_two_files():
    english, french = f"{BASE}/sitemap.xml?lang=en", f"{BASE}/sitemap.xml?lang=fr"
    page = f"{BASE}/a"
    result = await _collect(
        {url: _response(url, _urlset_of(page), "application/xml") for url in (english, french)},
        [english, french],
    )
    findings = _findings(result)
    assert findings == {page: "listed in two different sitemap files"}

    broken = await _collect(
        {url: _response(url, b"<urlset", "application/xml") for url in (english, french)}, [english, french]
    )
    records, _ = project_current_site_files(broken)
    rows = current_site_checks(records)["sitemap-integrity"].evidence
    assert [row["problem"] for row in rows] == ["sitemap file does not parse"] * 2
    assert rows[0]["url"] == rows[1]["url"]
    assert rows[0]["url_digest_sha256"] != rows[1]["url_digest_sha256"]
    assert "=en" not in str(rows) and "=fr" not in str(rows)


@pytest.mark.asyncio
async def test_query_variants_keep_their_own_aliases_and_page_rows():
    english, french = f"{BASE}/sitemap.xml?lang=en", f"{BASE}/sitemap.xml?lang=fr"
    pages = (f"{BASE}/p?id=1", f"{BASE}/p?id=2")
    body = _urlset_of(*pages).replace(b"</loc>", b"</loc><lastmod>not-a-date</lastmod>")
    result = await _collect(
        {english: _response(english, body, "application/xml"), french: _redirected(french, english, body)},
        [english, french],
    )
    read = [row for row in result["documents"] if row["state"] == "parsed"]
    assert len(read) == 1 and len(read[0]["aliases"]) == 1
    assert len({row["url_digest_sha256"] for row in result["entries"]}) == 2

    records, _ = project_current_site_files(result)
    check = current_site_checks(records)["sitemap-integrity"]
    # Two pages that display the same stay two findings.
    assert [row["problem"] for row in check.evidence] == ["lastmod is malformed"] * 2
    assert len({row["url_digest_sha256"] for row in check.evidence}) == 2


@pytest.mark.asyncio
async def test_every_occurrence_has_its_lastmod_checked():
    page = f"{BASE}/a"
    body = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{page}</loc></url><url><loc>{page}</loc><lastmod>not-a-date</lastmod></url></urlset>"
    ).encode()
    result = await _collect({_MAIN: _response(_MAIN, body, "application/xml")}, [_MAIN])

    assert "lastmod is malformed" in _findings(result)[page]
