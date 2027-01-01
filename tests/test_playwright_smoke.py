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
from crawler_cli.audit_render_probes import PageProbe, collect_render_observations
from crawler_cli.auth import AuthConfig
from crawler_cli.backends import PlaywrightBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.compare_renders import compare_rendered_result
from crawler_cli.cookies import Cookie
from crawler_cli.engine import CrawlEngine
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
    # The authenticated route is fulfilled from route.fetch(); Chromium renders
    # the redirected SPA response but keeps the navigation URL at the requested
    # route, so the crawl result must record that actual browser URL.
    assert first.final_url == playwright_smoke_site.url("/redirect-auth")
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
