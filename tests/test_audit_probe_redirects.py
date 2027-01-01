"""Redirect hops of the live probes, against real backends and loopback servers (ticket 409).

The proof in each case is the target's own request log: a refused hop must
never reach it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from aiohttp import web

from crawler_cli.audit_probes import ExternalLinks, collect_external_link_rechecks
from crawler_cli.authorisation import compile_scope_predicate, parse_scope_manifest
from crawler_cli.config import CrawlConfig
from crawler_cli.engine import CrawlEngine


@asynccontextmanager
async def server(routes: dict[str, tuple[int, str, str]], host: str = "127.0.0.1") -> AsyncIterator[tuple[str, list]]:
    """``path -> (status, body, Location)``; yields the base URL and the ``(time, path)`` log."""
    log: list[tuple[float, str]] = []

    async def handle(request: web.Request) -> web.Response:
        log.append((request.loop.time(), request.path))
        status, body, location = routes.get(request.path, (404, "", ""))
        return web.Response(
            status=status, text=body, content_type="text/html", headers={"Location": location} if location else None
        )

    app = web.Application()
    app.router.add_get("/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, 0)
    await site.start()
    try:
        yield f"http://{host}:{runner.addresses[0][1]}", log
    finally:
        await runner.cleanup()


def paths(log: list) -> list[str]:
    return [path for _, path in log]


def scope(*origins: str):
    return compile_scope_predicate(
        parse_scope_manifest(
            {
                "schema_version": "crawler-cli/scope-manifest/1",
                "authorization_reference": "TEST-1",
                "operator": "tester",
                "valid_from": "2020-01-01T00:00:00Z",
                "valid_until": "2099-01-01T00:00:00Z",
                "allowed_origins": list(origins),
                "allowed_path_prefixes": ["/"],
                "allow_private_network": True,
            }
        )
    )


async def recheck(backend: str, url: str, predicate, *, rate: float = 0.0) -> dict:
    engine = CrawlEngine(
        CrawlConfig(
            backend=backend,  # type: ignore[arg-type]
            destination_guard="resolver" if backend == "curl_cffi" else "pinned",
            allow_private_network=True,
            # 127.0.0.2 stays a denied address.
            allow_network_cidrs=("127.0.0.1/32",),
            same_host_only=False,
            rate_limit_per_second=rate,
            challenge_escalate_to_browser=False,
            scope_predicate=predicate,
        )
    )
    links = ExternalLinks({})
    links.add_page("https://example.com/", f'<a href="{url}">x</a>')
    try:
        collected = await collect_external_link_rechecks(engine, links, predicate=predicate)
    finally:
        await engine.close()
    (record,) = collected["records"]
    assert collected["coverage_state"] == ("complete" if record["state"] == "answered" else "partial")
    return record


BACKENDS = ["aiohttp", "curl_cffi"]


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    if request.param == "curl_cffi":
        pytest.importorskip("curl_cffi")
    return request.param


@pytest.mark.asyncio
async def test_redirect_to_an_unauthorised_origin_is_never_requested(backend: str) -> None:
    async with server({"/secret": (200, "ok", "")}) as (target, target_log):
        async with server({"/go": (302, "", f"{target}/secret")}) as (source, _):
            record = await recheck(backend, f"{source}/go", scope(source))
    assert target_log == []
    assert (record["state"], record["status"]) == ("redirect_refused", None)


@pytest.mark.asyncio
async def test_redirect_to_a_denied_address_is_never_requested(backend: str) -> None:
    async with server({"/secret": (200, "ok", "")}, "127.0.0.2") as (target, target_log):
        async with server({"/go": (302, "", f"{target}/secret")}) as (source, _):
            record = await recheck(backend, f"{source}/go", scope(source, target))
    assert target_log == []
    assert (record["state"], record["status"]) == ("redirect_refused", None)


@pytest.mark.asyncio
async def test_redirect_hop_obeys_the_targets_robots_txt(backend: str) -> None:
    async with server({"/robots.txt": (200, "User-agent: *\nDisallow: /", ""), "/p": (404, "", "")}) as (
        target,
        target_log,
    ):
        async with server({"/go": (302, "", f"{target}/p")}) as (source, _):
            record = await recheck(backend, f"{source}/go", scope(source, target))
    assert paths(target_log) == ["/robots.txt"]
    assert (record["state"], record["status"]) == ("redirect_refused", None)


@pytest.mark.asyncio
async def test_redirected_robots_txt_is_followed_one_guarded_hop_at_a_time(backend: str) -> None:
    rules = {"/rules": (200, "User-agent: *\nDisallow: /", "")}
    async with server(rules) as (other, other_log):
        async with server({"/robots.txt": (301, "", f"{other}/rules"), "/p": (200, "ok", "")}) as (source, log):
            allowed = await recheck(backend, f"{source}/p", scope(source, other))
            assert (allowed["state"], allowed["status"]) == ("robots_disallowed", None)
            assert "/p" not in paths(log)
            other_log.clear()
            refused = await recheck(backend, f"{source}/p", scope(source))
    assert other_log == [] and "/p" not in paths(log)
    assert (refused["state"], refused["status"]) == ("robots_unavailable", None)


@pytest.mark.asyncio
async def test_each_redirect_hop_waits_for_the_request_delay(backend: str) -> None:
    routes = {"/a": (302, "", "/b"), "/b": (302, "", "/c"), "/c": (200, "ok", "")}
    async with server(routes) as (source, log):
        record = await recheck(backend, f"{source}/a", scope(source), rate=5.0)
    assert (record["state"], record["status"]) == ("answered", 200)
    times = [time for time, path in log if path != "/robots.txt"]
    assert len(times) == 3 and all(later - earlier >= 0.18 for earlier, later in zip(times, times[1:]))


@pytest.mark.asyncio
async def test_redirect_loop_is_capped(backend: str) -> None:
    async with server({"/a": (302, "", "/a")}) as (source, log):
        record = await recheck(backend, f"{source}/a", scope(source))
    assert (record["state"], record["status"]) == ("capped", None)
    assert paths(log).count("/a") <= 11
