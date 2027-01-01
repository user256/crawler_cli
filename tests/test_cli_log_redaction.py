"""The CLI keeps the run's own secrets out of stdout and stderr.

Each test runs the real CLI in a subprocess. The local site links to URLs that
contain the fake secret and drops the connection when they are fetched, so the
secret reaches the ordinary ``fetch_error`` warning.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import textwrap
import threading
import warnings
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import crawler_cli
from crawler_cli.__main__ import _build_parser
from crawler_cli.cli_secrets import register_run_secrets
from crawler_cli.redaction import (
    _KEY_VALUE_RE,
    _URL_USERINFO_RE,
    SECRETS,
    RedactionPolicy,
    install_cli_redaction,
    scrub_text,
)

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


# A test must never reach a PostgreSQL server on this machine: several set only a
# password, which makes the CLI connect to localhost:5432.
_GUARD = """
import sys

def _refuse(event, args):
    if event == "socket.connect":
        address = args[1]
        if (address[1] == 5432) if isinstance(address, tuple) else "5432" in str(address):
            raise ConnectionRefusedError("test guard: port 5432 is off limits")

sys.addaudithook(_refuse)
"""


def _environment(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    # Nothing from the developer's environment may point the run at a database or proxy.
    clean = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("CRAWLER_CLI", "POSTGRESQLCRAWLER", "PG")) and not key.upper().endswith("_PROXY")
    }
    guard = tmp_path / "guard"
    guard.mkdir(exist_ok=True)
    (guard / "sitecustomize.py").write_text(_GUARD, encoding="utf-8")
    clean["PYTHONPATH"] = os.pathsep.join([str(guard), str(Path(crawler_cli.__file__).parents[1])])
    clean.update(extra or {})
    return clean


def _run(tmp_path: Path, argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        timeout=240,
        cwd=tmp_path,
        env=_environment(tmp_path, env),
    )


def _cli(tmp_path: Path, *argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return _run(tmp_path, ["-m", "crawler_cli", "-v", *argv], env)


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
        "http://127.0.0.1:1/",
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
    assert "not recognised (not shown); did you mean --" in result.stderr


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
    site.planted = ("1", "en-GB,en-US")
    base = f"http://127.0.0.1:{site.server_port}"

    result = _crawl(
        tmp_path, f"{base}/", "--header", "X-Flag: 1", "--header", "Accept-Language: en-GB,en-US", "--cookie", "a=1"
    )

    assert result.returncode == 0, result.stderr
    assert "[REDACTED]" not in result.stdout + result.stderr
    assert "Crawl complete: 1 crawled" in result.stdout
    for value in site.planted:
        assert f"fetch_error for {base}/drop/{value}" in result.stderr


@pytest.mark.parametrize("value", ["accepted", "disabled", "correct+horse"])
def test_every_long_cookie_value_and_its_form_encoding_is_redacted(site: _Site, tmp_path: Path, value: str) -> None:
    site.planted = (value,)
    base = f"http://127.0.0.1:{site.server_port}"

    result = _crawl(tmp_path, f"{base}/", "--cookie", f"consent={value.replace('+', ' ')}")

    assert result.returncode == 0, result.stderr
    assert f"fetch_error for {base}/drop/[REDACTED]" in result.stderr
    assert value not in result.stderr


def test_report_output_is_not_altered_when_a_secret_matches_its_data(site: _Site, tmp_path: Path) -> None:
    base = f"http://127.0.0.1:{site.server_port}"
    for name in ("a", "b"):
        site.planted = (name * 9,)
        crawled = _crawl(tmp_path, f"{base}/", "--save-to", f"{name}.ndjson", env={"PGPASSWORD": "Basic guide"})
        assert crawled.returncode == 0, crawled.stderr
    # JSONL: a registered secret that equals a page title is still written.
    lines = (tmp_path / "a.ndjson").read_text(encoding="utf-8").splitlines()
    assert "Basic guide" in json.dumps([json.loads(line) for line in lines])

    (tmp_path / "pairs.csv").write_text(f"source_url,target_url\n{base}/,{base}/\n", encoding="utf-8")
    compare = ["compare", "a.ndjson", "b.ndjson"]
    urls = ["compare-urls", "--pairs", "pairs.csv", "--source-artifact", "a.ndjson", "--target-artifact", "b.ndjson"]
    for command, outputs in ((compare, ["rows.json"]), (urls, ["rows.json", "rows.csv"])):
        for output in outputs:
            plain = _cli(tmp_path, *command, "--output", output)
            assert plain.returncode == 0, plain.stderr
            written = (tmp_path / output).read_bytes()
            # Each of these is a field name in one of the outputs.
            for secret in ("missing_urls", "schema_version", "source_url"):
                again = _cli(tmp_path, *command, "--output", output, env={"PGPASSWORD": secret})
                assert again.stdout == plain.stdout, again.stderr
                assert (tmp_path / output).read_bytes() == written
            if command is compare:
                assert "missing_urls" in json.loads(plain.stdout[plain.stdout.index("{") :])


_DIAGNOSTICS = """
import asyncio, sys, threading, warnings
import crawler_cli.__main__ as cli

