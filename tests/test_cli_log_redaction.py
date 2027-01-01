"""The CLI keeps the run's own secrets out of stdout and stderr.

Each test runs the real CLI in a subprocess. The local site links to URLs that
contain the fake secret and drops the connection when they are fetched, so the
secret reaches the ordinary ``fetch_error`` warning.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import crawler_cli
from crawler_cli.cli_secrets import register_run_secrets
from crawler_cli.redaction import SECRETS, redacted_process_output, scrub_text

SECRET = "FAKEsecret7Qx9"


class _Site(ThreadingHTTPServer):
    planted: tuple[str, ...] = ()


class _Handler(BaseHTTPRequestHandler):
    server: _Site

    def do_GET(self) -> None:
        if "/drop/" in self.path:
            self.close_connection = True  # no response at all
            return
        links = "".join(f'<a href="/drop/{value}">x</a>' for value in self.server.planted)
        body = f"<html><head><title>Basic guide</title></head><body>{links}</body></html>".encode()
        self.send_response(404 if self.path.endswith(("robots.txt", ".xml")) else 200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def site() -> Iterator[_Site]:
    server = _Site(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _cli(tmp_path: Path, *argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    # Nothing from the developer's environment may point the run at a database or proxy.
    clean = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("CRAWLER_CLI", "POSTGRESQLCRAWLER", "PG")) and not key.upper().endswith("_PROXY")
    }
    clean["PYTHONPATH"] = str(Path(crawler_cli.__file__).parents[1])
    clean.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "crawler_cli", "-v", *argv],
        capture_output=True,
        text=True,
        timeout=240,
        cwd=tmp_path,
        env=clean,
    )


def _crawl(
    tmp_path: Path, seed: str, *options: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return _cli(tmp_path, "crawl", seed, "--destination-guard", "off", "--max-pages", "5", *options, env=env)


# name -> (options, environment, files)
_SOURCES: dict[str, tuple[list[str], dict[str, str], dict[str, str]]] = {
    "header": (["--header", f"X-Api-Key: {SECRET}"], {}, {}),
    "header-authorization": (["--header", f"Authorization: Bearer {SECRET}"], {}, {}),
    "header-cookie": (["--header", f"Cookie: sid={SECRET}"], {}, {}),
    "headers-file": (["--headers-file", "h.txt"], {}, {"h.txt": f"X-Api-Key: {SECRET}\n"}),
    "headers-file-json": (["--headers-file", "h.json"], {}, {"h.json": json.dumps({"X-Api-Key": SECRET})}),
    "cookie": (["--cookie", f"sid={SECRET}"], {}, {}),
    "cookie-unscoped": (["--cookie", f"sid={SECRET}", "--no-cookie-scoping"], {}, {}),
    "cookies-file": (["--cookies-file", "c.json"], {}, {"c.json": json.dumps([{"name": "sid", "value": SECRET}])}),
    "auth-token": (["--auth-token", SECRET], {}, {}),
    "auth-token-env": (["--auth-token-env", "FAKE_TOKEN"], {"FAKE_TOKEN": SECRET}, {}),
    "auth-token-file": (["--auth-token-file", "t"], {}, {"t": f"{SECRET}\n"}),
    "auth-password": (["--auth-username", "u", "--auth-password", SECRET], {}, {}),
    "auth-password-env": (["--auth-username", "u", "--auth-password-env", "FAKE_PW"], {"FAKE_PW": SECRET}, {}),
    "auth-password-file": (["--auth-username", "u", "--auth-password-file", "p"], {}, {"p": f"{SECRET}\n"}),
    "env-postgres-dsn": ([], {"CRAWLER_CLI_BASELINE_POSTGRES_DSN": f"postgresql://u:{SECRET}@127.0.0.1:1/d"}, {}),
    "env-pgpassword": ([], {"PGPASSWORD": SECRET}, {}),
}


@pytest.mark.parametrize("source", _SOURCES)
def test_a_successful_crawl_does_not_log_the_secret(site: _Site, tmp_path: Path, source: str) -> None:
    options, env, files = _SOURCES[source]
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    site.planted = (SECRET,)
    base = f"http://127.0.0.1:{site.server_port}"

    result = _crawl(tmp_path, f"{base}/", *options, env=env)

    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert "Crawl complete:" in result.stdout
    assert f"fetch_error for {base}/drop/[REDACTED]" in result.stderr


@pytest.mark.parametrize("source", ["proxy", "proxy-auth", "proxy-file", "env-http-proxy"])
def test_proxy_credentials_are_not_logged(site: _Site, tmp_path: Path, source: str) -> None:
    address = f"127.0.0.1:{site.server_port}"
    (tmp_path / "proxies").write_text(f"http://u:{SECRET}@{address}\n", encoding="utf-8")
    options = {
        "proxy": ["--proxy", f"http://u:{SECRET}@{address}"],
        "proxy-auth": ["--proxy", f"http://{address}", "--proxy-auth", f"u:{SECRET}"],
        "proxy-file": ["--proxy-file", "proxies"],
        "env-http-proxy": [],
    }[source]
    env = {"HTTPS_PROXY": f"http://u:{SECRET}@{address}"} if source == "env-http-proxy" else {}
    site.planted = (SECRET,)

    result = _crawl(tmp_path, f"http://{address}/", *options, env=env)

    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert "/drop/[REDACTED]" in result.stderr


def test_a_failed_crawl_does_not_log_the_secrets(tmp_path: Path) -> None:
    result = _crawl(
        tmp_path,
        f"http://u:{SECRET}@127.0.0.1:1/",
        "--cookie",
        f"sid={SECRET}",
        "--proxy",
        f"http://u:{SECRET}@127.0.0.1:1",
    )

    assert SECRET not in result.stdout + result.stderr
    assert "Crawl complete:" in result.stdout
    assert "127.0.0.1:1" in result.stderr


@pytest.mark.parametrize(
    ("options", "env"),
    [
        (["--postgres-dsn", f"postgresql://u:{SECRET}@127.0.0.1:1/d"], {}),
        ([], {"CRAWLER_CLI_POSTGRES_DSN": f"postgresql://u:{SECRET}@127.0.0.1:1/d"}),
        (["--postgres-host", "127.0.0.1", "--postgres-port", "1", "--postgres-password", SECRET], {}),
        (["--postgres-host", "127.0.0.1", "--postgres-port", "1"], {"CRAWLER_CLI_POSTGRES_PASSWORD": SECRET}),
    ],
    ids=["dsn", "env-dsn", "password", "env-password"],
)
def test_a_refused_database_connection_is_reported_without_the_password(
    tmp_path: Path, options: list[str], env: dict[str, str]
) -> None:
    result = _crawl(tmp_path, "http://127.0.0.1:1/", *options, env=env)

    assert result.returncode == 1
    assert SECRET not in result.stdout + result.stderr
    assert "Traceback (most recent call last)" in result.stderr
    assert "Error" in result.stderr.strip().splitlines()[-1]


@pytest.mark.parametrize(
    "proxy",
    [f"u:{SECRET}@127.0.0.1:1", f"http://u:{SECRET}@127.0.0.1:zz", f"http://u:{SECRET}/x@127.0.0.1:1"],
    ids=["no-scheme", "bad-port", "unencoded"],
)
def test_a_malformed_proxy_is_not_quoted_back(tmp_path: Path, proxy: str) -> None:
    result = _crawl(tmp_path, "http://127.0.0.1:1/", "--proxy", proxy)

    assert SECRET not in result.stdout + result.stderr
    assert "InvalidURL" in result.stderr


@pytest.mark.parametrize("argv", [[f"--postgres-pasword={SECRET}"], ["--headr", f"X-Api-Key: {SECRET}"]])
def test_a_mistyped_flag_does_not_echo_its_value(tmp_path: Path, argv: list[str]) -> None:
    result = _crawl(tmp_path, "http://127.0.0.1:1/", *argv)

    assert result.returncode == 2
    assert SECRET not in result.stdout + result.stderr
    assert f"unrecognized arguments: {argv[0].split('=')[0]}" in result.stderr


def test_part_of_an_unencoded_database_password_is_not_quoted_back(tmp_path: Path) -> None:
    # The "/" ends the host part, so the first piece is read as the port.
    dsn = f"postgresql://u:{SECRET}/tail@127.0.0.1:1/d"

    result = _crawl(tmp_path, "http://127.0.0.1:1/", "--postgres-dsn", dsn)

    assert result.returncode != 0
    assert SECRET not in result.stdout + result.stderr
    assert "Error: invalid literal for int()" in result.stderr


@pytest.mark.parametrize(
    "name",
    ["CRAWLER_CLI_POSTGRES_PASSWORD", "PostgreSQLCrawler_POSTGRES_PASSWORD", "PGPASSWORD", "OPENAI_API_KEY"],
)
def test_passwords_from_the_environment_are_registered(name: str) -> None:
    try:
        register_run_secrets(argparse.Namespace(), {name: SECRET})
        assert SECRETS.scrub(SECRET) == "[REDACTED]"
    finally:
        SECRETS.clear()


@pytest.mark.parametrize(
    ("options", "files"),
    [
        (["--header", f"Authorization {SECRET}"], {}),
        (["--header", f"Bad Name: {SECRET}"], {}),
        (["--headers-file", "h.txt"], {"h.txt": f"X-Api-Key {SECRET}\n"}),
    ],
    ids=["no-colon", "bad-name", "headers-file"],
)
def test_a_rejected_header_is_not_quoted_back(tmp_path: Path, options: list[str], files: dict[str, str]) -> None:
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    result = _crawl(tmp_path, "http://127.0.0.1:1/", *options)

    assert result.returncode != 0
    assert SECRET not in result.stdout + result.stderr
    assert "header" in result.stderr


def test_short_and_ordinary_values_leave_the_output_readable(site: _Site, tmp_path: Path) -> None:
    site.planted = ("1", "en-GB,en", "accepted")
    base = f"http://127.0.0.1:{site.server_port}"

    result = _crawl(
        tmp_path,
        f"{base}/",
        "--header",
        "X-Flag: 1",
        "--header",
        "Accept-Language: en-GB,en",
        "--cookie",
        "consent=accepted",
    )

    assert result.returncode == 0, result.stderr
    assert "[REDACTED]" not in result.stdout + result.stderr
    assert "Crawl complete: 1 crawled" in result.stdout
    for value in site.planted:
        assert f"fetch_error for {base}/drop/{value}" in result.stderr


def test_handlers_and_loggers_added_later_are_covered_and_then_restored(capsys: pytest.CaptureFixture[str]) -> None:
    original, stdout, stderr = logging.Logger.handle, sys.stdout, sys.stderr
    SECRETS.register(SECRET, label="test")
    late = logging.getLogger("cli-redaction.late")
    late.propagate = False
    sink = io.StringIO()
    try:
        with redacted_process_output():
            late.addHandler(logging.StreamHandler(sink))
            late.warning("value %s", SECRET, stack_info=True)
            print(f"printed {SECRET} https://u:pw@host/")
            print("warned postgresql://u:pw@host/d", file=sys.stderr)
    finally:
        late.handlers.clear()
        SECRETS.clear()

    captured = capsys.readouterr()
    assert SECRET not in sink.getvalue() + captured.out
    assert "value [REDACTED]" in sink.getvalue()
    # stdout carries report data, so only known secrets are removed from it.
    assert captured.out == "printed [REDACTED] https://u:pw@host/\n"
    assert captured.err == "warned postgresql://[REDACTED]@host/d\n"
    assert (logging.Logger.handle, sys.stdout, sys.stderr) == (original, stdout, stderr)


def test_importing_the_library_leaves_logging_alone(tmp_path: Path) -> None:
    code = (
        "import logging, sys\n"
        "handle = logging.Logger.handle\n"
        "import crawler_cli, crawler_cli.__main__\n"
        "assert logging.Logger.handle is handle and sys.stdout is sys.__stdout__\n"
        "assert not logging.getLogger().handlers and not logging.getLogger().filters\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(crawler_cli.__file__).parents[1])}
    subprocess.run([sys.executable, "-c", code], check=True, cwd=tmp_path, env=env, timeout=120)


@pytest.mark.parametrize("text", ["Basic authentication is required", "the token refresh failed"])
def test_prose_after_an_auth_scheme_word_is_kept(text: str) -> None:
    assert scrub_text(text) == text
