"""What reaches a server: robots.txt carries no credentials, cookies stay with
the seeds' sites, and a scope manifest stops a redirect before it is requested."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from crawler_cli import __main__ as cli
from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.auth import AuthConfig
from crawler_cli.backends import _RedirectChain, _request_headers, seed_scope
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
        # One run seeded with *seed*; on its own each crawl would be its own seed.
        with seed_scope([seed]):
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
    with seed_scope(seeds):
        headers = _request_headers(config, url)

        assert ("Authorization" in headers, "Cookie" in headers) == (allowed, allowed)


def test_an_explicit_auth_domain_keeps_its_own_matching():
    config = CrawlConfig(auth=AuthConfig(auth_type="bearer", token="fake-bearer", domain="other.test"))
    with seed_scope(["https://site.test/"]):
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
    with seed_scope([first]):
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
    with seed_scope(["http://site.test:3000/"]):
        headers = _request_headers(config, url)

        # A cookie ignores ports, as it does in a browser.
        assert ("Authorization" in headers, "Cookie" in headers) == (allowed, True)


def _seen(site, host: str, path: str) -> tuple[bool, bool]:
    """Whether the last such request carried the cookie and the credentials."""
    headers = site.received(path, host)[-1]
    return "sid=fake-cookie" in headers.get("Cookie", ""), headers.get("Authorization") == "Bearer fake-bearer"


def _run_config(site, backend: str, host: str = "site.test"):
    options, guard = BACKENDS[backend]
    seed = site.url("/", host)
    config = _config(seed, *options, "--cookie", "sid=fake-cookie", *AUTH["bearer"], guard=guard)
    config.respect_robots_txt = False
    return config


def _redirects(site, source: str, path: str, target: str) -> None:
    site.routes[f"{source}{path}"] = (302, {"Location": f"http://{target}:{{port}}/landed"}, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright", "off"))
@pytest.mark.parametrize("new_engine", [False, True], ids=["same-engine", "same-config"])
async def test_each_run_takes_its_sites_from_its_own_seeds(site, monkeypatch, backend, new_engine):
    config = _run_config(site, backend)
    _redirects(site, "other.test", "/to-first", "site.test")
    engine = await _engine_for(config, site.port, monkeypatch)
    try:
        await engine.crawl_list([site.url("/", "site.test")])
        if new_engine:
            await engine.close()
            engine = CrawlEngine(config)
        await engine.crawl_list([site.url("/", "other.test"), site.url("/to-first", "other.test")])
    finally:
        await engine.close()

    assert _seen(site, "site.test", "/") == (True, True)
    assert _seen(site, "other.test", "/") == (True, True)
    # The first run's site is not one of the second's.
    assert _seen(site, "site.test", "/landed") == (False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright"))
async def test_a_run_with_other_seeds_does_not_reuse_the_cookie_jar(site, monkeypatch, backend):
    config = _run_config(site, backend)
    site.routes["site.test/"] = (200, {"Set-Cookie": "session=fake-jar; Path=/"}, "ok")
    _redirects(site, "other.test", "/to-first", "site.test")
    engine = await _engine_for(config, site.port, monkeypatch)
    try:
        await engine.crawl(site.url("/", "site.test"))
        await engine.crawl(site.url("/to-first", "other.test"))
    finally:
        await engine.close()

    assert "fake-jar" not in site.received("/landed", "site.test")[0].get("Cookie", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright", "off"))
async def test_concurrent_runs_on_one_engine_keep_their_own_sites(site, monkeypatch, backend):
    config = _run_config(site, backend)
    _redirects(site, "site.test", "/to-other", "other.test")
    engine = await _engine_for(config, site.port, monkeypatch)
    try:
        await asyncio.gather(
            engine.crawl_list([site.url("/to-other", "site.test"), site.url("/a", "site.test")]),
            engine.crawl_list([site.url("/b", "other.test"), site.url("/c", "other.test")]),
        )
    finally:
        await engine.close()

    assert _seen(site, "site.test", "/a") == (True, True)
    assert _seen(site, "other.test", "/b") == (True, True)
    assert _seen(site, "other.test", "/c") == (True, True)
    assert _seen(site, "other.test", "/landed") == (False, False)


@pytest.mark.asyncio
async def test_a_resumed_run_keeps_the_original_runs_seeds(site, monkeypatch):
    config = _run_config(site, "aiohttp")
    config.same_host_only = False
    store = MemoryStore()
    engine = await _engine_for(config, site.port, monkeypatch)
    engine.store = store
    try:
        await engine.crawl_open([site.url("/", "site.test")], max_urls=1, run_id="run-1")
        # Left queued, as by a run that stopped early.
        await store.enqueue_frontier([(site.url("/later", "site.test"), 1, None)], run_id="run-1")
        # Resumed as by another process: a new engine and a new config.
        await engine.close()
        config = _run_config(site, "aiohttp")
        config.same_host_only = False
        engine = await _engine_for(config, site.port, monkeypatch)
        engine.store = store
        await engine.crawl_open(
            [site.url("/added", "other.test")],
            max_urls=10,
            run_id="run-1",
            resume=True,
            allow_run_config_mismatch=True,
        )
    finally:
        await engine.close()

    assert _seen(site, "site.test", "/later") == (True, True)
    for headers in site.received("/added", "other.test"):
        assert "Authorization" not in headers and "Cookie" not in headers


@pytest.mark.asyncio
async def test_a_fetch_outside_any_run_sends_nothing_unscoped(site, monkeypatch):
    engine = await _engine_for(_run_config(site, "aiohttp"), site.port, monkeypatch)
    try:
        await engine._bounded_fetch_response(site.url("/loose", "site.test"))
        # A redirect hop followed by the caller is not a seed either.
        await engine.crawl(site.url("/hop", "other.test"), purpose="redirect")
    finally:
        await engine.close()

    assert _seen(site, "site.test", "/loose") == (False, False)
    assert _seen(site, "other.test", "/hop") == (False, False)


@pytest.mark.playwright_smoke
@pytest.mark.asyncio
async def test_browser_sends_domainless_cookies_across_the_seeds_site_only(site, monkeypatch):
    config = _run_config(site, "playwright")

    def script(url: str) -> str:
        # Synchronous, so the request is made before the page counts as loaded.
        return f"try {{ const x = new XMLHttpRequest(); x.open('GET', '{url}', false); x.send(); }} catch (e) {{}}"

    site.routes["site.test/"] = (
        200,
        {},
        '<img src="http://www.site.test:{port}/image"><img src="http://other.test:{port}/image">'
        '<img src="http://www.site.test:{port}/away">'
        f"<script>{script('http://www.site.test:{port}/data')}</script>",
    )
    site.routes["www.site.test/away"] = (302, {"Location": "http://other.test:{port}/via"}, "")
    site.routes["other.test/via"] = (302, {"Location": "http://www.site.test:{port}/back"}, "")
    engine = await _engine_for(config, site.port, monkeypatch)
    try:
        await engine.crawl(site.url("/", "site.test"))
    finally:
        await engine.close()

    for path in ("/image", "/data", "/away"):
        assert "sid=fake-cookie" in site.received(path, "www.site.test")[0].get("Cookie", ""), path
    assert "Cookie" not in site.received("/image", "other.test")[0]
    assert "Cookie" not in site.received("/via", "other.test")[0]
    # Dropped when the chain left the site, and not restored on the way back.
    assert "Cookie" not in site.received("/back", "www.site.test")[0]


def test_a_dropped_domainless_cookie_is_not_restored():
    config = CrawlConfig(cookies={"sid": "fake-cookie"})
    with seed_scope(["https://site.test/", "http://site.test/old"]):
        chain = _RedirectChain("http://site.test/old")
        sent = []
        for hop in ("http://site.test/old", "https://site.test/new"):
            chain.visit(hop)
            sent.append("Cookie" in _request_headers(config, hop, chain))

    assert sent == [False, False]


@pytest.mark.asyncio
async def test_ai_governance_reads_robots_txt_as_robots_txt(site, monkeypatch, tmp_path):
    # A name, not an address: aiohttp keeps no cookie for an address.
    origin = site.url("", "localhost")
    # A cookie the site set earlier in the probe must not come back with robots.txt.
    site.routes["/llms.txt"] = (200, {"Set-Cookie": "session=fake-jar; Path=/"}, "hello")
    site.routes["/llms-full.txt"] = (200, {}, "hello")
    reports = SimpleNamespace(
        _run_id=AsyncMock(return_value="qa"),
        technical_audit_context=AsyncMock(
            return_value={"seed_hosts": [f"localhost:{site.port}"], "seed_origins": [origin]}
        ),
        https_response_headers=AsyncMock(return_value=[]),
    )
    original = cli._probe_engine_config

    def local_config(*args):
        config = original(*args)
        config.allow_private_network = True
        config.allow_network_cidrs = ["127.0.0.0/8", "::1/128"]
        return config

    monkeypatch.setattr(cli, "_probe_engine_config", local_config)
    monkeypatch.setattr(cli, "_store_from_args", lambda args: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(cli, "CrawlReports", lambda *_, **__: reports)
    args = cli._build_parser().parse_args(
        [
            "technical-audit-observations",
            "--crawl-run-id",
            "qa",
            "--out",
            str(tmp_path / "out.json"),
            "--ai-governance",
            # aiohttp's pinned guard keeps no jar between requests; this client does.
            "--http-backend",
            "curl_cffi",
            "--probe-delay",
            "0",
        ]
    )

    assert await cli._run_technical_audit_observations(args) == cli.EXIT_SUCCESS
    assert len(site.received("/robots.txt")) == 2
    for headers in site.received("/robots.txt"):
        _assert_clean(headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["aiohttp", "curl_cffi", "pinned"])
async def test_a_robots_redirect_refused_by_the_manifest_is_named(site, tmp_path, caplog, backend):
    options, guard = BACKENDS[backend]
    seed = site.url("/page")
    config = _config(seed, *options, "--scope-manifest", _manifest(tmp_path, site.url("")), guard=guard)
    site.routes["/robots.txt"] = (302, {"Location": "/private/robots.txt"}, "")
    engine = CrawlEngine(config)
    try:
        with caplog.at_level(logging.WARNING):
            result = await engine.crawl(seed)
    finally:
        await engine.close()

    # Unreachable robots.txt still disallows the host, and nothing outside the manifest is asked.
    assert result.skip_reason == "robots_txt_disallow"
    assert not site.received("/private/robots.txt") and not site.received("/page")
    denied = [record for record in caplog.records if getattr(record, "event", "") == "scope_manifest_denied"]
    assert denied and f"scope_manifest_denied:{denied[0].reason}" in denied[0].getMessage()
    assert "robots.txt fetch failed" not in caplog.text


@pytest.mark.asyncio
async def test_a_challenged_robots_txt_read_is_not_retried_in_a_browser(site, monkeypatch):
    config = _config(site.url("/"), "--cookie", "sid=fake-cookie")
    config.challenge_escalate_to_browser = True
    config.respect_robots_txt = False
    site.routes["/robots.txt"] = (403, {"cf-mitigated": "challenge"}, "Just a moment...")
    engine = CrawlEngine(config)
    escalate = AsyncMock(side_effect=AssertionError("the browser would send cookies"))
    monkeypatch.setattr(CrawlEngine, "_get_challenge_backend", escalate)
    reasons: list[str] = []
    try:
        response = await engine._bounded_fetch_response(
            site.url("/robots.txt"), on_skip=reasons.append, purpose="robots"
        )
    finally:
        await engine.close()

    assert response is None and reasons[0].startswith("challenge:")
    assert not escalate.await_count


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright", "pinned", "off"))
@pytest.mark.parametrize("option", ["auth", "header"])
async def test_credentials_dropped_on_a_hop_are_not_restored(site, monkeypatch, backend, option):
    options, guard = BACKENDS[backend]
    # The same server on a port no seed names.
    other = Site()
    app = web.Application()
    app.router.add_get("/{tail:.*}", other.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    other.port = runner.addresses[0][1]
    seed = site.url("/")
    credentials = AUTH["bearer"] if option == "auth" else ("--header", "Authorization: Bearer fake-bearer")
    config = _config(seed, *options, *credentials, guard=guard)
    config.respect_robots_txt = False
    site.routes["/start"] = (302, {"Location": other.url("/away")}, "")
    other.routes["/away"] = (302, {"Location": site.url("/back")}, "")
    engine = await _engine_for(config, site.port, monkeypatch)
    try:
        with seed_scope([seed]):
            await engine.crawl(site.url("/start"))
    finally:
        await engine.close()
        await runner.cleanup()

    assert site.received("/start")[0]["Authorization"] == "Bearer fake-bearer"
    assert "Authorization" not in other.received("/away")[0]
    assert "Authorization" not in site.received("/back")[0]


def test_auth_dropped_on_an_http_hop_is_not_restored_on_the_upgrade():
    config = CrawlConfig(auth=AuthConfig(auth_type="bearer", token="fake-bearer"))
    with seed_scope(["https://site.test/"]):
        chain = _RedirectChain("http://site.test/")
        sent = []
        for hop in ("http://site.test/", "https://site.test/"):
            chain.visit(hop)
            sent.append("Authorization" in _request_headers(config, hop, chain))

    assert sent == [False, False]


def test_header_values_dropped_on_a_hop_are_not_restored():
    auth = AuthConfig(custom_headers={"X-API-Key": "fake-api-key"}, headers_domain="site.test")
    config = CrawlConfig(auth=auth)
    first = "http://www.site.test/"
    chain = _RedirectChain(first)
    sent = []
    for hop in (first, "http://site.test/", first, "http://site.test/"):
        chain.visit(hop)
        sent.append("X-API-Key" in _request_headers(config, hop, chain))

    assert sent == [False, True, False, False]


def _set_session(site, host: str) -> None:
    site.routes[f"{host}/login"] = (200, {"Set-Cookie": "session=fake-jar; Path=/"}, "ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright"))
async def test_a_run_keeps_its_login_while_another_run_starts(site, monkeypatch, backend):
    _set_session(site, "site.test")
    engine = await _engine_for(_run_config(site, backend), site.port, monkeypatch)
    logged_in, other_done = asyncio.Event(), asyncio.Event()

    async def first() -> None:
        with seed_scope([site.url("/", "site.test")]):
            await engine.crawl(site.url("/login", "site.test"))
            logged_in.set()
            # No page of this run is open while the other one works.
            await other_done.wait()
            await engine.crawl(site.url("/next", "site.test"))

    async def second() -> None:
        await logged_in.wait()
        await engine.crawl(site.url("/", "other.test"))
        other_done.set()

    try:
        await asyncio.wait_for(asyncio.gather(first(), second()), timeout=60)
    finally:
        await engine.close()

    assert "session=fake-jar" in site.received("/next", "site.test")[0].get("Cookie", "")
    assert "fake-jar" not in site.received("/", "other.test")[0].get("Cookie", "")


async def _live(engine: CrawlEngine) -> int:
    """How many clients or browser contexts the backend holds."""
    backend = engine.backend
    if engine.config.backend == "playwright":
        # Contexts are closed in the background.
        await asyncio.gather(*backend._slots._closing)
        return len(backend._browser.contexts)
    return len(backend._scoped.items)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright"))
async def test_only_the_last_idle_client_is_kept(site, monkeypatch, backend):
    _set_session(site, "site.test")
    engine = await _engine_for(_run_config(site, backend), site.port, monkeypatch)
    held = []
    try:
        for host, path in (
            ("site.test", "/login"),
            ("site.test", "/again"),
            ("other.test", "/"),
            ("www.site.test", "/"),
            ("site.test", "/later"),
        ):
            await engine.crawl(site.url(path, host))
            held.append(await _live(engine))
    finally:
        await engine.close()

    assert held == [1, 1, 1, 1, 1]
    # Repeated calls for one site reuse it; coming back to it later starts clean.
    assert "session=fake-jar" in site.received("/again", "site.test")[0].get("Cookie", "")
    assert "fake-jar" not in site.received("/later", "site.test")[0].get("Cookie", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", _backends("aiohttp", "curl_cffi", "playwright"))
@pytest.mark.parametrize("ending", ["error", "cancel"])
async def test_a_run_that_fails_or_is_cancelled_releases_its_client(site, monkeypatch, backend, ending):
    engine = await _engine_for(_run_config(site, backend), site.port, monkeypatch)
    fetched = asyncio.Event()

    async def run(host: str) -> None:
        with seed_scope([site.url("/", host)]):
            # As a probe's own wrap does inside a run.
            with seed_scope([site.url("/", "www.site.test")]):
                await engine.crawl(site.url("/", host))
            fetched.set()
            if ending == "error":
                raise RuntimeError("stop")
            await asyncio.Event().wait()

    try:
        for host in ("site.test", "other.test"):
            fetched.clear()
            task = asyncio.create_task(run(host))
            await asyncio.wait_for(fetched.wait(), timeout=60)
            if ending == "cancel":
                task.cancel()
            with pytest.raises(RuntimeError if ending == "error" else asyncio.CancelledError):
                await task
        await engine.crawl(site.url("/", "www.site.test"))

        assert await _live(engine) == 1
    finally:
        await engine.close()
