"""Operator-supplied URLs with userinfo are refused; archive.org never sees userinfo."""

from __future__ import annotations

import argparse
import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from crawler_cli import archive
from crawler_cli.__main__ import _build_parser, _refuse_credential_urls
from crawler_cli.audit_probes import load_utility_policy
from crawler_cli.config import CrawlConfig
from crawler_cli.engine import CrawlEngine, CrawlRunSelectionError, _archive_seed_target
from crawler_cli.persistence import MemoryStore
from crawler_cli.url_arguments import CHECKED_FILES, EXPORTED_DATA, NOT_A_URL, SERVICES, SITE_ARGUMENTS
from crawler_cli.url_credentials import has_userinfo, host_and_port

from test_cli_log_redaction import _cli

USER = "FAKEuser8Zt"
PASSWORD = "FAKEsecret7Qx9"
ADVICE = "use --auth-type basic with --auth-username and --auth-password-env"


class _Server(ThreadingHTTPServer):
    paths: list[str]
    body = b"[]"


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self) -> None:
        self.server.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[_Server]:
    httpd = _Server(("127.0.0.1", 0), _Handler)
    httpd.paths = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize(
    "value",
    [
        "http://u@example.com/",
        "https://u:p@example.com:8443/a",
        "u:p@example.com/a",
        "//u:p@example.com",
        "http://u:pa#ss@example.com/",
        "http://u:pa/ss@example.com/",
        " HTTP://u:p@[::1]/ ",
    ],
)
def test_userinfo_is_detected(value: str) -> None:
    assert has_userinfo(value)


@pytest.mark.parametrize(
    "value",
    [
        "http://example.com/@handle",
        "http://example.com:8080/a?email=a@b.com",
        "example.com/@handle",
        "/@handle",
        "mailto:a@example.com",
        "example.com",
        "",
    ],
)
def test_an_at_sign_elsewhere_is_not_userinfo(value: str) -> None:
    assert not has_userinfo(value)


def _refused(tmp_path: Path, server: _Server, argv: list[str], named: str) -> str:
    result = _cli(tmp_path, *argv)

    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert USER not in output and PASSWORD not in output
    assert named in result.stderr and ADVICE in result.stderr
    # Nothing was logged first and nothing was requested.
    logged = [line for line in result.stderr.splitlines() if "DEBUG asyncio:" not in line]
    assert len(logged) == 1, result.stderr
    assert server.paths == []
    return result.stderr


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["crawl", "BAD"], "the URL argument number 1"),
        (["crawl", "OK", "--seed-url", "OK", "--seed-url", "BAD"], "--seed-url number 2"),
        (["crawl", "OK", "--allowed-hosts", f"cdn.test,{USER}:{PASSWORD}@cdn.test"], "--allowed-hosts number 2"),
        (["compare-renders", "BAD"], "the URL argument number 1"),
        (["compare-renders", "--seed-url", "BAD"], "--seed-url number 1"),
        (
            ["exposure-inventory", "--seed-url", "BAD", "--scope-manifest", "m.json", "-o", "o.json"],
            "--seed-url number 1",
        ),
        (["generate-sitemap", "--base-url", "BAD", "--out", "s.xml"], "--base-url number 1"),
        (["generate-embeddings", "--urls", "BAD"], "--urls number 1"),
        (["backfill-signatures", "--urls", "BAD"], "--urls number 1"),
    ],
)
def test_a_command_line_url_with_userinfo_is_refused(
    server: _Server, tmp_path: Path, argv: list[str], named: str
) -> None:
    base = f"127.0.0.1:{server.server_port}"
    urls = {"OK": f"http://{base}/", "BAD": f"http://{USER}:{PASSWORD}@{base}/"}

    _refused(tmp_path, server, [urls.get(item, item) for item in argv], named)


