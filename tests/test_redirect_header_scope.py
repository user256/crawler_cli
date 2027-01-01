"""Which configured headers follow a redirect, per backend."""

from __future__ import annotations

from collections.abc import AsyncIterator
import socket
from types import SimpleNamespace
from urllib.parse import urlparse

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
from multidict import CIMultiDict

from crawler_cli.auth import AuthConfig
from crawler_cli.engine import CrawlEngine
from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.archive import discover_historical_urls
from crawler_cli.backends import (
    AiohttpBackend,
    CurlCffiBackend,
    _guarded_request_headers,
    _RedirectChain,
)
from crawler_cli.config import CrawlConfig
from crawler_cli.cookies import Cookie
from crawler_cli.portal_policy import PinnedConnection
from test_crawler_zero_redirects import _backend

HOSTS = ("site.test", "www.site.test", "other.test")
SENT = ("X-API-Key", "Authorization", "User-Agent")


class Seen(dict):
    def __init__(self):
        super().__init__()
        self.raw = {}


@pytest_asyncio.fixture
async def server() -> AsyncIterator[tuple[int, Seen]]:
    seen = Seen()

    async def handler(request: web.Request) -> web.StreamResponse:
        host = request.host.rsplit(":", 1)[0]
        seen[host] = tuple(request.headers.get(name) for name in SENT)
        seen.raw[host] = dict(request.headers)
        target = request.query.get("to")
        if target:
            raise web.HTTPFound(f"http://{target}:{request.url.port}/")
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield runner.addresses[0][1], seen
    finally:
        await runner.cleanup()


