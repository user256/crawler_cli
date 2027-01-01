from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import os

import pytest
import pytest_asyncio
from aiohttp import web

from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.auth import AuthConfig
from crawler_cli.backends import PlaywrightBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.compare_renders import compare_rendered_result
from crawler_cli.cookies import Cookie
from crawler_cli.engine import CrawlEngine
from crawler_cli.extract import extract_page_data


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