@pytest.mark.parametrize(
    ("command", "text", "row"),
    [
        (["crawl", "--csv-file", "in.csv"], "url\nOK\nBAD\n", 3),
        (["crawl", "--csv-file", "in.csv"], "# list\nOK\nBAD\n", 3),
        (["crawl", "OK", "--csv-file", "in.csv", "--csv-seed"], "url\nBAD\n", 2),
        (["compare-renders", "--csv-file", "in.csv"], "url,template\nOK,a\nBAD,b\n", 3),
        (["compare-urls", "--pairs", "in.csv", "--fetch-missing"], "source_url,target_url\nOK,OK\nBAD,OK\n", 3),
        (["compare-urls", "--pairs", "in.csv", "--fetch-missing"], "source_url,target_url\nOK,BAD\n", 2),
        # Blank lines count: the line is the one in the file.
        (["compare-urls", "--pairs", "in.csv"], "source_url,target_url\n\nOK,OK\n\nBAD,OK\n", 5),
        # A row that would be skipped, and its source quoted in the reason.
        (["compare-urls", "--pairs", "in.csv"], "source_url,target_url\nBAD,\n", 2),
    ],
)
def test_a_listed_url_with_userinfo_is_refused_with_its_line(
    server: _Server, tmp_path: Path, command: list[str], text: str, row: int
) -> None:
    base = f"127.0.0.1:{server.server_port}"
    urls = {"OK": f"http://{base}/", "BAD": f"http://{USER}:{PASSWORD}@{base}/"}
    for name, url in urls.items():
        text = text.replace(name, url)
    (tmp_path / "in.csv").write_text(text, encoding="utf-8")

    _refused(tmp_path, server, [urls.get(item, item) for item in command], f"in.csv line {row} ")


def test_a_site_profile_host_with_userinfo_is_refused(server: _Server, tmp_path: Path) -> None:
    profile = {"canonical_host": f"https://{USER}:{PASSWORD}@example.test"}
    (tmp_path / "p.json").write_text(json.dumps(profile), encoding="utf-8")
    argv = ["technical-audit-questions", "--audit", "a.json", "--out", "o.json", "--site-profile", "p.json"]

    _refused(tmp_path, server, argv, "--site-profile host number 1")


@pytest.mark.parametrize(
    ("option", "value", "named"),
    [
        ("--robots-txt", "BAD=robots.txt", "--robots-txt number 1"),
        ("--robots-txt", f"https://{USER}:pa=ss@example.test=robots.txt", "--robots-txt number 1"),
        ("--site-host", f"{USER}:{PASSWORD}@example.test", "--site-host number 1"),
    ],
)
def test_an_observation_host_with_userinfo_is_refused(
    server: _Server, tmp_path: Path, option: str, value: str, named: str
) -> None:
    (tmp_path / "robots.txt").write_text("User-agent: *\n", encoding="utf-8")
    value = value.replace("BAD", f"https://{USER}:{PASSWORD}@example.test")
    argv = ["technical-audit-observations", "--crawl-run-id", "r", "--out", "o.json", option, value]

    _refused(tmp_path, server, argv, named)
    assert not (tmp_path / "o.json").exists()


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["crawl", "OK", "--ua", "BAD=bot/1.0"], "--ua number 1"),
        (["compare", "a", "b", "--replace", "https://old.test=https://BAD"], "--replace number 1"),
        (["exposure-inventory", "--label", "BAD", "--scope-manifest", "m.json"], "--label number 1"),
    ],
)
def test_a_host_inside_another_argument_is_refused(
    server: _Server, tmp_path: Path, argv: list[str], named: str
) -> None:
    ok = f"http://127.0.0.1:{server.server_port}/"
    bad = f"{USER}:{PASSWORD}@example.test"

    _refused(tmp_path, server, [item.replace("OK", ok).replace("BAD", bad) for item in argv], named)


@pytest.mark.parametrize("entry", ["BAD", {"path": "BAD"}])
def test_a_utility_policy_url_with_userinfo_is_refused(tmp_path: Path, entry: object) -> None:
    url = f"https://{USER}:{PASSWORD}@example.test/admin"
    policy = json.dumps({"protected": [entry]}).replace("BAD", url)
    (tmp_path / "policy.json").write_text(policy, encoding="utf-8")

    with pytest.raises(ValueError, match="entry 1 contains a user name") as caught:
        load_utility_policy(tmp_path / "policy.json")

    assert USER not in str(caught.value) and PASSWORD not in str(caught.value)