KEPT = []

async def dispatch(args):
    secret = "FAKEsecret7Qx9 password=FAKEunregistered1"

    def boom():
        raise RuntimeError(secret)

    thread = threading.Thread(target=boom, name="worker")
    thread.start()
    thread.join()
    warnings.warn(secret)

    async def fail():
        raise RuntimeError(secret)

    KEPT.append(asyncio.create_task(fail()))  # never retrieved, and still referenced at exit
    asyncio.create_task(fail())
    await asyncio.sleep(0.05)
    return 0

cli._dispatch = dispatch
cli.main()
"""


def test_threads_tasks_and_warnings_are_redacted(tmp_path: Path) -> None:
    result = _run(tmp_path, ["-c", textwrap.dedent(_DIAGNOSTICS), "crawl", "http://h/", "--cookie", f"s={SECRET}"])

    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stderr and "FAKEunregistered1" not in result.stderr
    assert "Exception in thread worker" in result.stderr
    assert "UserWarning" in result.stderr
    assert result.stderr.count("Task exception was never retrieved") == 2


def test_logs_from_later_handlers_are_covered_and_stdout_is_left_alone(capsys: pytest.CaptureFixture[str]) -> None:
    hooks = (logging.Logger.handle, sys.excepthook, threading.excepthook, sys.unraisablehook, warnings.showwarning)
    stdout, stderr = sys.stdout, sys.stderr
    SECRETS.register(SECRET, label="test")
    late = logging.getLogger("cli-redaction.late")
    late.propagate = False
    records: list[str] = []

    class Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    undo = install_cli_redaction()
    try:
        assert (sys.stdout, sys.stderr) == (stdout, stderr)
        late.addHandler(Sink())
        late.warning("value %s", SECRET, stack_info=True)
        print(SECRET)
    finally:
        undo()
        late.handlers.clear()
        SECRETS.clear()

    assert records and SECRET not in records[0] and "value [REDACTED]" in records[0]
    assert capsys.readouterr().out == f"{SECRET}\n"
    assert (
        logging.Logger.handle,
        sys.excepthook,
        threading.excepthook,
        sys.unraisablehook,
        warnings.showwarning,
    ) == hooks


def _parsers(parser: argparse.ArgumentParser) -> Iterator[argparse.ArgumentParser]:
    yield parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _parsers(child)


def test_no_parser_error_repeats_a_value(capsys: pytest.CaptureFixture[str]) -> None:
    parsers = list(_parsers(_build_parser()))
    assert len(parsers) > 15
    for parser in parsers:
        for message in (
            f"argument --x: invalid int value: '{SECRET}'",
            f"argument --x: invalid choice: '{SECRET}' (choose from 'a', 'b')",
            f"argument --x: ignored explicit argument '{SECRET}'",
            f"ambiguous option: --au={SECRET} could match --auth-type, --auth-token",
            f"unrecognized arguments: --headr X-Api-Key: {SECRET} -{SECRET} --k={SECRET}",
            f"something new: {SECRET}",
        ):
            with pytest.raises(SystemExit):
                parser.error(message)
            assert SECRET not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["crawl", "--max-pages", SECRET], "argument --max-pages: invalid value"),
        (["crawl", "--auth-type", SECRET], "argument --auth-type: invalid choice (choose from "),
        (["crawl", f"--js={SECRET}"], "argument --js: invalid value"),
        (["crawl", f"--auth={SECRET}"], "ambiguous option (not shown); could match --auth-"),
        (["report", "--format", SECRET], "argument --format: invalid choice (choose from "),
        (["crawl", "--cookie"], "argument --cookie: expected one argument"),
        (["crawl", "http://h/", "--headr", SECRET], "2 arguments not recognised (not shown); did you mean --header?"),
    ],
)
def test_argument_errors_name_the_option_only(tmp_path: Path, argv: list[str], expected: str) -> None:
    result = _cli(tmp_path, *argv)

    assert result.returncode == 2
    assert SECRET not in result.stdout + result.stderr
    assert expected in result.stderr


@pytest.mark.parametrize("value", [f"--{SECRET}", f"-{SECRET}", f"--k={SECRET}"])
def test_an_unknown_value_that_looks_like_an_option_is_not_echoed(tmp_path: Path, value: str) -> None:
    result = _cli(tmp_path, "crawl", "http://127.0.0.1:1/", "--headr", value)

    assert result.returncode == 2
    assert SECRET not in result.stderr and "--headr" not in result.stderr
    assert "2 arguments not recognised (not shown); did you mean --header?" in result.stderr


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password=ab", "password=[REDACTED]"),
        ("password='abc'", "password='[REDACTED]'"),
        ('token="a"', 'token="[REDACTED]"'),
        ("secret='two words' next", "secret='[REDACTED]' next"),
        ("pwd: x", "pwd: [REDACTED]"),
        ("?api_key=1&page=2", "?api_key=[REDACTED]&page=2"),
        ('password="unterminated', 'password="[REDACTED]'),
    ],
)
def test_a_short_or_quoted_credential_value_is_redacted(text: str, expected: str) -> None:
    assert scrub_text(text) == expected


@pytest.mark.parametrize(
    "text",
    ["password reset", "password=", "password=''", 'password=""', "password= \nok", "passwords: 3", "page=2&q=ab"],
)
def test_ordinary_text_keeps_its_words(text: str) -> None:
    assert scrub_text(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://FAKEtoken@host/", "https://[REDACTED]@host/"),
        ("git+https://FAKEtoken@host:8443/x", "git+https://[REDACTED]@host:8443/x"),
        ("https://u:p@ss@host/", "https://[REDACTED]@host/"),
        ("https://u:@host/", "https://[REDACTED]@host/"),
        ("https://u:pa?ss#@host/", "https://[REDACTED]@host/"),
        ("https://u:12,ab@host/", "https://[REDACTED]@host/"),
    ],
)
def test_any_userinfo_in_a_url_is_redacted(text: str, expected: str) -> None:
    assert scrub_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "https://host/@handle",
        "https://host?to=a@b.test",
        "https://host#a@b",
        "https://host:8080?to=a@b.test",
        "https://host, a@b.test",
        '{"url":"https://host","mail":"a@b.test"}',
        "mailto:a@b.test",
    ],
)
def test_an_at_sign_outside_the_authority_is_left_alone(text: str) -> None:
    assert scrub_text(text, policy=RedactionPolicy(redact_emails_in_text=False)) == text


TYPED = f"--auth-{SECRET}"


def _errors(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    with pytest.raises(SystemExit) as caught:
        _build_parser().parse_args(list(argv))
    assert caught.value.code == 2
    return capsys.readouterr().err


@pytest.mark.parametrize("typed", ["--auth", "--auth-pass", "--auth-pass=" + SECRET])
def test_an_ambiguous_option_is_not_echoed(capsys: pytest.CaptureFixture[str], typed: str) -> None:
    err = _errors(capsys, "crawl", "http://h/", "--headr", typed)

    assert "ambiguous option (not shown); could match --auth-" in err
    assert SECRET not in err and f"{typed.partition('=')[0]} " not in err


@pytest.mark.parametrize(
    ("argv", "shown"),
    [
        (["crawl", "--header"], "expected one argument"),
        (["crawl", "--header", TYPED], "expected one argument"),
        (["crawl", "--auth-type", SECRET], "invalid choice (choose from"),
        (["crawl", "--auth-type", f"{SECRET} (choose from {SECRET}"], "invalid choice (choose from"),
        (["crawl", "--max-pages", SECRET], "invalid value"),
        (["crawl", "--max-pages", f"expected {SECRET}"], "invalid value"),
        (["crawl", "--timeout", SECRET], "invalid value"),
        (["crawl", f"--offsite={SECRET}"], "invalid value"),
        (["crawl", f"--help={SECRET}"], "invalid value"),
        ([SECRET, "--x"], "invalid choice (choose from"),
        (["compare-urls", "--source-run", SECRET], ""),
        (["technical-audit-observations", "--out", SECRET], "required"),
    ],
)
def test_no_argparse_error_repeats_input(capsys: pytest.CaptureFixture[str], argv: list[str], shown: str) -> None:
    err = _errors(capsys, *argv)

    assert SECRET not in err
    assert shown in err


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"""password="ab\"long-suffix" next""", 'password="[REDACTED]" next'),
        (r"""secret='ab\'long-suffix' next""", "secret='[REDACTED]' next"),
        (r"""token="ends-in-slash\\" next""", 'token="[REDACTED]" next'),
        ('password="open, with spaces\nnext line', 'password="[REDACTED]\nnext line'),
        (r"""password="ab\"open tail""", 'password="[REDACTED]'),
        ('password="trailing\\', 'password="[REDACTED]'),
    ],
)
def test_an_escaped_or_unclosed_quoted_value_is_redacted_whole(text: str, expected: str) -> None:
    assert scrub_text(text) == expected


