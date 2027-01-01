"""What reaches a server: robots.txt carries no credentials, cookies stay with
the seeds' sites, and a scope manifest stops a redirect before it is requested."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from aiohttp import web

from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.engine import CrawlEngine
from crawler_cli.persistence import MemoryStore

SECRETS = ("fake-api-key", "fake-bearer", "fake-cookie", "fake-scoped", "fake-jar", "ZmFrZTpmYWtl", "fake-hdr-cookie")


class Site:
    """One server reached as 127.0.0.1 (the seed) and as localhost (another site)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.routes: dict[str, web.Response | tuple] = {}
        self.port = 0

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    async def handle(self, request: web.Request) -> web.Response:
        host = request.host.rsplit(":", 1)[0]
        self.requests.append((host, request.path, dict(request.headers)))
        status, headers, body = (
            self.routes.get(f"{host}{request.path}")
            or self.routes.get(request.path)
            or (
                200,
                {},
                "<html><body>ok</body></html>",
            )
        )
        headers = {name: value.replace("{port}", str(self.port)) for name, value in headers.items()}
        headers.setdefault("Content-Type", "text/html")
        return web.Response(status=status, headers=headers, text=body.replace("{port}", str(self.port)))

    def received(self, path: str, host: str | None = None) -> list[dict[str, str]]:
        return [headers for seen, at, headers in self.requests if at == path and host in (None, seen)]


@pytest_asyncio.fixture
async def site() -> AsyncIterator[Site]:
    site = Site()
    app = web.Application()
    app.router.add_get("/{tail:.*}", site.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    site.port = runner.addresses[0][1]
    try:
        yield site
    finally:
        await runner.cleanup()


def _config(url: str, *options: str, guard: str | None = None):
    argv = ["crawl", url, *options]
    config = _build_config(_build_parser().parse_args(argv))
    # The default guard stays on; the fixture is on this machine.
    config.allow_private_network = True
    config.allow_network_cidrs = ["127.0.0.0/8", "::1/128"]
    # ``pinned`` cannot escalate a challenge to a browser, so that goes first.
    config.challenge_escalate_to_browser = False
    config.destination_guard = guard or config.destination_guard
    if "--js" in argv and (executable := os.environ.get("CRAWLER_CLI_TEST_CHROMIUM")):
        config.playwright_executable_path = executable
    return config


BACKENDS = {
    "aiohttp": ((), None),
    "curl_cffi": (("--http-backend", "curl_cffi"), None),
    "impersonate": (("--http-backend", "curl_cffi", "--impersonate", "chrome"), None),
    "playwright": (("--js",), None),
    "pinned": ((), "pinned"),
    "off": ((), "off"),
}


def _backends(*names):
    """Parameters for *names*; the browser ones run with the browser smoke tests."""
    return [pytest.param(name, marks=pytest.mark.playwright_smoke) if name == "playwright" else name for name in names]


AUTH = {
    "bearer": ("--auth-type", "bearer", "--auth-token", "fake-bearer"),
    "basic": ("--auth-type", "basic", "--auth-username", "fake", "--auth-password", "fake"),
}


def _secret_options(auth: str) -> tuple[str, ...]:
    return (
        "--header",
        "X-API-Key: fake-api-key",
        "--header",
        "Cookie: h=fake-hdr-cookie",
        "--header",
        "User-Agent: MyBot/1",
        "--cookie",
        "sid=fake-cookie",
        *AUTH[auth],
    )


def _assert_clean(headers: dict[str, str]) -> None:
    sent = {name.lower(): value for name, value in headers.items()}
    assert not {"authorization", "cookie", "x-api-key"} & set(sent), sent
    assert not [secret for secret in SECRETS if any(secret in value for value in sent.values())]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends(*BACKENDS))
@pytest.mark.parametrize("auth", AUTH)
async def test_robots_txt_and_its_redirects_carry_no_configured_secrets(site, backend, auth):
    options, guard = BACKENDS[backend]
    # The first hop sets a cookie, which the second must not get back.
    site.routes["/robots.txt"] = (302, {"Location": "/robots-2.txt", "Set-Cookie": "hop=fake-jar; Path=/"}, "")
    site.routes["/robots-2.txt"] = (302, {"Location": "http://localhost:{port}/robots-3.txt"}, "")
    site.routes["/robots-3.txt"] = (200, {"Content-Type": "text/plain"}, "User-agent: *\nDisallow: /no\n")
    # A page's cookie is in the jar before robots.txt is read again for that host.
    site.routes["/page"] = (200, {"Set-Cookie": "session=fake-jar; Path=/"}, "ok")
    config = _config(site.url("/", "localhost"), *options, *_secret_options(auth), guard=guard)
    engine = CrawlEngine(config)
    try:
        await engine._fetch_for_purpose(site.url("/page", "localhost"), "initial")
        decision = await engine._robots.check(site.url("/no", "localhost"))
        decision_ip = await engine._robots.check(site.url("/no"))
    finally:
        await engine.close()

    assert not decision.allowed and not decision_ip.allowed
    robots = [(host, path, headers) for host, path, headers in site.requests if path.startswith("/robots")]
    assert len(robots) >= 4
    for host, path, headers in robots:
        _assert_clean(headers)
    # The header's User-Agent is scoped to the seed host, and each hop gets its own host's.
    assert site.received("/robots.txt", "localhost")[0]["User-Agent"] == "MyBot/1"
    assert site.received("/robots.txt", "127.0.0.1")[0].get("User-Agent") != "MyBot/1"
    # The page itself still carries what was configured.
    page = site.received("/page")[0]
    assert (page["X-API-Key"], page["User-Agent"]) == ("fake-api-key", "MyBot/1")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends(*BACKENDS))
