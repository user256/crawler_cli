from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
import os

import pytest
import pytest_asyncio
from aiohttp import web

from crawler_cli import destination_proxy
from crawler_cli.audit_render_probes import MOBILE_VIEWPORT, PageProbe, collect_render_observations
from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.auth import AuthConfig
from crawler_cli.backends import PlaywrightBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.compare_renders import compare_rendered_result
from crawler_cli.cookies import Cookie
from crawler_cli.engine import CrawlEngine
from crawler_cli.extract import extract_page_data
from test_audit_probe_redirects import paths, scope, server


pytestmark = pytest.mark.playwright_smoke

_BASIC_USERNAME = "ticket097"
_BASIC_PASSWORD = "smoke-secret"
_EXPECTED_AUTH = "Basic " + base64.b64encode(f"{_BASIC_USERNAME}:{_BASIC_PASSWORD}".encode("utf-8")).decode("ascii")


@dataclass(slots=True)
class SmokeSite:
    host: str
    port: int
    api_checks: list[dict[str, bool]] = field(default_factory=list)

    @property
    def auth_domain(self) -> str:
        return f"{self.host}:{self.port}"

    def url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"


def _authorized(request: web.Request) -> bool:
    return request.headers.get("Authorization") == _EXPECTED_AUTH


@pytest_asyncio.fixture
async def playwright_smoke_site(unused_tcp_port: int) -> SmokeSite:
    site = SmokeSite(host="127.0.0.1", port=unused_tcp_port)

    async def redirect_auth(request: web.Request) -> web.StreamResponse:
        if not _authorized(request):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="ticket-097"'})
        raise web.HTTPFound("/spa")

    async def spa(request: web.Request) -> web.Response:
        if not _authorized(request):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="ticket-097"'})
        html = """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <title>Ticket 097 smoke</title>
    <style>
      #background-image { width: 80px; height: 40px; background-image: url('/hero.svg?source=background'); }
    </style>
  </head>
  <body>
    <main id="root">loading</main>
    <img id="hero-image" src="/hero.svg?source=img" width="32" height="16" style="width:96px;height:48px" />
    <div id="background-image"></div>
    <script>
      (async () => {
        const root = document.getElementById('root');
        root.textContent = 'booting';
        await new Promise((resolve) => setTimeout(resolve, 50));
        const response = await fetch('/api/data', { credentials: 'include' });
        const payload = await response.json();
        if (!response.ok) {
          root.textContent = 'error';
          return;
        }
        document.title = 'Ticket 097 ready';
        root.textContent = payload.message;
        const ready = document.createElement('div');
        ready.className = 'app-ready';
        ready.dataset.auth = String(payload.auth_ok);
        ready.dataset.cookie = String(payload.cookie_ok);
        ready.textContent = payload.message;
        document.body.appendChild(ready);
        const link = document.createElement('a');
        link.href = '/hydrated';
        link.textContent = 'Hydrated link';
        document.body.appendChild(link);
        requestAnimationFrame(() => {
          document.body.style.paddingTop = '1px';
        });
      })();
    </script>
    <div aria-hidden="true" style="height: 1800px"></div>
    <div id="lazy-sentinel"></div>
    <script>
      new IntersectionObserver((entries, observer) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        const link = document.createElement('a');
        link.href = '/scroll-revealed';
        link.textContent = 'Scroll revealed link';
        document.body.appendChild(link);
        observer.disconnect();
      }).observe(document.getElementById('lazy-sentinel'));
    </script>
  </body>
</html>
"""
        return web.Response(text=html, content_type="text/html")

    async def api_data(request: web.Request) -> web.Response:
        auth_ok = _authorized(request)
        cookie_ok = "session=ticket-097" in request.headers.get("Cookie", "")
        site.api_checks.append({"auth_ok": auth_ok, "cookie_ok": cookie_ok})
        await asyncio.sleep(0.15)
        payload = {
            "message": "Rendered smoke path",
            "auth_ok": auth_ok,
            "cookie_ok": cookie_ok,
        }
        if not auth_ok:
            return web.json_response(payload, status=401)
        if not cookie_ok:
            return web.json_response(payload, status=400)
        return web.json_response(payload)

    async def ok_page(_request: web.Request) -> web.Response:
        return web.Response(text="<html><body><h1>Recovered</h1></body></html>", content_type="text/html")

    async def hero_image(_request: web.Request) -> web.Response:
        return web.Response(
            text='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="16"></svg>',
            content_type="image/svg+xml",
        )

    async def hang(_request: web.Request) -> web.Response:
        await asyncio.sleep(2.0)
        return web.Response(text="<html><body>too late</body></html>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/redirect-auth", redirect_auth)
    app.router.add_get("/spa", spa)
    app.router.add_get("/api/data", api_data)
    app.router.add_get("/hero.svg", hero_image)
    app.router.add_get("/ok", ok_page)
    app.router.add_get("/hang", hang)

    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, site.host, site.port)
    await server.start()
    try:
        yield site
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_crawl_engine_real_playwright_smoke(playwright_smoke_site: SmokeSite) -> None:
    config = CrawlConfig(
        backend="playwright",
        # Loopback fixture server; browser URL interception has its own suite.
        destination_guard="off",
        timeout_seconds=5.0,
        playwright_network_idle_timeout_seconds=1.0,
        playwright_wait_for_selector=".app-ready",
        playwright_wait_for_selector_timeout_seconds=2.0,
        max_requests_per_context=1,
        collect_web_vitals=True,
        discover_render_urls=True,
        capture_render_baseline=True,
        capture_render_link_states=True,
        capture_render_image_layout=True,
        playwright_executable_path=os.environ.get("CRAWLER_CLI_TEST_CHROMIUM_EXECUTABLE", ""),
        auth=AuthConfig(
            auth_type="basic",
            username=_BASIC_USERNAME,
            password=_BASIC_PASSWORD,
            domain=playwright_smoke_site.auth_domain,
        ),
        scoped_cookies=[
            Cookie(
                name="session",
                value="ticket-097",
                domain=playwright_smoke_site.host,
                path="/",
            )
        ],
    )
    engine = CrawlEngine(config)
    backend = engine.backend
    assert isinstance(backend, PlaywrightBackend)

    try:
        first = await engine.crawl(playwright_smoke_site.url("/redirect-auth"))
        recycled_context = backend._context
        second = await engine.crawl(playwright_smoke_site.url("/redirect-auth?run=2"))
        next_recycled_context = backend._context
    finally:
        await backend.close()

    assert first.status == 200
    assert first.fetch_backend == "playwright"
    # Authenticated redirects navigate natively: the crawl records where the
    # browser ended up and how it got there (it used to report the requested URL).
    assert first.final_url == playwright_smoke_site.url("/spa")
    assert first.redirect_chain == [{"url": playwright_smoke_site.url("/redirect-auth"), "status": 302}]
    assert first.raw_html is not None and "Rendered smoke path" in first.raw_html
    assert first.render_raw_html is not None and "loading" in first.render_raw_html
    assert first.extracted is not None and "Rendered smoke path" in first.extracted.text
    assert first.browser_runtime is not None
    assert first.browser_runtime.provider == "chromium"
    assert first.ttfb_seconds is not None and first.ttfb_seconds >= 0
    assert first.total_duration_seconds is not None and first.total_duration_seconds >= first.ttfb_seconds
    assert first.lcp_ms is None or first.lcp_ms >= 0
    assert first.cls is None or first.cls >= 0
    assert first.inp_ms is None or first.inp_ms >= 0
    assert any(
        candidate.source_kind == "render_dom" and candidate.url == playwright_smoke_site.url("/hydrated")
        for candidate in first.render_url_candidates
    )
    parity = compare_rendered_result(first)
    assert parity.state == "complete"
    assert parity.raw is not None and parity.raw.title == "Ticket 097 smoke"
    assert parity.rendered is not None and parity.rendered.title == "Ticket 097 ready"
    assert any(finding.code == "metadata_render_dependency" for finding in parity.findings)
    assert any(finding.code == "internal_links_added_after_render" for finding in parity.findings)
    assert first.render_link_capture is not None
    assert first.render_link_capture["state"] == "complete"
    assert first.render_link_capture["controls_activated"] is False
    assert any(
        row.get("href") == playwright_smoke_site.url("/scroll-revealed")
        and row.get("capture_phase") == "after_bounded_scroll"
        and row.get("reveal_state") == "scroll_revealed"
        for row in first.render_link_observations
    )
    assert first.render_image_capture is not None
    assert first.render_image_capture["state"] == "complete"
    hero_image = next(row for row in first.render_image_observations if row.get("source_kind") == "img")
    assert (hero_image["natural_width"], hero_image["natural_height"]) == (32, 16)
    assert (hero_image["display_width"], hero_image["display_height"]) == (96, 48)
    assert hero_image["width_attribute"] == "32"
    assert any(row.get("source_kind") == "css_background" for row in first.render_image_observations)
    assert any(
        candidate.source_kind == "render_network"
        and candidate.url == playwright_smoke_site.url("/api/data")
        and candidate.outcome == "finished"
        and candidate.status == 200
        for candidate in first.render_url_candidates
    )

    assert second.status == 200
    assert recycled_context is not None
    assert next_recycled_context is not None
    assert recycled_context is not next_recycled_context

    assert playwright_smoke_site.api_checks
    assert all(check["auth_ok"] for check in playwright_smoke_site.api_checks)
    assert all(check["cookie_ok"] for check in playwright_smoke_site.api_checks)

    assert backend._context is None
    assert backend._browser is None
    assert backend._playwright is None
    assert backend._active_pages == 0
    assert not backend._tracked_browser_pids


