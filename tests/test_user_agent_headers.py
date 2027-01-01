"""The User-Agent a server actually receives, per backend and identity option."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aiohttp import web

from crawler_cli.__main__ import _build_config, _build_parser
from crawler_cli.backends import AiohttpBackend, CurlCffiBackend, ObscuraFetchBackend, PlaywrightBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.robots import RobotsPolicyCache


@pytest_asyncio.fixture
async def server() -> AsyncIterator[tuple[str, list[tuple[str, str | None]]]]:
    seen: list[tuple[str, str | None]] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        seen.append((request.path, request.headers.get("User-Agent")))
        if request.path == "/redirect":
            raise web.HTTPFound("/landed")
        return web.Response(text="User-agent: *\nDisallow: /private\n")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}", seen
    finally:
        await runner.cleanup()


def _cli_config(url: str, *options: str) -> CrawlConfig:
    return _build_config(_build_parser().parse_args(["crawl", url, *options]))


IMPERSONATE = ("--http-backend", "curl_cffi", "--impersonate", "chrome")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (("--custom-ua", "custom-agent/1"), "custom-agent/1"),
        (("--ua", "127.0.0.1=domain-agent/1"), "domain-agent/1"),
        (("--header", "User-Agent: header-agent/1"), "header-agent/1"),
        (("--header", "user-agent: header-agent/2"), "header-agent/2"),
    ],
)
async def test_explicit_user_agent_wins_over_impersonation(server, options, expected):
    base, seen = server
    backend = CurlCffiBackend(_cli_config(base, *IMPERSONATE, *options))
    try:
        await backend.fetch(f"{base}/page")
    finally:
        await backend.close()
    assert seen == [("/page", expected)]


@pytest.mark.asyncio
async def test_impersonation_keeps_profile_user_agent_on_every_hop(server):
    base, seen = server
    backend = CurlCffiBackend(_cli_config(base, *IMPERSONATE))
    try:
        await backend.fetch(f"{base}/redirect")
    finally:
        await backend.close()
    assert [path for path, _ in seen] == ["/redirect", "/landed"]
    assert all(agent and "Chrome/" in agent for _, agent in seen), seen


@pytest.mark.asyncio
async def test_headers_file_user_agent_wins_over_default(server, tmp_path):
    base, seen = server
    headers_file = tmp_path / "headers.txt"
    headers_file.write_text("user-agent: file-agent/1\n", encoding="utf-8")
    backend = CurlCffiBackend(_cli_config(base, "--http-backend", "curl_cffi", "--headers-file", str(headers_file)))
    try:
        await backend.fetch(f"{base}/page")
    finally:
        await backend.close()
    assert seen == [("/page", "file-agent/1")]


@pytest.mark.asyncio
async def test_empty_user_agent_is_omitted_by_aiohttp_paths(server):
    base, seen = server
    config = _cli_config(base, "--impersonate", "chrome", "--destination-guard", "off")
    backend = AiohttpBackend(config)
    try:
        await backend.fetch(f"{base}/page")
    finally:
        await backend.close()
    robots = RobotsPolicyCache(config)
    decision = await robots.check(f"{base}/private")
    assert seen == [("/page", None), ("/robots.txt", None)]
    # Matching is unchanged: with no configured token the "*" group applies.
    assert (decision.allowed, decision.matched_user_agent) == (False, "*")


def test_browser_context_keeps_its_own_user_agent_when_none_is_configured():
    assert "user_agent" not in PlaywrightBackend(CrawlConfig(user_agent=""))._context_kwargs()
    assert PlaywrightBackend(CrawlConfig(user_agent="x/1"))._context_kwargs()["user_agent"] == "x/1"


def test_explicit_header_wins_over_per_domain_user_agent_in_subprocess_fetch():
    config = _cli_config(
        "https://site.test/", "--ua", "site.test=domain-agent/1", "--header", "user-agent: header-agent/1"
    )
    argv = ObscuraFetchBackend(config)._build_argv("https://site.test/", raw=False)
    assert argv[argv.index("--user-agent") + 1] == "header-agent/1"