@pytest.mark.parametrize("status", [401, 403, 404])
async def test_a_refused_robots_txt_still_allows_the_host(site, backend, status):
    options, guard = BACKENDS[backend]
    site.routes["/robots.txt"] = (status, {}, "User-agent: *\nDisallow: /\n")
    engine = CrawlEngine(_config(site.url("/"), *options, *_secret_options("basic"), guard=guard))
    try:
        decision = await engine._robots.check(site.url("/page"))
    finally:
        await engine.close()

    assert decision.allowed
    assert len(site.received("/robots.txt")) == 1
    _assert_clean(site.received("/robots.txt")[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright", "pinned", "off"))
@pytest.mark.parametrize("cookie_option", ["flag", "file"])
async def test_domainless_cookies_stay_with_the_seeds_site(site, tmp_path, backend, cookie_option):
    options, guard = BACKENDS[backend]
    if cookie_option == "flag":
        cookies = ("--cookie", "sid=fake-cookie")
    else:
        path = tmp_path / "cookies.json"
        path.write_text(json.dumps([{"name": "sid", "value": "fake-cookie"}]), encoding="utf-8")
        cookies = ("--cookies-file", str(path))
    # A sitemap and a linked page on another site, both requested directly.
    site.routes["127.0.0.1/robots.txt"] = (
        200,
        {"Content-Type": "text/plain"},
        "Sitemap: http://localhost:{port}/sitemap.xml\n",
    )
    site.routes["127.0.0.1/"] = (200, {}, "<a href='http://localhost:{port}/other'>x</a>")
    config = _config(site.url("/"), *options, *cookies, "--offsite", guard=guard)
    config.max_concurrency = 1
    engine = CrawlEngine(config, store=MemoryStore())
    try:
        await engine.crawl_open([site.url("/")], max_urls=5)
    finally:
        await engine.close()

    assert site.received("/", "127.0.0.1")[0]["Cookie"] == "sid=fake-cookie"
    others = [headers for host, path, headers in site.requests if host == "localhost" and path != "/favicon.ico"]
    assert {"/sitemap.xml", "/other"} <= {path for host, path, _ in site.requests if host == "localhost"}
    for headers in others:
        _assert_clean(headers)


def _manifest(tmp_path, origin: str) -> str:
    now = datetime.now(timezone.utc)
    path = tmp_path / "scope.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "crawler-cli/scope-manifest/1",
                "authorization_reference": "TEST-1",
                "operator": "tests",
                "valid_from": (now - timedelta(days=1)).isoformat(),
                "valid_until": (now + timedelta(days=1)).isoformat(),
                "allowed_origins": [origin],
                "allowed_path_prefixes": ["/"],
                "excluded_path_prefixes": ["/private"],
                "allow_private_network": True,
            }
        ),
        encoding="utf-8",
    )
    return str(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright", "pinned", "off"))
@pytest.mark.parametrize("header", ["Location", "URI"])
@pytest.mark.parametrize("target", ["/private/x", "http://localhost:{port}/x"], ids=["path", "origin"])
async def test_scope_refuses_a_redirect_before_requesting_it(site, tmp_path, backend, header, target):
    if header == "URI" and backend not in ("aiohttp", "playwright"):
        pytest.skip("only aiohttp's own redirect following reads the URI header")
    options, guard = BACKENDS[backend]
    for path in ("/robots.txt", "/sitemap.xml", "/page"):
        site.routes[path] = (302, {header: target}, "")
    origin = f"http://127.0.0.1:{site.port}"
    config = _config(
        site.url("/"), *options, "--scope-manifest", _manifest(tmp_path, origin), "--allow-private-network", guard=guard
    )
    engine = CrawlEngine(config)
    skipped: list[str] = []
    try:
        # robots.txt, a sitemap document and a page, each redirecting out of scope.
        allowed = (await engine._robots.check(site.url("/page"))).allowed
        assert await engine._bounded_fetch_response(site.url("/sitemap.xml"), on_skip=skipped.append) is None
        engine.config.respect_robots_txt = False
        # Redirects the browser follows itself are ticket 435.
        result = None if backend == "playwright" else await engine.crawl(site.url("/page"))
    finally:
        await engine.close()

    assert not [path for _, path, _ in site.requests if path in ("/private/x", "/x")], site.requests
    assert not allowed
    reason = "path" if target.startswith("/") else "origin"
    assert skipped == [f"scope_manifest_denied:{reason}"]
    assert result is None or result.skip_reason == f"scope_manifest_denied:{reason}"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["aiohttp", "curl_cffi", "off"])
async def test_robots_txt_still_authenticates_to_the_proxy(site, backend):
    options, guard = BACKENDS[backend]
    config = _config(site.url("/"), *options, *_secret_options("bearer"), guard=guard)
    config.proxy, config.proxy_auth = site.url(""), "proxyuser:proxypass"
    engine = CrawlEngine(config)
    try:
        await engine._robots.check(site.url("/page"))
    finally:
        await engine.close()

    headers = dict(site.received("/robots.txt")[0])
    assert headers.pop("Proxy-Authorization") == "Basic cHJveHl1c2VyOnByb3h5cGFzcw=="
    _assert_clean(headers)