@pytest.mark.asyncio
async def test_playwright_backend_recovers_after_timeout_and_cleans_up(playwright_smoke_site: SmokeSite) -> None:
    backend = PlaywrightBackend(
        CrawlConfig(
            backend="playwright",
            # Loopback fixture server; see the note above.
            destination_guard="off",
            timeout_seconds=0.2,
            playwright_network_idle_timeout_seconds=0.0,
            playwright_executable_path=os.environ.get("CRAWLER_CLI_TEST_CHROMIUM_EXECUTABLE", ""),
        )
    )

    try:
        with pytest.raises(Exception):
            await backend.fetch(playwright_smoke_site.url("/hang"))

        assert backend._active_pages == 0

        backend.config.timeout_seconds = 2.0
        recovered = await backend.fetch(playwright_smoke_site.url("/ok"))
        assert recovered.status == 200
        assert "Recovered" in recovered.text
    finally:
        await backend.close()

    assert backend._context is None
    assert backend._browser is None
    assert backend._playwright is None
    assert backend._active_pages == 0
    assert not backend._tracked_browser_pids


@pytest.mark.asyncio
async def test_audit_render_probes_measure_a_real_page(unused_tcp_port: int) -> None:
    """Ticket 409: the render-trace and mobile-render page scripts run in Chromium."""

    async def root(_request: web.Request) -> web.Response:
        return web.Response(
            content_type="text/html",
            text="""<!doctype html><html><head><link rel="preconnect" href="https://hint.invalid"></head>
<body><main><h1>Three plain words</h1><p id="out"></p></main>
<div style="position:fixed;inset:0;background:#000c">We use cookies</div>
<script>fetch('/api').then((r) => r.text()).then(() => { out.textContent = 'and two'; });</script></body></html>""",
        )

    async def api(_request: web.Request) -> web.Response:
        return web.json_response({}, headers={"Cache-Control": "no-store"})

    app = web.Application()
    app.router.add_get("/", root)
    app.router.add_get("/api", api)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    url = f"http://127.0.0.1:{unused_tcp_port}/"
    records = {}
    try:
        for mobile in (False, True):
            engine = CrawlEngine(
                CrawlConfig(
                    backend="playwright",
                    allow_private_network=True,
                    allow_network_cidrs=("127.0.0.0/8",),
                    capture_render_baseline=True,
                    collect_web_vitals=True,
                    playwright_executable_path=os.environ.get("CRAWLER_CLI_SMOKE_CHROMIUM", ""),
                )
            )
            try:
                collected = await collect_render_observations(
                    engine, PageProbe(mobile=mobile), [(url, "home")], eligible_count=1, max_pages=1
                )
            finally:
                await engine.close()
            assert collected["coverage_state"] == "complete", collected["records"]
            records[mobile] = collected["records"][0]
    finally:
        await runner.cleanup()
    assert records[False]["api_request_count"] == 1
    assert records[False]["uncacheable_api_urls"] == [f"{url}api"]
    assert records[False]["preconnect_origins"] == ["https://hint.invalid"]
    assert records[False]["lcp_element"]["type"] == "text"
    assert records[True]["overlay_viewport_share"] == 1
    assert records[True]["overlay_kind"] == "cookie-consent"
    assert records[True]["rendered_primary_words"] > records[True]["raw_primary_words"]


def _render_engine(predicate=None) -> CrawlEngine:
    return CrawlEngine(
        CrawlConfig(
            backend="playwright",
            allow_private_network=True,
            allow_network_cidrs=("127.0.0.1/32",),
            same_host_only=False,
            rate_limit_per_second=0.0,
            capture_render_baseline=True,
            scope_predicate=predicate,
            playwright_executable_path=os.environ.get("CRAWLER_CLI_SMOKE_CHROMIUM", ""),
        )
    )


async def _render_one(engine: CrawlEngine, url: str, *, mobile: bool) -> dict:
    try:
        collected = await collect_render_observations(
            engine, PageProbe(mobile=mobile), [(url, "home")], eligible_count=1, max_pages=1
        )
    finally:
        await engine.close()
    return collected["records"][0]


