"""Every live flag of ``technical-audit-observations`` honours the crawl's authorisation (ticket 409).

Offline: fake store and reports, and loopback servers where a request matters.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from crawler_cli import __main__ as cli
from crawler_cli.engine import CrawlEngine
from test_audit_probe_redirects import server


def _manifest(tmp_path: Path, *origins: str) -> str:
    target = tmp_path / "manifest.json"
    target.write_text(
        json.dumps(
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
    return str(target)


async def _observe(tmp_path: Path, origin: str, *flags: str, scoped_run: bool = False):
    """Run the command for a run seeded at *origin*; return ``(code, stderr)``."""

    async def iter_run_html(*, run_id=None):
        yield f"{origin}/", '<a href="https://other.test/">x</a>'

    context = {"seed_hosts": ["127.0.0.1"], "seed_origins": [origin], "authorization_scope_active": scoped_run}
    store = SimpleNamespace(close=AsyncMock(), iter_run_html=iter_run_html, persist_language_probe_evidence=AsyncMock())
    reports = SimpleNamespace(
        _run_id=AsyncMock(return_value="qa"),
        technical_audit_context=AsyncMock(return_value=context),
        current_site_join_inventory=AsyncMock(return_value=[{"url": f"{origin}/", "status": 200}]),
    )
    args = cli._build_parser().parse_args(
        ["technical-audit-observations", "--crawl-run-id", "qa", "--out", str(tmp_path / "o.json")]
        + ["--probe-delay", "0", *flags]
    )
    configure = cli._probe_engine_config

    def loopback(*arguments):
        return dataclasses.replace(
            configure(*arguments), allow_private_network=True, allow_network_cidrs=("127.0.0.1/32",)
        )

    stderr = io.StringIO()
    with (
        patch.object(cli, "_store_from_args", return_value=store),
        patch.object(cli, "CrawlReports", return_value=reports),
        patch.object(cli, "_probe_engine_config", loopback),
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(stderr),
    ):
        code = await cli._run_technical_audit_observations(args)
    return code, stderr.getvalue()


def _live_flags(tmp_path: Path) -> dict[str, list[str]]:
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"nonproduction_hosts": ["staging.example.com"]}))
    utility = tmp_path / "paths.json"
    utility.write_text(json.dumps({"protected": ["/admin/"]}))
    return {
        "ai_governance": ["--ai-governance"],
        "probe_accept_language": ["--probe-accept-language"],
        "probe_hosts": ["--probe-hosts", "--site-profile", str(profile)],
        "probe_utility_paths": ["--probe-utility-paths", str(utility)],
        "recheck_external_links": ["--recheck-external-links"],
        "render_trace": ["--render-trace"],
        "mobile_render": ["--mobile-render"],
    }


def test_the_live_flag_list_is_complete(tmp_path: Path) -> None:
    assert set(cli._LIVE_PROBE_FLAGS) == set(_live_flags(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag",
    [
        "ai_governance",
        "probe_accept_language",
        "probe_hosts",
        "probe_utility_paths",
        "recheck_external_links",
        "render_trace",
        "mobile_render",
    ],
)
async def test_a_scoped_run_is_not_probed_without_its_manifest(tmp_path: Path, flag: str) -> None:
    async with server({}) as (origin, log):
        with patch.object(CrawlEngine, "crawl") as crawl, patch.object(CrawlEngine, "__init__") as engine:
            code, stderr = await _observe(tmp_path, origin, *_live_flags(tmp_path)[flag], scoped_run=True)
    assert code == cli.EXIT_VALIDATION and "--scope-manifest" in stderr, stderr
    assert log == [] and not engine.called and not crawl.called
    assert not (tmp_path / "o.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize("flag", ["--ai-governance", "--probe-accept-language"])
@pytest.mark.parametrize("redirected", ["/robots.txt", "/llms.txt", "/"])
async def test_the_manifest_governs_urls_and_redirects(
    tmp_path: Path, backend: str, flag: str, redirected: str
) -> None:
    async with server({}) as (outside, outside_log):
        routes = {redirected: (302, "", f"{outside}/moved")}
        async with server(routes) as (origin, log):
            manifest = _manifest(tmp_path, origin)
            await _observe(
                tmp_path, origin, flag, "--http-backend", backend, "--scope-manifest", manifest, scoped_run=True
            )
    assert log, "the authorised origin was probed"
    assert outside_log == []


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["--ai-governance", "--probe-accept-language"])
async def test_a_seed_origin_the_manifest_omits_is_not_requested(tmp_path: Path, flag: str) -> None:
    async with server({}) as (origin, log):
        await _observe(tmp_path, origin, flag, "--scope-manifest", _manifest(tmp_path, "https://example.com"))
    assert log == []