@pytest.mark.parametrize(
    "text",
    ["a." * 32000, "a-" * 32000, "x://a:" * 8000, 'password="' + "\\" * 64000],
    ids=["dots", "hyphens", "urls", "backslashes"],
)
def test_url_and_value_patterns_take_linear_time(text: str) -> None:
    started = time.perf_counter()
    _URL_USERINFO_RE.sub("", text)
    _KEY_VALUE_RE.sub("", text)

    assert time.perf_counter() - started < 0.5  # quadratic: over 2 seconds


def test_the_guard_stops_a_test_reaching_a_local_database(tmp_path: Path) -> None:
    result = _crawl(tmp_path, "http://127.0.0.1:1/", "--postgres-password", SECRET)

    assert result.returncode == 1
    assert "test guard: port 5432 is off limits" in result.stderr


def test_importing_the_library_leaves_logging_alone(tmp_path: Path) -> None:
    code = (
        "import logging, sys, threading, warnings\n"
        "before = (logging.Logger.handle, sys.excepthook, threading.excepthook, warnings.showwarning)\n"
        "import crawler_cli, crawler_cli.__main__\n"
        "assert (logging.Logger.handle, sys.excepthook, threading.excepthook, warnings.showwarning) == before\n"
        "assert not logging.getLogger().handlers and not logging.getLogger().filters\n"
    )
    result = _run(tmp_path, ["-c", code])
    assert result.returncode == 0, result.stderr


def test_a_bearer_token_made_of_letters_is_still_redacted() -> None:
    assert scrub_text("Bearer abcdefghijkl") == "Bearer [REDACTED]"