_MOVES = {
    "http": lambda url: (302, "", url),
    "meta": lambda url: (200, f'<meta http-equiv="refresh" content="0;url={url}">', ""),
    "script": lambda url: (200, f"<script>location.href = '{url}'</script>", ""),
    "late-script": lambda url: (200, f"<script>setTimeout(() => location.assign('{url}'), 100)</script>", ""),
    "popup": lambda url: (200, f"<main>stay</main><script>window.open('{url}')</script>", ""),
    "blank-link": lambda url: (
        200,
        f'<main>stay<a id=a target=_blank href="{url}">x</a></main><script>a.click()</script>',
        "",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("move", sorted(_MOVES))
@pytest.mark.parametrize("refusal", ["scope", "address", "robots"])
async def test_render_never_requests_a_refused_navigation(move: str, refusal: str) -> None:
    """Ticket 409: proved by the target's own request log."""
    robots = {"/robots.txt": (200, "User-agent: *\nDisallow: /", "")} if refusal == "robots" else {}
    host = "127.0.0.2" if refusal == "address" else "127.0.0.1"
    async with server({**robots, "/t": (200, "<main>target</main>", "")}, host) as (target, target_log):
        async with server({"/": _MOVES[move](f"{target}/t")}) as (source, _):
            origins = [source] if refusal == "scope" else [source, target]
            record = await _render_one(_render_engine(scope(*origins)), f"{source}/", mobile=False)
    assert "/t" not in paths(target_log)
    if move not in {"popup", "blank-link"}:
        # Only a server redirect is followed, so only it reaches an admission decision.
        assert record["state"] == ("redirect_refused" if move == "http" else "inconclusive"), record
        assert "lcp_ms" not in record and "api_request_count" not in record


@pytest.mark.asyncio
async def test_render_follows_an_authorised_server_redirect() -> None:
    async with server({"/t": (200, "<main>target words here</main>", "")}) as (target, target_log):
        async with server({"/": _MOVES["http"](f"{target}/t")}) as (source, _):
            record = await _render_one(_render_engine(scope(source, target)), f"{source}/", mobile=True)
    assert paths(target_log).count("/t") == 1
    assert record["state"] == "answered", record
    assert record["final_url"] == f"{target}/t"
    assert record["rendered_primary_words"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("move", ["meta", "script", "late-script"])
async def test_render_declines_after_a_client_side_navigation(move: str) -> None:
    """A second page would lose the first one's state, so nothing is followed or measured."""
    async with server({"/t": (200, "<main>target words here</main>", "")}) as (target, target_log):
        async with server({"/": _MOVES[move](f"{target}/t")}) as (source, _):
            record = await _render_one(_render_engine(scope(source, target)), f"{source}/", mobile=True)
    assert target_log == []
    assert (record["state"], record["reason"]) == ("inconclusive", "client_side_navigation")
    assert "overlay_viewport_share" not in record


_REPLACEMENTS = {
    "about-blank": "location.href = 'about:blank'",
    "blob": "location.href = URL.createObjectURL(new Blob(['<p>other</p>'], {type: 'text/html'}))",
    "javascript-url": "location.href = \"javascript:'<p>other</p>'\"",
    "document-open": "document.open(); document.write('<p>other</p>'); document.close()",
    "history-api": "history.pushState({}, '', '/elsewhere'); document.body.innerHTML = '<p>other</p>'",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", sorted(_REPLACEMENTS))
@pytest.mark.parametrize("mobile", [False, True])
async def test_render_never_measures_a_replaced_document_as_the_page(change: str, mobile: bool) -> None:
    body = f"<main>one two three</main><script>setTimeout(() => {{ {_REPLACEMENTS[change]} }}, 50)</script>"
    async with server({"/": (200, body, "")}) as (source, _):
        record = await _render_one(_render_engine(scope(source)), f"{source}/", mobile=mobile)
    assert record["state"] == "inconclusive", record
    assert "lcp_ms" not in record and "overlay_viewport_share" not in record


_SUBRESOURCES = {
    "iframe": lambda url: f'<iframe src="{url}"></iframe>',
    "nested-iframe": lambda url: '<iframe src="/frame"></iframe>',
    "image": lambda url: f'<img src="{url}">',
    "script": lambda url: f'<script src="{url}"></script>',
    "fetch": lambda url: f"<script>fetch('{url}', {{mode: 'no-cors'}})</script>",
    "worker": lambda url: (
        f"<script>new Worker(URL.createObjectURL(new Blob([\"fetch('{url}', {{mode:'no-cors'}})\"])))</script>"
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_SUBRESOURCES))
async def test_render_never_follows_a_subresource_redirect_to_a_denied_address(kind: str) -> None:
    """Interception is not called for redirect hops; the target's log is the proof."""
    async with server({"/t": (200, "x", "")}, "127.0.0.2") as (denied, denied_log):
        hop = {"/go": (302, "", f"{denied}/t"), "/frame": (200, '<iframe src="/go"></iframe>', "")}
        # "localhost" is another site, so its frame can live in another process.
        async with server(hop) as (third, third_log):
            third = third.replace("127.0.0.1", "localhost")
            body = "<main>page</main>" + _SUBRESOURCES[kind](f"{third}/go")
            if kind == "nested-iframe":
                body = f'<main>page</main><iframe src="{third}/frame"></iframe>'
            async with server({"/": (200, body, "")}) as (source, _):
                engine = _render_engine()
                engine.config.allow_network_cidrs = ("127.0.0.1/32", "::1/128")
                record = await _render_one(engine, f"{source}/", mobile=False)
    assert "/go" in paths(third_log), record
    assert denied_log == []


@pytest.mark.asyncio
async def test_render_loads_an_embedded_third_party_iframe_and_its_redirect() -> None:
    """A third-party frame is a rendering dependency: no manifest entry or robots admission."""
    frame = {"/robots.txt": (200, "User-agent: *\nDisallow: /", ""), "/go": (302, "", "/t"), "/t": (200, "x", "")}
    async with server(frame) as (third, third_log):
        body = f'<main>page</main><iframe src="{third}/go"></iframe>'
        async with server({"/": (200, body, "")}) as (source, _):
            record = await _render_one(_render_engine(scope(source)), f"{source}/", mobile=False)
    assert record["state"] == "answered", record
    assert paths(third_log) == ["/go", "/t"]


@pytest.mark.asyncio
async def test_render_sends_no_udp_past_the_guard() -> None:
    """WebRTC and WebTransport would reach a denied address without touching the proxy."""
    received: list[bytes] = []

    class Sink(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: object) -> None:
            received.append(data)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Sink, local_addr=("127.0.0.2", 0))
    port = transport.get_extra_info("sockname")[1]
    script = f"""<main>page</main><iframe id=f></iframe><script>
    const go = (w) => {{
      try {{ const p = new w.RTCPeerConnection({{iceServers: [{{urls: 'stun:127.0.0.2:{port}'}}]}});
        p.createDataChannel('x'); p.createOffer().then((o) => p.setLocalDescription(o)); }} catch (e) {{}}
      try {{ new w.WebTransport('https://127.0.0.2:{port}/'); }} catch (e) {{}}
    }};
    go(window); go(document.getElementById('f').contentWindow);
    </script>"""
    try:
        async with server({"/": (200, script, "")}) as (source, log):
            # localhost is a secure context, which WebTransport requires.
            await _render_one(_localhost_engine(), source.replace("127.0.0.1", "localhost") + "/", mobile=False)
            assert "/" in paths(log)
        await asyncio.sleep(0.5)
    finally:
        transport.close()
    assert received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["prefetch", "prerender"])
async def test_render_guards_the_destination_of_speculative_loads(action: str) -> None:
    """Speculation rules are invisible to interception, so only the proxy guards them."""
    async with server({"/t": (200, "x", "")}, "127.0.0.2") as (denied, denied_log):
        async with server({"/go": (302, "", f"{denied}/t")}) as (third, third_log):
            rules = json.dumps({action: [{"source": "list", "urls": [f"{denied}/t", "/next"]}]})
            body = f'<main>page</main><script type="speculationrules">{rules}</script>'
            async with server({"/": (200, body, ""), "/next": (302, "", f"{third}/go")}) as (source, log):
                await _render_one(_render_engine(), f"{source}/", mobile=False)
    assert "/next" in paths(log) and "/go" in paths(third_log)
    assert denied_log == []


@pytest.mark.asyncio
async def test_render_sends_no_udp_from_a_worker() -> None:
    received: list[bytes] = []

    class Sink(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: object) -> None:
            received.append(data)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Sink, local_addr=("127.0.0.2", 0))
    port = transport.get_extra_info("sockname")[1]
    frame = f"""<script>
    new Worker(URL.createObjectURL(new Blob(["try {{ new WebTransport('https://127.0.0.2:{port}/') }} catch (e) {{}}"])));
    </script>"""
    # A frame keeps its server's address space; the fulfilled top document does not.
    # The ticks keep the page loading long enough for the worker to send.
    top = """<main>page</main><iframe src="/frame"></iframe><script>
    let n = 0; const timer = setInterval(() => { fetch('/tick'); if (++n > 6) clearInterval(timer); }, 200);
    </script>"""
    try:
        async with server({"/": (200, top, ""), "/frame": (200, frame, "")}) as (source, log):
            await _render_one(_localhost_engine(), source.replace("127.0.0.1", "localhost") + "/", mobile=False)
            assert "/frame" in paths(log)
        await asyncio.sleep(0.5)
    finally:
        transport.close()
    assert received == []


def _localhost_engine() -> CrawlEngine:
    """Permits both loopback addresses "localhost" can resolve to."""
    engine = _render_engine()
    engine.config.allow_network_cidrs = ("127.0.0.1/32", "::1/128")
    return engine


def _authenticated(engine: CrawlEngine) -> CrawlEngine:
    engine.config.auth = AuthConfig(auth_type="bearer", token="smoke-token")
    return engine


@asynccontextmanager
async def _recording(routes: dict[str, tuple[int, str, str]]):
    """Like ``server``, logging ``(method, path, Authorization)``."""
    log: list[tuple[str, str, str | None]] = []

    async def handle(request: web.Request) -> web.Response:
        log.append((request.method, request.path, request.headers.get("Authorization")))
        status, body, location = routes.get(request.path, (404, "", ""))
        headers = {"Location": location} if location else None
        return web.Response(status=status, text=body, content_type="text/html", headers=headers)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", log
    finally:
        await runner.cleanup()


_AUTH_MOVES = {
    "redirect": lambda url: (302, "", url),
    "get-form": lambda url: (200, f'<form action="{url}"></form><script>document.forms[0].submit()</script>', ""),
    "post-form": lambda url: (
        200,
        f'<form method=post action="{url}"></form><script>document.forms[0].submit()</script>',
        "",
    ),
    "redirecting-form": lambda url: (200, "<form action=/go></form><script>document.forms[0].submit()</script>", ""),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("move", sorted(_AUTH_MOVES))
async def test_authenticated_navigation_still_goes_through_admission(move: str) -> None:
    async with _recording({"/t": (200, "target", "")}) as (target, target_log):
        routes = {"/": _AUTH_MOVES[move](f"{target}/t"), "/go": (302, "", f"{target}/t")}
        async with _recording(routes) as (source, source_log):
            record = await _render_one(_authenticated(_render_engine(scope(source))), f"{source}/", mobile=False)
    assert target_log == []
    assert record["state"] in {"redirect_refused", "inconclusive"}, record
    assert ("GET", "/", "Bearer smoke-token") in source_log
    assert all(method == "GET" for method, _, _ in source_log)


@pytest.mark.asyncio
async def test_credentials_never_leave_their_origin() -> None:
    routes = {"/t": (200, "<main>ok</main>", ""), "/sub": (200, "x", ""), "/robots.txt": (404, "", "")}
    async with _recording(routes) as (other, other_log):
        page_routes = {
            "/": (302, "", f"{other}/t"),
            "/page": (200, f'<main>a</main><img src="/img"><img src="{other}/sub">', ""),
            "/img": (302, "", f"{other}/sub"),
        }
        async with _recording(page_routes) as (source, source_log):
            for path in ("/", "/page"):
                engine = _authenticated(_render_engine(scope(source, other)))
                record = await _render_one(engine, f"{source}{path}", mobile=False)
                assert record["state"] == "answered", record
                assert engine.config.auth is not None
    assert [entry for entry in other_log if entry[2]] == []
    assert {entry[1] for entry in other_log} >= {"/t", "/sub"}
    assert ("GET", "/img", "Bearer smoke-token") in source_log


@pytest.mark.asyncio
@pytest.mark.parametrize("challenged", [False, True])
async def test_render_proxy_login_covers_all_traffic_and_reaches_no_site(challenged: bool) -> None:
    """A site's own login challenge must not be answered with the proxy secret."""
    seen: list[str | None] = []
    paths_seen: set[str] = set()
    port = 0

    async def handle(request: web.Request) -> web.Response:
        paths_seen.add(request.path)
        seen.extend(request.headers.get(name) for name in ("Authorization", "Proxy-Authorization"))
        if request.path.startswith("/login-"):
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="site"'})
        if request.path == "/robots.txt":
            return web.Response(status=404)
        body = "x"
        if request.path == "/" and challenged:
            body = '<main>page</main><img src="/login-image"><script>fetch("/login-fetch")</script>'
        elif request.path == "/":
            rules = json.dumps({"prefetch": [{"source": "list", "urls": ["/prefetch"]}]})
            body = (
                f'<main>page</main><iframe src="http://localhost:{port}/frame"></iframe>'
                f'<script type="speculationrules">{rules}</script><script>'
                "new Worker(URL.createObjectURL(new Blob([`fetch('${location.origin}/worker', {mode: 'no-cors'})`])));"
                "new WebSocket(`ws://${location.host}/socket`)</script>"
            )
        elif request.path == "/frame":
            body = '<img src="/frame-image">'
        return web.Response(text=body, content_type="text/html")

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    probe = PageProbe(mobile=False)
    try:
        async with _localhost_engine() as engine:
            collected = await collect_render_observations(
                engine, probe, [(f"http://127.0.0.1:{port}/", "home")], eligible_count=1, max_pages=1
            )
    finally:
        await runner.cleanup()
    record = collected["records"][0]
    if challenged:
        # Chromium may leave a challenged subresource pending; that render is then untested.
        assert record["state"] in {"answered", "timeout"}, record
        assert paths_seen >= {"/", "/login-image", "/login-fetch"}
    else:
        assert record["state"] == "answered", record
        assert paths_seen >= {"/", "/frame", "/frame-image", "/worker", "/socket", "/prefetch"}
    assert set(seen) == {None}
    secret = probe.context_options["proxy"]["password"]
    encoded = base64.b64encode(f"probe:{secret}".encode()).decode()
    assert secret not in json.dumps(collected) and encoded not in json.dumps(collected)


@pytest.mark.asyncio
async def test_render_that_loses_a_resource_to_a_proxy_limit_is_untested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(destination_proxy, "MAX_RESPONSE_BYTES", 2000)
    routes = {"/": (200, '<main>page</main><script src="/big"></script>', ""), "/big": (200, "x" * 100_000, "")}
    async with server(routes) as (source, _):
        record = await _render_one(_render_engine(), f"{source}/", mobile=False)
    assert (record["state"], record.get("reason")) == ("capped", "proxy_limit:body_size"), record


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [(), ("header",), ("cookie",), ("header", "cookie"), ("auth",)])
async def test_playwright_keeps_repeated_header_lines(unused_tcp_port: int, options: tuple[str, ...]) -> None:
    # Each option turns on the request interception of ticket 434 (ticket 433).
    seen: dict[str, str] = {}

    async def page(request: web.Request) -> web.Response:
        seen.update({name.lower(): value for name, value in request.headers.items()})
        response = web.Response(text="<html><body>x</body></html>", content_type="text/html")
        response.headers.add("X-Robots-Tag", "foobot: index, noindex")
        response.headers.add("X-Robots-Tag", "nofollow")
        response.headers.add("Link", '<https://example.com/c>; rel="canonical"')
        response.headers.add("Link", '<https://example.com/fr>; rel="alternate"; hreflang="fr"')
        response.headers.add("Set-Cookie", "a=1")
        response.headers.add("Set-Cookie", "b=2")
        return response

    app = web.Application()
    app.router.add_get("/", page)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    config = CrawlConfig(
        destination_guard="off",  # loopback fixture server
        auth=AuthConfig(username="u", password="p", auth_type="basic", domain=f"127.0.0.1:{unused_tcp_port}")
        if "auth" in options
        else None,
        request_headers={"X-Test": "1"} if "header" in options else {},
        cookies={"k": "v"} if "cookie" in options else {},
        playwright_executable_path=os.environ.get("CRAWLER_CLI_TEST_CHROMIUM_EXECUTABLE", ""),
    )
    backend = PlaywrightBackend(config)
    try:
        response = await backend.fetch(f"http://127.0.0.1:{unused_tcp_port}/")
        jar = {cookie["name"]: cookie["value"] for cookie in await backend._context.cookies()}
    finally:
        await backend.close()
        await runner.cleanup()

    extracted = extract_page_data(response.text, response.url, response.headers)
    assert {item.user_agent: item.directives for item in extracted.robots_directive_evidence} == {
        "foobot": ["index", "noindex"],
        "*": ["nofollow"],
    }
    assert extracted.canonical_evidence[0]["href"] == "https://example.com/c"
    assert [link.hreflang for link in extracted.hreflang_links] == ["fr"]
    assert response.headers["x-robots-tag"] == "foobot: index, noindex, nofollow"
    assert "set-cookie" not in response.headers
    # The intercepted request carried the options, and the response's cookies reached the jar.
    assert (jar.get("a"), jar.get("b")) == ("1", "2")
    assert ("x-test" in seen, "k=v" in seen.get("cookie", ""), "authorization" in seen) == (
        "header" in options,
        "cookie" in options,
        "auth" in options,
    )


@pytest_asyncio.fixture
async def redirect_site():
    """``/old`` -> ``/dir/new`` (setting a cookie) and ``/away`` -> another host."""
    seen: dict[tuple[str, str], dict[str, str]] = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        host = request.host.rsplit(":", 1)[0]
        seen[host, request.path] = {name.lower(): value for name, value in request.headers.items()}
        if request.path == "/old":
            response = web.HTTPFound("/dir/new")
            response.set_cookie("hop", "1")
            raise response
        if request.path == "/away":
            raise web.HTTPFound(f"http://localhost:{request.url.port}/landed")
        if request.path == "/back":
            raise web.HTTPFound(f"http://127.0.0.1:{request.url.port}/dir/new")
        if request.path == "/landed" and "return" in request.cookies:
            raise web.HTTPFound("/back")
        if request.path == "/with-script":
            script = f"<script src='http://localhost:{request.url.port}/third.js'></script>"
            return web.Response(text=f"<html><body>{script}</body></html>", content_type="text/html")
        body = "<html><body><a href='next'>next</a></body></html>"
        return web.Response(text=body, content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", seen
    finally:
        await runner.cleanup()


async def _browser_fetch(url: str, *options: str, **config_overrides):
    argv = ["crawl", url, "--js", "--destination-guard", "off", *options]
    if executable := os.environ.get("CRAWLER_CLI_TEST_CHROMIUM"):
        argv += ["--playwright-executable-path", executable]
    config = _build_config(_build_parser().parse_args(argv))
    for name, value in config_overrides.items():
        setattr(config, name, value)
    backend = PlaywrightBackend(config)
    try:
        return await backend.fetch(url)
    finally:
        await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "header", "value"),
    [
        (("--header", "X-API-Key: secret"), "x-api-key", "secret"),
        (("--auth-type", "basic", "--auth-username", "u", "--auth-password", "p"), "authorization", "Basic dTpw"),
    ],
    ids=["custom-header", "basic-auth"],
)
async def test_browser_redirect_navigates_natively(redirect_site, options, header, value):
    base, seen = redirect_site
    response = await _browser_fetch(f"{base}/old", *options)

    assert (response.status, response.url) == (200, f"{base}/dir/new")
    assert response.redirect_chain == [{"url": f"{base}/old", "status": 302}]
    assert 'href="next"' in response.text
    assert seen["127.0.0.1", "/old"][header] == value
    assert seen["127.0.0.1", "/dir/new"][header] == value
    assert seen["127.0.0.1", "/dir/new"]["cookie"] == "hop=1"


