"""What reaches a server: robots.txt carries no credentials, cookies stay with
the seeds' sites, and a scope manifest stops a redirect before it is requested."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.auth import AuthConfig
from crawler_cli.backends import _RedirectChain, _request_headers, limit_to_seed_sites
from crawler_cli.config import CrawlConfig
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


def _auth_options(auth: str, header: bool) -> tuple[str, ...]:
    return (*AUTH[auth], *(("--header", "X-API-Key: fake-api-key") if header else ()))


def _sent(auth: str) -> str:
    return {"bearer": "Bearer fake-bearer", "basic": "Basic ZmFrZTpmYWtl"}[auth]


def _local_names(monkeypatch) -> None:
    """Resolve the test's domains to the fixture, for aiohttp."""

    class Resolver(aiohttp.abc.AbstractResolver):
        def __init__(self, *args, **kwargs):
            pass

        async def resolve(self, host, port=0, family=socket.AF_INET):
            return [
                {"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}
            ]

        async def close(self):
            pass

    monkeypatch.setattr(aiohttp, "DefaultResolver", Resolver)
    monkeypatch.setattr(aiohttp.resolver, "DefaultResolver", Resolver)
    monkeypatch.setattr(aiohttp.connector, "DefaultResolver", Resolver)


HOSTS = ("site.test", "www.site.test", "other.test")


async def _engine_for(config: CrawlConfig, port: int, monkeypatch) -> CrawlEngine:
    """An engine whose requests for ``HOSTS`` reach the fixture, on every backend."""
    _local_names(monkeypatch)
    if config.backend == "playwright":
        # Imported here: the unit-test jobs run without the browser extra.
        from playwright.async_api._generated import BrowserType

        rules = ", ".join(f"MAP {host} 127.0.0.1" for host in HOSTS)
        launch = BrowserType.launch

        async def mapped_launch(self, *args, **kwargs):
            kwargs["args"] = [*kwargs.get("args", []), f"--host-resolver-rules={rules}"]
            return await launch(self, *args, **kwargs)

        monkeypatch.setattr(BrowserType, "launch", mapped_launch)
    resolve = [f"{host}:{port}:127.0.0.1" for host in HOSTS]
    original = AsyncSession.__init__

    def init(self, *args, **kwargs):
        kwargs["curl_options"] = {CurlOpt.RESOLVE: resolve}
        original(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "__init__", init)
    return CrawlEngine(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright", "pinned", "off"))
@pytest.mark.parametrize("auth", AUTH)
@pytest.mark.parametrize("header", [False, True], ids=["auth-only", "with-header"])
@pytest.mark.parametrize("seed_host", ["site.test", "127.0.0.1"], ids=["domain-seed", "ip-seed"])
async def test_auth_credentials_stay_with_the_seeds_site(site, monkeypatch, backend, auth, header, seed_host):
    if backend == "pinned" and seed_host == "site.test":
        pytest.skip("the pinned guard resolves names itself")
    options, guard = BACKENDS[backend]
    seed = site.url("/", seed_host)
    config = _config(seed, *options, *_auth_options(auth, header), guard=guard)
    config.respect_robots_txt = False
    others = ["www.site.test", "other.test"] if seed_host == "site.test" else ["localhost"]
    if backend == "pinned":
        others = ["localhost"]
    # A direct request to each host, and a redirect from the seed to each.
    for other in others:
        site.routes[f"{seed_host}/to-{other}"] = (302, {"Location": f"http://{other}:{{port}}/landed"}, "")
    engine = await _engine_for(config, site.port, monkeypatch)
    try:
        await engine.crawl(seed)
        for other in others:
            await engine.crawl(site.url("/direct", other))
            await engine.crawl(site.url(f"/to-{other}", seed_host))
    finally:
        await engine.close()

    assert site.received("/", seed_host)[0]["Authorization"] == _sent(auth)
    for other in others:
        expected = _sent(auth) if other == "www.site.test" else None
        direct = site.received("/direct", other)[0]
        landed = site.received("/landed", other)[0]
        assert (direct.get("Authorization"), landed.get("Authorization")) == (expected, expected), other
        # --header keeps its own scope: the seed host, and redirects within its site.
        assert "X-API-Key" not in direct
        assert ("X-API-Key" in landed) is (header and other == "www.site.test")
    assert ("X-API-Key" in site.received("/", seed_host)[0]) is header


@pytest.mark.parametrize(
    ("seeds", "url", "allowed"),
    [
        (["http://10.0.0.1:8080/"], "http://10.0.0.1:8080/x", True),
        (["http://10.0.0.1/"], "http://99.9.0.1/x", False),
        (["http://localhost/"], "http://a.localhost/x", False),
        (["https://site.test/"], "https://www.site.test/x", True),
        (["https://site.test/"], "http://site.test/x", False),
        (["http://site.test/"], "https://site.test/x", True),
        (["http://site.test/"], "http://site.test/x", True),
        (["https://site.test/", "http://site.test/old"], "http://site.test/x", False),
        (["https://site.test/", "http://other.test/"], "http://other.test/x", True),
    ],
)
def test_unscoped_credentials_and_cookies_follow_one_rule(seeds, url, allowed):
    config = CrawlConfig(auth=AuthConfig(auth_type="bearer", token="fake-bearer"), cookies={"sid": "fake-cookie"})
    limit_to_seed_sites(config, seeds)
    headers = _request_headers(config, url)

    assert ("Authorization" in headers, "Cookie" in headers) == (allowed, allowed)


def test_an_explicit_auth_domain_keeps_its_own_matching():
    config = CrawlConfig(auth=AuthConfig(auth_type="bearer", token="fake-bearer", domain="other.test"))
    limit_to_seed_sites(config, ["https://site.test/"])

    assert "Authorization" in _request_headers(config, "http://other.test/x")
    assert "Authorization" not in _request_headers(config, "https://site.test/x")


@pytest.mark.parametrize(
    ("first", "hop", "kept"),
    [
        ("http://site.test/", "https://site.test/", True),
        ("http://site.test/", "https://www.site.test/", True),
        ("https://site.test/", "http://site.test/", False),
        ("http://site.test/", "http://site.test:8080/", False),
        ("http://site.test/", "http://other.test/", False),
    ],
)
def test_auth_credentials_across_a_redirect(first, hop, kept):
    config = CrawlConfig(auth=AuthConfig(auth_type="bearer", token="fake-bearer"))
    limit_to_seed_sites(config, [first])
    chain = _RedirectChain(first)
    chain.visit(hop)

    assert ("Authorization" in _request_headers(config, hop, chain)) is kept


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("http://site.test:3000/x", True),
        ("http://www.site.test:3000/x", True),
        ("https://site.test/x", True),
        ("http://site.test:4000/x", False),
    ],
)
def test_auth_credentials_keep_to_the_seeds_ports(url, allowed):
    config = CrawlConfig(auth=AuthConfig(auth_type="bearer", token="fake-bearer"), cookies={"sid": "fake-cookie"})
    limit_to_seed_sites(config, ["http://site.test:3000/"])
    headers = _request_headers(config, url)

    # A cookie ignores ports, as it does in a browser.
    assert ("Authorization" in headers, "Cookie" in headers) == (allowed, True)