@pytest.fixture
def local_dns(monkeypatch):
    class Resolver(aiohttp.abc.AbstractResolver):
        def __init__(self, *args, **kwargs):
            pass

        async def resolve(self, host, port=0, family=socket.AF_INET):
            return [
                {"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0, "flags": 0}
            ]

        async def close(self):
            pass

    monkeypatch.setattr(aiohttp.connector, "DefaultResolver", Resolver)


def _stub_backend(hops: list[str], **config):
    responses = {url: (302, {"location": after}, b"") for url, after in zip(hops, hops[1:])}
    responses[hops[-1]] = (200, {"Content-Type": "text/html"}, b"ok")
    return _backend(responses, **config)


def _cli_config(url: str, *options: str) -> CrawlConfig:
    return _build_config(_build_parser().parse_args(["crawl", url, "--destination-guard", "off", *options]))


HEADERS = (
    "--header",
    "X-API-Key: secret",
    "--header",
    "Authorization: Bearer token",
    "--header",
    "User-Agent: agent/1",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize(("target", "api_key"), [("www.site.test", "secret"), ("other.test", None)])
async def test_custom_headers_follow_only_within_the_registrable_domain(
    server, local_dns, backend_name, target, api_key
):
    port, seen = server
    config = _cli_config(f"http://site.test:{port}/", "--http-backend", backend_name, *HEADERS)
    if backend_name == "aiohttp":
        backend = AiohttpBackend(config)
    else:
        backend = CurlCffiBackend(config)
        resolve = [f"{host}:{port}:127.0.0.1" for host in HOSTS]
        backend._session = AsyncSession(curl_options={CurlOpt.RESOLVE: resolve})
    try:
        await backend.fetch(f"http://site.test:{port}/?to={target}")
    finally:
        await backend.close()
    assert seen["site.test"] == ("secret", "Bearer token", "agent/1")
    assert seen[target] == (api_key, None, "agent/1")


@pytest.mark.parametrize(
    ("hops", "kept"),
    [
        (("https://example.co.uk/", "https://www.example.co.uk/"), True),
        (("http://example.co.uk/", "https://www.example.co.uk/"), True),
        (("https://example.co.uk/", "http://example.co.uk/"), False),
        (("https://example.co.uk/", "https://other.co.uk/"), False),
        (("https://a.github.io/", "https://b.github.io/"), False),
        (("http://10.0.0.1/", "http://192.168.0.1/"), False),
        # Once lost, custom headers are never restored later in the chain.
        (("http://site.test/", "https://site.test/", "http://site.test/"), False),
        (("http://site.test/", "https://site.test/", "http://site.test/", "https://site.test/"), False),
        (("https://site.test/", "https://other.test/", "https://site.test/"), False),
    ],
)
def test_redirect_chain_scope(hops, kept):
    chain = _RedirectChain(hops[0])
    for hop in hops[1:]:
        chain.visit(hop)
    assert chain.custom_allowed is kept


CREDENTIALS = {"Authorization": "Bearer t", "Cookie": "s=1", "Proxy-Authorization": "Basic p"}


def _sent_credentials(headers) -> set[str]:
    return {name for name in CREDENTIALS if name in headers}


@pytest.mark.parametrize(
    ("hops", "custom", "credentials"),
    [
        (("https://site.test/", "https://site.test/next"), True, True),
        (("https://site.test/", "https://www.site.test/"), True, False),
        (("https://site.test/", "https://other.test/"), False, False),
        (("http://site.test/", "https://site.test/", "http://site.test/"), False, False),
    ],
)
def test_guarded_path_scopes_library_credentials(hops, custom, credentials):
    config = CrawlConfig(request_headers={**CREDENTIALS, "X-API-Key": "secret"})
    chain = _RedirectChain(hops[0])
    for hop in hops[1:]:
        chain.visit(hop)
    headers = _guarded_request_headers(config, hops[-1], minimal=False, chain=chain)
    assert ("X-API-Key" in headers) is custom
    assert _sent_credentials(headers) == (set(CREDENTIALS) if credentials else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize("target", ["www.site.test", "other.test"])
async def test_library_credentials_stay_on_the_exact_origin(server, local_dns, backend_name, target):
    port, seen = server
    config = CrawlConfig(backend=backend_name, destination_guard="off", request_headers=dict(CREDENTIALS))
    if backend_name == "aiohttp":
        backend = AiohttpBackend(config)
    else:
        backend = CurlCffiBackend(config)
        resolve = [f"{host}:{port}:127.0.0.1" for host in HOSTS]
        backend._session = AsyncSession(curl_options={CurlOpt.RESOLVE: resolve})
    try:
        await backend.fetch(f"http://site.test:{port}/?to={target}")
    finally:
        await backend.close()
    assert seen["site.test"][1] == "Bearer t"
    assert seen[target][1] is None
    assert set(seen.raw[target]) & set(CREDENTIALS) == set()


class _LocalPolicy:
    async def authorize(self, url, purpose):
        parsed = urlparse(url)
        return PinnedConnection(parsed.hostname, parsed.port, "127.0.0.1")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["www.site.test", "other.test"])
async def test_guarded_redirect_keeps_library_credentials_on_the_exact_origin(server, target):
    port, seen = server
    config = CrawlConfig(
        portal_connection_policy=_LocalPolicy(), challenge_escalate_to_browser=False, request_headers=dict(CREDENTIALS)
    )
    await AiohttpBackend(config).fetch_for_purpose(f"http://site.test:{port}/?to={target}", "page")
    assert set(CREDENTIALS) <= set(seen.raw["site.test"])
    assert not set(CREDENTIALS) & set(seen.raw[target])


@pytest.mark.asyncio
async def test_curl_does_not_restore_custom_headers_after_a_downgrade():
    hops = ["http://e.test/a", "https://e.test/b", "http://e.test/c", "https://e.test/d"]
    backend, session = _stub_backend(hops, request_headers={"X-API-Key": "secret"})
    await backend.fetch(hops[0])
    assert ["X-API-Key" in kwargs["headers"] for _, kwargs in session.calls] == [True, True, False, False]


@pytest.mark.asyncio
async def test_archive_service_gets_only_the_user_agent(monkeypatch):
    sent: list[dict[str, str]] = []

    async def fake_cdx(endpoint, config, headers):
        sent.append(headers)
        return []

    monkeypatch.setattr("crawler_cli.archive._fetch_cdx_urls", fake_cdx)
    config = CrawlConfig(request_headers={"user-agent": "agent/2", "X-API-Key": "secret"})
    await discover_historical_urls("site.test", config)
    assert sent == [{"user-agent": "agent/2"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_jar_cookie", [False, True], ids=["no-jar-cookie", "jar-cookie"])
async def test_aiohttp_redirect_sends_only_the_destinations_own_cookies(with_jar_cookie):
    seen: dict[tuple[str, str], list[str]] = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        seen[request.host.rsplit(":", 1)[0], request.path] = request.headers.getall("Cookie", [])
        if request.path == "/go":
            raise web.HTTPFound(f"http://localhost:{request.url.port}/end")
        response = web.Response(text="ok", content_type="text/html")
        if request.path == "/set":
            response.set_cookie("server", "jar")
        return response

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    scoped = [Cookie(name="dest", value="1", domain="localhost", path="/")] if with_jar_cookie else []
    backend = AiohttpBackend(
        CrawlConfig(request_headers={"Cookie": "session=secret"}, scoped_cookies=scoped, destination_guard="off")
    )
    try:
        if with_jar_cookie:
            await backend.fetch(f"http://localhost:{port}/set")
        await backend.fetch(f"http://127.0.0.1:{port}/go")
    finally:
        await backend.close()
        await runner.cleanup()

    assert "secret" in "".join(seen["127.0.0.1", "/go"])
    landed = "; ".join(seen["localhost", "/end"])
    assert "secret" not in landed
    assert sorted(filter(None, landed.split("; "))) == (["dest=1", "server=jar"] if with_jar_cookie else [])


@pytest.mark.asyncio
async def test_aiohttp_drops_credentials_that_an_older_aiohttp_leaves_on_a_redirect():
    """aiohttp 3.12.0, which our pin allows, removes only Authorization off-origin."""
    credentials = {"Cookie": "session=secret", "Proxy-Authorization": "Basic secret"}
    backend = AiohttpBackend(CrawlConfig(request_headers=credentials, destination_guard="off"))
    (scope,) = backend._redirect_header_kwargs("http://site.test/")["middlewares"]

    async def send(request):
        return request.headers

    survived = SimpleNamespace(url="http://other.test/", headers=CIMultiDict(credentials))
    assert dict(await scope(survived, send)) == {}


def _cli_cookie_config(url: str, backend_name: str) -> CrawlConfig:
    return _cli_config(url, "--http-backend", backend_name, "--cookie", "session=secret")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize(("target", "cookie"), [("www.site.test", "session=secret"), ("other.test", None)])
async def test_cli_cookie_follows_only_within_the_registrable_domain(server, local_dns, backend_name, target, cookie):
    port, seen = server
    config = _cli_cookie_config(f"http://site.test:{port}/", backend_name)
    if backend_name == "aiohttp":
        backend = AiohttpBackend(config)
    else:
        backend = CurlCffiBackend(config)
        resolve = [f"{host}:{port}:127.0.0.1" for host in HOSTS]
        backend._session = AsyncSession(curl_options={CurlOpt.RESOLVE: resolve})
    try:
        await backend.fetch(f"http://site.test:{port}/?to={target}")
        redirected = seen.raw[target].get("Cookie")
        # A URL requested directly still gets the cookie, whatever its host.
        await backend.fetch(f"http://{target}:{port}/")
    finally:
        await backend.close()
    assert redirected == cookie
    assert seen.raw[target]["Cookie"] == "session=secret"


@pytest.mark.parametrize(
    ("hops", "expected"),
    [
        (("https://site.test/", "https://www.site.test/"), "d=1; wide=2"),
        (("https://site.test/", "https://other.test/"), "own=3"),
        (("https://site.test/", "http://site.test/"), "wide=2"),
        (("https://site.test/", "https://other.test/", "https://site.test/"), "wide=2"),
    ],
    ids=["same-site", "cross-site", "downgrade", "returned"],
)
def test_guarded_path_scopes_domainless_cookies(hops, expected):
    cookies = [
        Cookie(name="d", value="1"),
        Cookie(name="wide", value="2", domain="site.test"),
        Cookie(name="own", value="3", domain="other.test"),
    ]
    chain = _RedirectChain(hops[0])
    for hop in hops[1:]:
        chain.visit(hop)
    config = CrawlConfig(scoped_cookies=cookies)
    assert _guarded_request_headers(config, hops[-1], minimal=False, chain=chain).get("Cookie") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
async def test_path_scoped_cookie_does_not_follow_a_redirect_out_of_its_path(backend_name):
    seen: dict[str, str | None] = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        seen[request.path] = request.headers.get("Cookie")
        if request.path == "/private":
            raise web.HTTPFound("/public")
        return web.Response(text="ok", content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}/private"
    config = _cli_config(url, "--http-backend", backend_name)
    config.scoped_cookies = [Cookie(name="p", value="1", path="/private")]
    backend = (AiohttpBackend if backend_name == "aiohttp" else CurlCffiBackend)(config)
    try:
        await backend.fetch(url)
    finally:
        await backend.close()
        await runner.cleanup()
    assert seen == {"/private": "p=1", "/public": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize("domain", ["", "localhost"], ids=["cli-cookie", "domain-cookie"])
async def test_configured_cookie_wins_over_the_sites_set_cookie(backend_name, domain):
    seen: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        seen[:] = request.headers.getall("Cookie", [])
        if request.path == "/set":
            response = web.HTTPFound("/next")
            response.set_cookie("session", "expired")
            response.set_cookie("other", "1")
            raise response
        return web.Response(text="ok", content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    # A named host: aiohttp stores no cookies for an IP address.
    base = f"http://localhost:{runner.addresses[0][1]}"
    config = _cli_config(base, "--http-backend", backend_name)
    config.scoped_cookies = [Cookie(name="session", value="secret", domain=domain)]
    backend = (AiohttpBackend if backend_name == "aiohttp" else CurlCffiBackend)(config)
    try:
        for path in ("/set", "/later"):
            await backend.fetch(base + path)
            pairs = [pair.strip() for header in seen for pair in header.split(";")]
            assert sorted(pairs) == ["other=1", "session=secret"], path
    finally:
        await backend.close()
        await runner.cleanup()


@pytest.mark.parametrize(
    ("cookies", "url", "expected"),
    [
        # The longest matching path, whatever the order.
        ([("a", "root", "", "/"), ("a", "account", "", "/account")], "http://x.test/account/1", "account"),
        ([("a", "account", "", "/account"), ("a", "root", "", "/")], "http://x.test/account", "account"),
        ([("a", "root", "", "/"), ("a", "account", "", "/account")], "http://x.test/other", "root"),
        # Then the most specific domain, then host-only over a domain cookie.
        ([("a", "www", "www.x.test", "/"), ("a", "apex", ".x.test", "/")], "http://www.x.test/", "www"),
        ([("a", "host", "x.test", "/"), ("a", "dot", ".x.test", "/")], "http://x.test/", "host"),
        ([("a", "dot", ".x.test", "/"), ("a", "cli", "", "/")], "http://x.test/", "dot"),
        # Then the one configured last.
        ([("a", "first", "", "/"), ("a", "last", "", "/")], "http://x.test/", "last"),
    ],
)
def test_one_configured_cookie_is_sent_per_name(cookies, url, expected):
    config = CrawlConfig(scoped_cookies=[Cookie(name=n, value=v, domain=d, path=p) for n, v, d, p in cookies])
    assert _guarded_request_headers(config, url, minimal=False)["Cookie"] == f"a={expected}"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
async def test_overlapping_cookie_scopes_are_sent_once(backend_name):
    seen: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        seen[:] = request.headers.getall("Cookie", [])
        return web.Response(text="ok", content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}/account"
    config = _cli_config(url, "--http-backend", backend_name)
    config.scoped_cookies = [
        Cookie(name="session", value="root"),
        Cookie(name="session", value="deep", path="/account"),
    ]
    backend = (AiohttpBackend if backend_name == "aiohttp" else CurlCffiBackend)(config)
    try:
        await backend.fetch(url)
    finally:
        await backend.close()
        await runner.cleanup()
    assert seen == ["session=deep"]


MIXED_COOKIES = ("--header", "Cookie: shared=header; onlyheader=1", "--cookie", "shared=cookie; onlycookie=2")
MERGED = ["onlycookie=2", "onlyheader=1", "shared=cookie"]


def _pairs(value: str | None) -> list[str]:
    return sorted(pair.strip() for pair in (value or "").split(";") if pair.strip())


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize(
    ("target", "after"),
    [("site.test", MERGED), ("www.site.test", ["onlycookie=2", "shared=cookie"]), ("other.test", [])],
    ids=["same-origin", "same-site", "cross-site"],
)
async def test_header_cookie_and_cookies_merge_by_name(server, local_dns, backend_name, target, after):
    port, seen = server
    config = _cli_config(f"http://site.test:{port}/", "--http-backend", backend_name, *MIXED_COOKIES)
    if backend_name == "aiohttp":
        backend = AiohttpBackend(config)
    else:
        backend = CurlCffiBackend(config)
        resolve = [f"{host}:{port}:127.0.0.1" for host in HOSTS]
        backend._session = AsyncSession(curl_options={CurlOpt.RESOLVE: resolve})
    first: list[str] = []
    try:
        await backend.fetch(f"http://site.test:{port}/")
        first = _pairs(seen.raw["site.test"].get("Cookie"))
        await backend.fetch(f"http://site.test:{port}/?to={target}")
    finally:
        await backend.close()
    assert first == MERGED
    assert _pairs(seen.raw[target].get("Cookie")) == after


@pytest.mark.parametrize(
    ("hop", "expected"),
    [
        ("http://site.test/next", MERGED),
        ("http://www.site.test/", ["onlycookie=2", "shared=cookie"]),
        ("http://other.test/", []),
    ],
)
def test_guarded_path_merges_header_cookie_by_name(hop, expected):
    config = _cli_config("http://site.test/", *MIXED_COOKIES)
    chain = _RedirectChain("http://site.test/")
    chain.visit(hop)
    assert _pairs(_guarded_request_headers(config, hop, minimal=False, chain=chain).get("Cookie")) == expected


ROBOTS = "User-agent: MyBot\nDisallow: /private\nCrawl-delay: 7\n\nUser-agent: *\nDisallow: /star\n"


@pytest_asyncio.fixture
async def robots_site() -> AsyncIterator[tuple[str, dict[str, str]]]:
    agents: dict[str, str] = {}

    async def handler(request: web.Request) -> web.Response:
        agents[request.path] = request.headers.get("User-Agent", "")
        return web.Response(text=ROBOTS if request.path == "/robots.txt" else "ok")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", agents
    finally:
        await runner.cleanup()


def _ua_options(source: str, tmp_path) -> tuple[str, ...]:
    if source == "header":
        return ("--header", "User-Agent: MyBot/1")
    path = tmp_path / "headers.txt"
    path.write_text("user-agent: MyBot/1\n", encoding="utf-8")
    return ("--headers-file", str(path))


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["header", "headers-file"])
@pytest.mark.parametrize(
    "options",
    [(), ("--http-backend", "curl_cffi", "--impersonate", "chrome"), ("--custom-ua", "Other/1")],
    ids=["aiohttp", "impersonate", "over-custom-ua"],
)
async def test_robots_uses_the_header_user_agent_that_pages_send(robots_site, tmp_path, options, source):
    base, agents = robots_site
    engine = CrawlEngine(_cli_config(f"{base}/", *options, *_ua_options(source, tmp_path)))
    try:
        private = await engine._robots.check(f"{base}/private")
        star = await engine._robots.check(f"{base}/star")
        delay = await engine._robots.get_crawl_delay(f"{base}/")
        await engine._bounded_fetch_response(f"{base}/page")
    finally:
        await engine.close()

    assert (private.allowed, private.matched_user_agent) == (False, "MyBot")
    assert star.allowed
    assert delay == 7
    assert agents["/robots.txt"] == agents["/page"] == "MyBot/1"


@pytest.mark.parametrize("minimal", [True, False])
def test_guarded_requests_carry_the_header_user_agent_only_to_its_host(minimal):
    config = _cli_config(
        "http://site.test/", "--impersonate", "chrome", "--header", "user-agent: MyBot/1", "--header", "X-Key: k"
    )
    own = _guarded_request_headers(config, "http://site.test/robots.txt", minimal=minimal)
    other = _guarded_request_headers(config, "http://other.test/robots.txt", minimal=minimal)

    assert [value for name, value in own.items() if name.lower() == "user-agent"] == ["MyBot/1"]
    assert ("X-Key" in own) is not minimal
    assert not [name for name in other if name.lower() in {"user-agent", "x-key"}]
    # Without an explicit value an impersonated run keeps matching only "*".
    assert config.effective_user_agent("http://other.test/") == ""


def test_header_flag_replaces_the_file_value_in_any_case(tmp_path):
    options = _ua_options("headers-file", tmp_path)
    config = _cli_config("http://site.test/", *options, "--header", "User-Agent: Flag/1")

    assert config.auth is not None
    assert config.auth.custom_headers == {"User-Agent": "Flag/1"}


def test_headers_file_keeps_one_spelling_of_each_name(tmp_path):
    path = tmp_path / "headers.txt"
    path.write_text("User-Agent: First/1\nX-Key: a\nuser-agent: Last/1\nx-key: b\n", encoding="utf-8")
    config = _cli_config("http://site.test/", "--headers-file", str(path))

    assert config.auth is not None
    assert config.auth.custom_headers == {"user-agent": "Last/1", "x-key": "b"}
    assert config.effective_user_agent("http://site.test/") == "Last/1"


def test_api_headers_keep_one_spelling_of_each_name():
    headers = {"User-Agent": "First/1", "X-Key": "a", "user-agent": "Last/1", "x-key": "b"}
    auth = AuthConfig(custom_headers=dict(headers))
    config = CrawlConfig(request_headers=dict(headers), auth=auth)

    assert config.auth is not None
    assert config.request_headers == config.auth.custom_headers == {"user-agent": "Last/1", "x-key": "b"}
    assert auth.custom_headers == headers  # the caller's object is left alone