@pytest.mark.asyncio
async def test_browser_resolves_relative_links_against_the_redirected_url(redirect_site):
    base, _ = redirect_site
    response = await _browser_fetch(f"{base}/old", "--header", "X-API-Key: secret", capture_render_link_states=True)

    assert {item["href"] for item in response.render_link_observations} == {f"{base}/dir/next"}


@pytest.mark.asyncio
async def test_browser_sends_no_header_to_another_host_and_prefers_the_header_user_agent(redirect_site):
    base, seen = redirect_site
    response = await _browser_fetch(
        f"{base}/away",
        "--ua",
        "127.0.0.1=domain-agent/1",
        "--header",
        "X-API-Key: secret",
        "--header",
        "User-Agent: header-agent/1",
    )

    assert response.url.startswith("http://localhost:")
    assert seen["127.0.0.1", "/away"]["x-api-key"] == "secret"
    assert seen["127.0.0.1", "/away"]["user-agent"] == "header-agent/1"
    assert "x-api-key" not in seen["localhost", "/landed"]
    assert seen["localhost", "/landed"]["user-agent"] == "header-agent/1"


@pytest.mark.asyncio
async def test_browser_does_not_restore_headers_when_a_chain_returns(redirect_site):
    base, seen = redirect_site
    port = base.rsplit(":", 1)[1]
    response = await _browser_fetch(
        f"{base}/away",
        "--header",
        "X-API-Key: secret",
        scoped_cookies=[Cookie(name="return", value="1", domain="localhost", path="/")],
    )

    assert response.url == f"http://127.0.0.1:{port}/dir/new"
    assert "x-api-key" not in seen["127.0.0.1", "/dir/new"]