def test_a_user_agent_with_an_e_mail_address_is_not_refused() -> None:
    args = argparse.Namespace(ua=["example.test=bot/1.0 (+ops@example.test)", "example.test=bot@example.test"])

    _refuse_credential_urls(args)


def _text_arguments(parser: argparse.ArgumentParser) -> Iterator[argparse.Action]:
    """Every argument of every subcommand that accepts free text."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _text_arguments(child)
        elif action.nargs != 0 and not action.choices and action.type in (None, str, Path):
            yield action


def test_every_argument_that_takes_text_is_classified() -> None:
    groups = [set(SITE_ARGUMENTS), CHECKED_FILES, EXPORTED_DATA, SERVICES, NOT_A_URL]
    defined = {action.dest for action in _text_arguments(_build_parser())}
    listed = [name for group in groups for name in group]

    assert sorted(defined - set(listed)) == [], "add new arguments to crawler_cli/url_arguments.py"
    assert sorted(set(listed) - defined) == [], "remove arguments the parser no longer has"
    assert len(listed) == len(set(listed)), "an argument is in two groups"


@pytest.mark.parametrize("dest", sorted(SITE_ARGUMENTS))
def test_every_site_argument_is_refused(dest: str) -> None:
    value = f"https://{USER}:{PASSWORD}@example.test"

    with pytest.raises(ValueError, match="contains a user name"):
        _refuse_credential_urls(argparse.Namespace(**{dest: [value]}))


@pytest.mark.parametrize(
    ("dest", "value"),
    [
        ("replace", "old-contact=ops@example.com"),
        ("replace", "mailto:a@old.test=mailto:a@new.test"),
        ("replace", "https://old.test/?email=a@b.test=https://new.test/"),
        ("replace", "@old=@new"),
        ("robots_txt", "example.com=robots@backup=2024.txt"),
        ("robots_txt", "example.com:8080=robots.txt"),
        ("ua", "example.test=bot=1 (+ops@example.test)"),
    ],
)
def test_an_at_sign_that_is_not_userinfo_is_accepted(dest: str, value: str) -> None:
    _refuse_credential_urls(argparse.Namespace(**{dest: [value]}))


@pytest.mark.parametrize(
    ("dest", "value"),
    [
        ("robots_txt", "https://USER:pa=ss@h.test=robots.txt"),
        ("robots_txt", "USER:pa=ss@h.test=robots.txt"),
        ("robots_txt", "//USER:pa=ss@h.test=robots.txt"),
        ("ua", "USER:pa=ss@h.test=bot/1.0"),
        ("replace", "https://USER:pa=ss@old.test=https://new.test"),
        ("replace", "//USER:pa=ss@old.test=//new.test"),
        ("replace", "https://old.test=//USER:pa=ss@new.test"),
    ],
)
def test_a_password_holding_an_equals_sign_is_refused(dest: str, value: str) -> None:
    with pytest.raises(ValueError, match="contains a user name") as caught:
        _refuse_credential_urls(argparse.Namespace(**{dest: [value.replace("USER", USER)]}))

    assert USER not in str(caught.value)


def test_a_resume_refusal_says_the_run_cannot_be_resumed(server: _Server, tmp_path: Path) -> None:
    seed = f"http://{USER}:{PASSWORD}@127.0.0.1:{server.server_port}/"

    error = _refused(tmp_path, server, ["crawl", seed, "--resume", "old-run"], "the URL argument")

    assert "cannot be resumed; start a new run" in error


def test_a_discovered_url_with_userinfo_is_still_crawled(server: _Server, tmp_path: Path) -> None:
    base = f"127.0.0.1:{server.server_port}"
    server.body = f'<html><body><a href="http://a:b@{base}/found">x</a></body></html>'.encode()

    result = _cli(tmp_path, "crawl", f"http://{base}/", "--destination-guard", "off", "--max-pages", "3", "--offsite")

    assert result.returncode == 0, result.stderr
    assert "/found" in server.paths


class _RunStore(MemoryStore):
    """A MemoryStore that also records crawl runs, as the PostgreSQL store does."""

    def __init__(self) -> None:
        super().__init__()
        self.crawl_runs: dict[str, dict[str, object]] = {}

    async def create_crawl_run(self, run_id: str, **fields: object) -> None:
        self.crawl_runs[run_id] = fields

    async def get_crawl_run(self, run_id: str) -> dict[str, object] | None:
        return self.crawl_runs.get(run_id)


def _config(**options: object) -> CrawlConfig:
    return CrawlConfig(destination_guard="off", **options)  # type: ignore[arg-type]


@pytest.mark.parametrize("method", ["crawl_open", "crawl_list", "crawl_many", "csv_urls"])
def test_the_engine_refuses_before_creating_a_run(server: _Server, method: str) -> None:
    base = f"127.0.0.1:{server.server_port}"
    bad = f"http://{USER}:{PASSWORD}@{base}/"
    store = _RunStore()
    engine = CrawlEngine(_config(csv_urls=[bad] if method == "csv_urls" else []), store=store)

    async def run() -> None:
        if method == "csv_urls":
            await engine.crawl_open([f"http://{base}/"])
        else:
            await getattr(engine, method)([f"http://{base}/", bad])

    with pytest.raises(ValueError) as caught:
        asyncio.run(run())

    assert USER not in str(caught.value) and PASSWORD not in str(caught.value)
    assert server.paths == []
    assert store.crawl_runs == {}


def test_a_run_started_with_userinfo_cannot_be_resumed(server: _Server) -> None:
    base = f"127.0.0.1:{server.server_port}"
    store = _RunStore()
    engine = CrawlEngine(_config(), store=store)

    async def run() -> None:
        await store.create_crawl_run(
            "old", seed_urls=[f"http://{USER}:{PASSWORD}@{base}/"], config_hash="h", config={}, status="interrupted"
        )
        before = repr(await store.get_crawl_run("old"))
        with pytest.raises(CrawlRunSelectionError, match="cannot be resumed") as caught:
            await engine.crawl_open([f"http://{base}/"], run_id="old", resume=True)
        assert USER not in str(caught.value) and PASSWORD not in str(caught.value)
        assert repr(await store.get_crawl_run("old")) == before

    asyncio.run(run())


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://u:p@Example.com:8080/a", "example.com:8080"),
        ("u:p@example.com", "example.com"),
        ("https://u@[::1]:81/", "[::1]:81"),
        ("example.com", "example.com"),
        ("http://u:pa#ss@example.com/", ""),
    ],
)
def test_host_and_port_never_returns_userinfo(value: str, expected: str) -> None:
    assert host_and_port(value) == expected


@pytest.mark.parametrize("shape", ["{}", "http://{}/path"])
def test_archive_org_receives_only_host_and_port(server: _Server, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    endpoint = archive._cdx_endpoint
    stub = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(
        archive, "_cdx_endpoint", lambda *a, **k: endpoint(*a, **k).replace("https://web.archive.org", stub)
    )

    asyncio.run(archive.discover_historical_urls(shape.format(f"{USER}:{PASSWORD}@example.test:8443"), _config()))

    assert server.paths
    assert all("url=example.test:8443/*" in path for path in server.paths)
    assert not any(USER in path or PASSWORD in path for path in server.paths)


def test_the_archive_seed_target_has_no_userinfo() -> None:
    assert _archive_seed_target(f"https://{USER}:{PASSWORD}@example.test/") == "example.test"


@pytest.mark.parametrize("name", ["robots_txt", "ua"])
def test_host_with_port_is_not_read_as_credentials(name: str) -> None:
    from crawler_cli.url_arguments import SITE_ARGUMENTS

    refused = SITE_ARGUMENTS[name][1]
    for host in ("example.test:8080", "localhost:8080", "127.0.0.1:80", "[::1]:8080", "::1"):
        assert not refused(f"{host}=robots@backup.txt"), host
    for value in (
        f"{USER}:pa=ss@example.test=robots.txt",
        f"{USER}:1234=5@example.test=robots.txt",
        "https://first.last:1234=5@example.test=robots.txt",
        f"{USER}:{USER}@example.test:8080=robots.txt",
        "abc:def:123=secret@example.test",
        "[abc:def]:123=secret@example.test",
    ):
        assert refused(value), value
