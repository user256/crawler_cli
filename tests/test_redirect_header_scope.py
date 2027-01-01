"""Which configured headers follow a redirect, per backend."""

from __future__ import annotations

from collections.abc import AsyncIterator
import socket

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.archive import discover_historical_urls
from crawler_cli.backends import (
    AiohttpBackend,
    CurlCffiBackend,
    _browser_redirect_headers,
    _guarded_request_headers,
    _within_redirect_scope,
)
from crawler_cli.config import CrawlConfig

HOSTS = ("site.test", "www.site.test", "other.test")
SENT = ("X-API-Key", "Authorization", "User-Agent")


@pytest_asyncio.fixture
async def server() -> AsyncIterator[tuple[int, dict[str, tuple[str | None, ...]]]]:
    seen: dict[str, tuple[str | None, ...]] = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        host = request.host.rsplit(":", 1)[0]
        seen[host] = tuple(request.headers.get(name) for name in SENT)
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
    ("first", "hop", "kept"),
    [
        ("https://example.co.uk/", "https://www.example.co.uk/", True),
        ("http://example.co.uk/", "https://www.example.co.uk/", True),
        ("https://example.co.uk/", "http://example.co.uk/", False),
        ("https://example.co.uk/", "https://other.co.uk/", False),
        ("https://a.github.io/", "https://b.github.io/", False),
        ("http://10.0.0.1/", "http://192.168.0.1/", False),
    ],
)
def test_redirect_scope(first, hop, kept):
    assert _within_redirect_scope(first, hop) is kept


@pytest.mark.parametrize(
    ("hop", "api_key", "authorization"),
    [
        ("https://site.test/next", "secret", "Bearer token"),
        ("https://www.site.test/", "secret", None),
        ("https://other.test/", None, None),
        ("http://site.test/", None, None),
    ],
)
def test_guarded_and_browser_paths_scope_each_hop(hop, api_key, authorization):
    first = "https://site.test/"
    config = _cli_config(first, *HEADERS)
    guarded = _guarded_request_headers(config, hop, minimal=False, first_url=first)
    browser = _browser_redirect_headers(config, _guarded_request_headers(config, first, minimal=False), first, hop)
    for headers in (guarded, browser):
        assert (headers.get("X-API-Key"), headers.get("Authorization")) == (api_key, authorization)
        assert headers["User-Agent"] == "agent/1"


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