@pytest.mark.asyncio
async def test_browser_keeps_library_headers_off_other_hosts(redirect_site):
    base, seen = redirect_site
    await _browser_fetch(f"{base}/away", request_headers={"X-API-Key": "secret", "Authorization": "Bearer t"})

    assert seen["127.0.0.1", "/away"]["authorization"] == "Bearer t"
    landed = seen["localhost", "/landed"]
    assert "authorization" not in landed and "x-api-key" not in landed


@pytest_asyncio.fixture
async def guarded_site():
    """A site on 127.0.0.1 beside a listener on 127.0.0.2, which the guard is told to refuse."""
    seen: list[tuple[str, str, str | None]] = []
    release = asyncio.Event()

    async def handler(request: web.Request) -> web.StreamResponse:
        host = request.host.rsplit(":", 1)[0]
        seen.append((host, request.path, request.headers.get("X-API-Key")))
        denied = f"http://127.0.0.2:{request.url.port}"
        if request.path == "/old":
            raise web.HTTPFound("/new")
        if request.path == "/to-denied":
            raise web.HTTPFound(f"{denied}/landed")
        if request.path == "/hang":
            await release.wait()
        src = {"/sub-to-denied": "/image-to-denied", "/sub-hang": "/hang"}.get(request.path)
        if request.path == "/image-to-denied":
            raise web.HTTPFound(f"{denied}/image")
        body = f"<html><body><img src='{src}'>ok</body></html>" if src else "<html><body>ok</body></html>"
        return web.Response(text=body, content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    allowed = web.TCPSite(runner, "127.0.0.1", 0)
    await allowed.start()
    port = runner.addresses[0][1]
    await web.TCPSite(runner, "127.0.0.2", port).start()
    try:
        yield f"http://127.0.0.1:{port}", seen
    finally:
        release.set()
        await runner.cleanup()


async def _guarded_browser_fetch(url: str, **overrides):
    """Fetch with the guard on and header interception active; also return requests left paused."""
    config = CrawlConfig(
        backend="playwright",
        destination_guard="resolver",
        allow_private_network=True,
        allow_network_cidrs=("127.0.0.1/32",),
        request_headers={"X-API-Key": "secret"},
        playwright_executable_path=os.environ.get("CRAWLER_CLI_TEST_CHROMIUM"),
    )
    for name, value in overrides.items():
        setattr(config, name, value)
    paused: set[str] = set()

    class Backend(PlaywrightBackend):
        async def _scope_browser_headers(self, context, page, url):
            open_session = context.new_cdp_session

            async def watched(target):
                session = await open_session(target)
                send = session.send

                async def tracked_send(method, params=None):
                    result = await send(method, params)
                    if method in {"Fetch.continueRequest", "Fetch.failRequest"}:
                        paused.discard(params["requestId"])
                    return result

                session.on("Fetch.requestPaused", lambda event: paused.add(event["requestId"]))
                session.send = tracked_send
                return session

            context.new_cdp_session = watched
            try:
                await super()._scope_browser_headers(context, page, url)
            finally:
                context.new_cdp_session = open_session

    backend = Backend(config)
    response = error = None
    try:
        try:
            response = await backend.fetch(url)
        except Exception as exc:
            error = exc
        # Let an in-flight decision finish before looking.
        await asyncio.sleep(0.2)
    finally:
        await backend.close()
    return response, error, paused


@pytest.mark.asyncio
async def test_guarded_browser_crawl_with_custom_headers_follows_a_redirect(guarded_site):
    base, seen = guarded_site
    response, error, paused = await _guarded_browser_fetch(f"{base}/old")

    assert error is None
    assert (response.status, response.url) == (200, f"{base}/new")
    assert [item for item in seen if item[1] != "/favicon.ico"] == [
        ("127.0.0.1", "/old", "secret"),
        ("127.0.0.1", "/new", "secret"),
    ]
    assert paused == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/to-denied", "/sub-to-denied"], ids=["navigation", "subresource"])
async def test_guarded_browser_sends_nothing_to_a_denied_redirect_target(guarded_site, path):
    base, seen = guarded_site
    _response, error, paused = await _guarded_browser_fetch(f"{base}{path}")

    assert (error is not None) is (path == "/to-denied")
    assert [item for item in seen if item[0] == "127.0.0.2"] == []
    assert paused == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/hang", "/sub-hang"], ids=["navigation", "subresource"])
async def test_guarded_browser_leaves_nothing_paused_after_a_timeout(guarded_site, path):
    base, _seen = guarded_site
    _response, _error, paused = await _guarded_browser_fetch(
        f"{base}{path}", timeout_seconds=2.0, playwright_network_idle_timeout_seconds=1.0
    )

    assert paused == set()


@pytest.mark.asyncio
async def test_guarded_browser_fails_a_request_it_cannot_continue(guarded_site):
    """Chromium refuses a header value with a line break; the request must not stay paused."""
    base, seen = guarded_site
    _response, error, paused = await _guarded_browser_fetch(
        f"{base}/new", request_headers={"X-API-Key": "a\nb"}, timeout_seconds=10.0
    )

    assert error is not None and "Timeout" not in type(error).__name__
    assert seen == []
    assert paused == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("flat", [False, True], ids=["cli-cookie", "flat-map"])
async def test_browser_domainless_cookie_stays_with_the_site_it_was_requested_from(redirect_site, flat):
    base, seen = redirect_site
    options = () if flat else ("--cookie", "session=secret")
    overrides = {"cookies": {"session": "secret"}} if flat else {}

    # Sent on the direct request and a same-site hop, beside the server's own cookie.
    await _browser_fetch(f"{base}/old", *options, **overrides)
    assert seen["127.0.0.1", "/old"]["cookie"] == "session=secret"
    assert sorted(seen["127.0.0.1", "/dir/new"]["cookie"].split("; ")) == ["hop=1", "session=secret"]

    # Not sent to another host.
    await _browser_fetch(f"{base}/away", *options, **overrides)
    assert seen["127.0.0.1", "/away"]["cookie"] == "session=secret"
    assert "cookie" not in seen["localhost", "/landed"]


@pytest.mark.asyncio
async def test_browser_does_not_restore_a_domainless_cookie_when_a_chain_returns(redirect_site):
    base, seen = redirect_site
    await _browser_fetch(
        f"{base}/away",
        scoped_cookies=[
            Cookie(name="session", value="secret"),
            Cookie(name="return", value="1", domain="localhost", path="/"),
        ],
    )

    assert "session=secret" in seen["127.0.0.1", "/away"]["cookie"]
    assert seen["localhost", "/landed"]["cookie"] == "return=1"
    assert "cookie" not in seen["127.0.0.1", "/dir/new"]


@pytest.mark.asyncio
async def test_browser_rebuilds_a_path_scoped_cookie_for_each_hop(redirect_site):
    base, seen = redirect_site
    await _browser_fetch(f"{base}/old", scoped_cookies=[Cookie(name="p", value="1", path="/old")])

    assert seen["127.0.0.1", "/old"]["cookie"] == "p=1"
    assert seen["127.0.0.1", "/dir/new"]["cookie"] == "hop=1"


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["", "127.0.0.1"], ids=["cli-cookie", "domain-cookie"])
async def test_browser_configured_cookie_wins_over_the_sites_set_cookie(redirect_site, domain):
    base, seen = redirect_site
    # The server answers /old with Set-Cookie: hop=1.
    await _browser_fetch(f"{base}/old", scoped_cookies=[Cookie(name="hop", value="secret", domain=domain)])

    assert seen["127.0.0.1", "/old"]["cookie"] == "hop=secret"
    assert seen["127.0.0.1", "/dir/new"]["cookie"] == "hop=secret"


@pytest.mark.asyncio
async def test_browser_sends_one_cookie_for_overlapping_scopes(redirect_site):
    base, seen = redirect_site
    await _browser_fetch(
        f"{base}/dir/new",
        scoped_cookies=[
            Cookie(name="session", value="root", domain="127.0.0.1"),
            Cookie(name="session", value="deep", domain="127.0.0.1", path="/dir"),
        ],
    )

    assert seen["127.0.0.1", "/dir/new"]["cookie"] == "session=deep"


@pytest.mark.asyncio
async def test_browser_applies_a_domain_cookie_to_a_chain_that_started_without_one(unused_tcp_port):
    """A subresource from a third origin redirects into the cookie's domain."""
    seen: dict[str, str | None] = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        seen[request.path] = request.headers.get("Cookie")
        if request.path == "/start":
            raise web.HTTPFound(f"http://localhost:{unused_tcp_port}/set")
        if request.path == "/set":
            response = web.HTTPFound("/end")
            response.set_cookie("session", "expired")
            raise response
        image = f"<img src='http://127.0.0.2:{unused_tcp_port}/start'>" if request.path == "/page" else ""
        return web.Response(text=f"<html><body>{image}ok</body></html>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    for host in ("127.0.0.1", "127.0.0.2"):
        await web.TCPSite(runner, host, unused_tcp_port).start()
    try:
        await _browser_fetch(
            f"http://127.0.0.1:{unused_tcp_port}/page",
            scoped_cookies=[Cookie(name="session", value="secret", domain="localhost")],
        )
    finally:
        await runner.cleanup()

    assert seen["/start"] is None
    assert (seen["/set"], seen["/end"]) == ("session=secret", "session=secret")


@pytest.mark.asyncio
async def test_browser_merges_header_cookie_and_cookies_by_name(redirect_site):
    base, seen = redirect_site
    options = ("--header", "Cookie: shared=header; onlyheader=1", "--cookie", "shared=cookie; onlycookie=2")
    merged = ["onlycookie=2", "onlyheader=1", "shared=cookie"]

    await _browser_fetch(f"{base}/old", *options)
    assert sorted(seen["127.0.0.1", "/old"]["cookie"].split("; ")) == merged
    assert sorted(seen["127.0.0.1", "/dir/new"]["cookie"].split("; ")) == ["hop=1", *merged]

    await _browser_fetch(f"{base}/away", *options)
    assert "cookie" not in seen["localhost", "/landed"]


@pytest.mark.asyncio
async def test_browser_sends_the_header_user_agent_to_robots_and_pages(redirect_site):
    base, seen = redirect_site
    argv = ["crawl", f"{base}/old", "--js", "--destination-guard", "off", "--header", "user-agent: MyBot/1"]
    if executable := os.environ.get("CRAWLER_CLI_TEST_CHROMIUM"):
        argv += ["--playwright-executable-path", executable]
    engine = CrawlEngine(_build_config(_build_parser().parse_args(argv)))
    try:
        await engine._robots.check(f"{base}/old")
        await engine._bounded_fetch_response(f"{base}/old")
    finally:
        await engine.close()

    for path in ("/robots.txt", "/old", "/dir/new"):
        assert seen["127.0.0.1", path]["user-agent"] == "MyBot/1", path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "unscoped"),
    [
        (("--ua", "127.0.0.1=Mapped/1"), "Mapped/1"),
        (("--ua", "unrelated.test=Mapped/1", "--custom-ua", "Custom/1"), "Custom/1"),
        (("--ua", "unrelated.test=Mapped/1"), "canonicalbot/0.1"),
        ((), "canonicalbot/0.1"),
    ],
    ids=["ua-map", "custom-ua", "ua-map-unmatched", "plain"],
)
async def test_browser_keeps_a_scoped_header_off_third_party_requests(redirect_site, options, unscoped):
    base, seen = redirect_site
    scoped = ("--header", "User-Agent: Seed/1", "--header", "X-API-Key: secret")

    await _browser_fetch(f"{base}/with-script", *options, *scoped)

    assert seen["127.0.0.1", "/with-script"]["user-agent"] == "Seed/1"
    assert seen["localhost", "/third.js"]["user-agent"] == unscoped
    assert "x-api-key" not in seen["localhost", "/third.js"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
@pytest.mark.parametrize("start", ["/old", "/away"], ids=["same-origin-redirect", "cross-origin-redirect"])
async def test_render_scopes_headers_and_cookies_like_a_js_crawl(
    monkeypatch: pytest.MonkeyPatch, start: str, mobile: bool
) -> None:
    """Ticket 409 with #140: --header and --cookie through the render probes."""
    seen: dict[tuple[str, str], dict[str, str]] = {}
    peers: set[int] = set()
    proxied: set[int] = set()
    open_connection = destination_proxy.asyncio.open_connection

    async def recording_connection(*args, **kwargs):
        reader, writer = await open_connection(*args, **kwargs)
        proxied.add(writer.get_extra_info("sockname")[1])
        return reader, writer

    monkeypatch.setattr(destination_proxy.asyncio, "open_connection", recording_connection)

    async def handle(request: web.Request) -> web.Response:
        host, port = request.host.rsplit(":", 1)
        seen[host, request.path] = {name.lower(): value for name, value in request.headers.items()}
        # robots.txt is the engine's own guarded fetch, not a browser request.
        if request.path != "/robots.txt":
            peers.add(request.transport.get_extra_info("peername")[1])
        other = f"http://localhost:{port}"
        moved = {"/old": "/new", "/away": f"{other}/new", "/moved.js": f"{other}/landed.js"}
        if request.path in moved:
            response = web.Response(status=302, headers={"Location": moved[request.path]})
            if request.path == "/old":
                response.set_cookie("hop", "1")
            return response
        if request.path == "/new":
            body = f"<main>page</main><script src='{other}/third.js'></script>"
            body += "<script src='/own.js'></script><script src='/moved.js'></script>"
            return web.Response(text=body, content_type="text/html")
        return web.Response(text="", content_type="application/javascript")

    app = web.Application()
    app.router.add_get("/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    argv = ["crawl", f"http://127.0.0.1:{port}{start}", "--js", "--header", "X-API-Key: secret"]
    argv += ["--header", "User-Agent: Seed/1", "--custom-ua", "Custom/1", "--cookie", "flat=1"]
    argv += ["--auth-type", "bearer", "--auth-token", "smoke-token"]
    built = _build_config(_build_parser().parse_args(argv))
    engine = _localhost_engine()
    for name in ("auth", "cookies", "scoped_cookies", "request_headers", "user_agent"):
        setattr(engine.config, name, getattr(built, name))
    try:
        record = await _render_one(engine, f"http://127.0.0.1:{port}{start}", mobile=mobile)
    finally:
        await runner.cleanup()

    assert record["state"] == "answered", record
    assert peers and peers <= proxied, "every browser request reached the site through the guarding proxy"
    own = [("127.0.0.1", start), ("127.0.0.1", "/robots.txt")]
    others = [("localhost", "/third.js"), ("localhost", "/landed.js")] if start == "/old" else []
    if start == "/old":
        own += [("127.0.0.1", "/new"), ("127.0.0.1", "/own.js"), ("127.0.0.1", "/moved.js")]
        assert seen["127.0.0.1", "/new"]["cookie"] in {"hop=1; flat=1", "flat=1; hop=1"}
    else:
        others = [("localhost", path) for path in ("/new", "/third.js", "/own.js", "/moved.js", "/landed.js")]
    assert not {"x-api-key", "authorization", "cookie"} & set(seen["127.0.0.1", "/robots.txt"])
    for key in own:
        assert seen[key]["user-agent"] == "Seed/1", key
    for key in own:
        if key[1] != "/robots.txt":
            assert seen[key]["x-api-key"] == "secret", key
            assert seen[key]["authorization"] == "Bearer smoke-token", key
            assert "flat=1" in seen[key]["cookie"], key
            assert seen[key]["cookie"].count("flat=") == 1, key
    # As in any --js crawl (#140), a scoped User-Agent stays with a redirect; nothing else does.
    redirected = ("127.0.0.1", "/new") if start == "/old" else ("localhost", "/new")
    follows = {("localhost", "/landed.js"), redirected} if start == "/old" else {redirected}
    for key in others:
        assert seen[key]["user-agent"] == ("Seed/1" if key in follows else "Custom/1"), key
        assert not {"x-api-key", "authorization"} & set(seen[key]), key
        assert "flat" not in seen[key].get("cookie", ""), key


@pytest.mark.asyncio
async def test_render_follows_the_first_of_repeated_location_lines() -> None:
    """Ticket 433: a repeated field reaching the probe is never read as one joined value."""
    seen: list[str] = []

    async def handle(request: web.Request) -> web.Response:
        seen.append(request.path)
        if request.path != "/":
            return web.Response(text="<main>landed</main>", content_type="text/html")
        response = web.Response(status=302)
        response.headers.add("Location", "/first")
        response.headers.add("Location", "/second")
        return response

    app = web.Application()
    app.router.add_get("/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        record = await _render_one(_render_engine(), f"http://127.0.0.1:{runner.addresses[0][1]}/", mobile=False)
    finally:
        await runner.cleanup()
    assert record["state"] == "answered", record
    assert "/first" in seen and "/second" not in seen and "/first, /second" not in seen


_HEADER = '<header style="position:sticky;top:0;height:66px;background:#fff">Shop</header>'
_CARD = "position:fixed;left:16px;top:398px;width:358px;height:430px;background:#fff;border-radius:16px"
_DIM = "position:fixed;inset:0;background:rgba(0,0,0,.6)"
_CONSENT = f'<div style="{_CARD}">We use cookies <button>Accept</button></div>'
_CARD_SHARE = 358 * 430 / (390 * 844)


_MIXED = "overlays (mainly {})"
_FULL_CLEAR = "position:fixed;inset:0"
_OVERLAY_CASES: list[tuple[str, float, str | None]] = [
    (_HEADER + _CONSENT, _CARD_SHARE, "cookie-consent"),
    (f'<div style="{_DIM};background:#000;color:#fff">Are you over 18?</div>', 1.0, "age-gate"),
    (
        _HEADER + '<div style="position:fixed;left:0;right:0;bottom:0;height:211px;background:#eee">'
        "Cookie consent</div>",
        0.25,
        "cookie-consent",
    ),
    (_HEADER, 0.0, None),
    ('<div style="position:fixed;top:0;left:0;right:0;height:66px;background:#fff">Menu</div>', 0.0, None),
    (f'<div style="{_DIM}"></div>{_CONSENT}', 1.0, _MIXED.format("fixed overlay")),
    (f'<div style="{_DIM}">{_CONSENT}</div>', 1.0, "cookie-consent"),
    ("", 0.0, None),
    # A modal dialog holds the whole page behind it.
    (
        "<dialog id=d>We use cookies</dialog><script>document.getElementById('d').showModal()</script>",
        1.0,
        "cookie-consent",
    ),
    # A page may forbid inline styles; click-through overlays are still measured.
    (
        "<meta http-equiv=Content-Security-Policy content=\"style-src 'none'\">"
        "<div id=c>Join us</div><script>const s = new CSSStyleSheet(); s.replaceSync("
        "'#c{position:fixed;inset:0;background:#000;pointer-events:none}'); document.adoptedStyleSheets=[s]</script>",
        1.0,
        "fixed overlay",
    ),
    # A transparent wrapper is not what it wraps.
    (f'<div style="position:fixed;inset:0;pointer-events:none">{_CONSENT}</div>', _CARD_SHARE, "cookie-consent"),
    (
        '<div style="position:fixed;inset:0;pointer-events:none;background:rgba(0,0,0,.7)">Join us</div>',
        1.0,
        "fixed overlay",
    ),
    # Decoration behind the page covers nothing.
    ('<div style="position:fixed;inset:0;z-index:-1;background:#ddd"></div>', 0.0, None),
    ('<div style="position:fixed;inset:0;opacity:0;background:#000"></div>', 0.0, None),
    # Unrelated layers add up.
    (
        '<div style="position:fixed;left:0;top:100px;width:390px;height:300px;background:#eee">Offer</div>'
        '<div style="position:fixed;left:0;top:500px;width:390px;height:200px;background:#eee">Cookies</div>',
        500 / 844,
        _MIXED.format("fixed overlay"),
    ),
    (
        f"<div id=host></div><script>document.getElementById('host').attachShadow({{mode:'open'}})"
        f".innerHTML = '<div style=\"{_CARD}\">We use cookies</div>'</script>",
        _CARD_SHARE,
        "cookie-consent",
    ),
    # A clear wrapper whose child dims the page, and a separate dialog.
    (
        f'<div style="{_FULL_CLEAR}"><div style="height:100%;background:rgba(0,0,0,.6)"></div></div>{_CONSENT}',
        1.0,
        _MIXED.format("fixed overlay"),
    ),
    # A sheet over a backdrop leaves only its top strip showing; that is no header.
    (
        f'<div style="{_DIM}"></div><div style="position:fixed;left:0;right:0;top:100px;bottom:0;background:#fff">'
        "Cookies</div>",
        1.0,
        _MIXED.format("cookie-consent"),
    ),
    (
        '<div style="position:fixed;left:0;top:100px;width:390px;height:300px;background:#eee">Offer</div>'
        '<div style="position:fixed;left:0;right:0;bottom:0;height:160px;background:#eee">Cookie consent</div>',
        460 / 844,
        _MIXED.format("fixed overlay"),
    ),
    (f'<div style="{_DIM}"><article><h2>Subscribe</h2></article></div>', 1.0, "fixed overlay"),
    (f'<div role="dialog" style="{_DIM}"><main>Subscribe</main></div>', 1.0, "fixed overlay"),
    # A fixed application shell around the content is not an overlay.
    (f'<div style="{_FULL_CLEAR};background:#fff"><main>App</main></div>', 0.0, None),
    # A card's own header is part of the card.
    (f'<div style="{_CARD}"><header style="height:80px">We use cookies</header></div>', _CARD_SHARE, "cookie-consent"),
    # A painted dialog that dims the page with its own pseudo-element.
    (
        "<style>#d::before{content:'';position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:-1}</style>"
        '<div id=d style="position:fixed;left:16px;top:398px;width:358px;height:430px;background:#fff">Cookies</div>',
        1.0,
        "cookie-consent",
    ),
    # A small pseudo-element is decoration: a clear wrapper with a badge covers only its button.
    (
        "<style>#w::after{content:'';position:absolute;right:20px;top:20px;width:12px;height:12px;background:red}"
        '</style><div id=w style="position:fixed;inset:0;pointer-events:none"><button style="position:absolute;'
        'right:16px;bottom:16px;width:100px;height:100px;border:0;background:#06c">Chat</button></div>',
        100 * 100 / (390 * 844),
        "fixed overlay",
    ),
    (
        "<style>#d::before{content:'';position:absolute;right:8px;top:-60px;width:40px;height:40px;background:red}"
        f'</style><div id=d style="{_CARD}">Cookies</div>',
        _CARD_SHARE,
        "cookie-consent",
    ),
    # A dimmer that has not faded in yet is not seen.
    (
        "<style>#w::before{content:'';position:fixed;inset:0;background:#000;opacity:0}</style>"
        '<div id=w style="position:fixed;inset:0;pointer-events:none"></div>',
        0.0,
        None,
    ),
    (
        "<style>#w::before{content:'';position:fixed;inset:0;background:#000;visibility:hidden}</style>"
        '<div id=w style="position:fixed;inset:0;pointer-events:none"></div>',
        0.0,
        None,
    ),
    (
        "<style>#w::before{content:'';position:fixed;inset:0;background:#000;opacity:.15}</style>"
        '<div id=w style="position:fixed;inset:0;opacity:.5"></div>',
        0.0,
        None,
    ),
    # 10340 of 20678 points: just above half, where rounding would lose the finding.
    (
        '<div style="position:fixed;left:0;right:0;bottom:0;height:420px;background:#eee">Offer</div>'
        '<div style="position:fixed;left:0;top:420px;width:200px;height:4px;background:#eee"></div>',
        10340 / 20678,
        _MIXED.format("fixed overlay"),
    ),
]


@pytest.mark.asyncio
async def test_mobile_overlay_share_and_kind() -> None:
    """One browser renders every case: launching one for each made the CI job slow."""
    viewport = "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    routes = {}
    for index, (overlay, _, _) in enumerate(_OVERLAY_CASES):
        # A sticky header only sticks at the top when it comes before the content.
        header, rest = (_HEADER, overlay.removeprefix(_HEADER)) if overlay.startswith(_HEADER) else ("", overlay)
        body = f"{header}<main>{'<p>Product text here.</p>' * 40}</main>{rest}"
        routes[f"/{index}"] = (200, f"{viewport}<body style='margin:0'>{body}</body>", "")
    engine = _render_engine()
    # The command's phone viewport.
    engine.config.playwright_viewport_width, engine.config.playwright_viewport_height = MOBILE_VIEWPORT
    async with server(routes) as (source, _):
        pages = [(f"{source}{path}", "home") for path in routes]
        try:
            collected = await collect_render_observations(
                engine, PageProbe(mobile=True), pages, eligible_count=len(pages), max_pages=len(pages)
            )
        finally:
            await engine.close()
    wrong = [
        (index, overlay, record)
        for index, ((overlay, share, kind), record) in enumerate(zip(_OVERLAY_CASES, collected["records"], strict=True))
        if record["state"] != "answered"
        or record["overlay_viewport_share"] != pytest.approx(share, abs=0.01)
        or record["overlay_kind"] != kind
    ]
    assert not wrong, wrong
    just_above = collected["records"][-1]["overlay_viewport_share"]
    assert just_above == 10340 / 20678 and round(just_above, 4) == 0.5
