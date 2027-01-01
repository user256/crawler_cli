"""QA findings on ticket 433: agent scope, dates, saved artifacts and curl_cffi header case."""

from __future__ import annotations

import contextlib
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from crawler_cli.__main__ import _load_saved_crawl
from crawler_cli.backends import AiohttpBackend, CurlCffiBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.detection.analytics import AnalyticsDetector
from crawler_cli.extract import extract_page_data
from crawler_cli.models import CrawlResult, FetchResponse
from crawler_cli.monitoring import extract_page
from crawler_cli.response_headers import ResponseHeaders
from crawler_cli.serialization import serialize_crawl_result
from crawler_cli.transport_security import transport_security_report

_URL = "https://example.com/"
_SCOPED = [("X-Robots-Tag", "bingbot: noindex"), ("X-Robots-Tag", "max-snippet:50")]


def _scopes(extracted) -> dict[str, list[str]]:
    return {item.user_agent: item.directives for item in extracted.robots_directive_evidence}


@pytest.mark.parametrize("agent", ["bingbot", "yandex", "googlebot-news"])
def test_another_bots_header_rules_do_not_decide_indexability(agent: str) -> None:
    extracted = extract_page_data("<html></html>", _URL, {"X-Robots-Tag": f"{agent}: noindex"})
    assert (extracted.x_robots_tag.noindex, extracted.x_robots_tag.raw) == (False, [])
    assert _scopes(extracted) == {agent: ["noindex"]}


def test_bingbot_meta_does_not_decide_indexability() -> None:
    extracted = extract_page_data('<meta name="bingbot" content="noindex">', _URL, {})
    assert extracted.meta_robots.noindex is False
    assert _scopes(extracted) == {"bingbot": ["noindex"]}


def test_most_restrictive_of_generic_and_googlebot_wins() -> None:
    html = '<meta name="robots" content="index"><meta name="googlebot" content="noindex">'
    extracted = extract_page_data(html, _URL, {"X-Robots-Tag": "index, googlebot: nofollow"})
    assert extracted.meta_robots.noindex is True
    assert extracted.x_robots_tag.nofollow is True


@pytest.mark.parametrize(
    "date",
    [
        "Friday, 25-Jun-10 15:00:00 PST",
        "Fri, 25 Jun 2010 15:00:00 PST",
        "25 Jun 2010 15:00:00 PST",
    ],
)
@pytest.mark.parametrize("agent", ["", "googlebot: "])
def test_unavailable_after_date_stays_whole(date: str, agent: str) -> None:
    value = f"{agent}unavailable_after: {date}, noindex"
    extracted = extract_page_data("<html></html>", _URL, {"X-Robots-Tag": value})
    expected = [f"unavailable_after: {date}".lower(), "noindex"]
    assert _scopes(extracted) == {agent.rstrip(": ") or "*": expected}
    assert extracted.x_robots_tag.raw == expected
    meta = extract_page_data(f'<meta name="robots" content="unavailable_after: {date}, noindex">', _URL, {})
    assert meta.meta_robots.raw == expected


class _Headers:
    """A multidict, as a library caller might pass."""

    def items(self) -> list[tuple[str, str]]:
        return [*_SCOPED, ("Link", '<https://example.com/a>; rel="canonical"'), ("Link", "<b>; rel=next")]


def test_monitoring_extraction_keeps_field_lines() -> None:
    extracted = extract_page("<html></html>", _Headers(), _URL)
    assert _scopes(extracted) == {"bingbot": ["noindex"], "*": ["max-snippet:50"]}
    assert extracted.canonical_evidence[0]["href"] == "https://example.com/a"


def test_reloaded_artifact_reextracts_with_the_saved_scopes(tmp_path) -> None:
    extracted = extract_page("<html></html>", _Headers(), _URL)
    result = CrawlResult(
        requested_url=_URL,
        final_url=_URL,
        status=200,
        headers={"X-Robots-Tag": "bingbot: noindex, max-snippet:50"},
        content_type="text/html",
        fetch_backend="aiohttp",
        extracted=extracted,
        raw_html="<html></html>",
    )
    path = tmp_path / "crawl.json"
    path.write_text(json.dumps({"results": [serialize_crawl_result(result)]}))
    (loaded,) = _load_saved_crawl(path).results

    assert loaded.headers == result.headers
    for again in (
        extract_page_data(loaded.raw_html, _URL, loaded.headers),
        extract_page(loaded.raw_html, loaded.headers, _URL),
    ):
        assert _scopes(again) == _scopes(extracted)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path == "/hop":
            self.send_response(301)
            self.send_header("location", "/page")
            self.end_headers()
            return
        binary = self.path != "/page"
        body = b"x" * 200_000 if binary else "<html><title>café</title></html>".encode("iso-8859-1")
        self.send_response(200)
        # Lowercase, as HTTP/2 origins send it.
        self.send_header("content-type", "application/gzip" if binary else "text/html; charset=ISO-8859-1")
        self.end_headers()
        if self.path == "/slow.bin":
            # A first chunk shorter than the sniff, with more to come.
            self.wfile.write(body[:100])
            self.wfile.flush()
            time.sleep(0.2)
            body = body[100:]
        with contextlib.suppress(ConnectionError):
            self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
async def test_content_type_is_found_whatever_its_case(site: str, backend_name: str) -> None:
    backend_type = CurlCffiBackend if backend_name == "curl_cffi" else AiohttpBackend
    backend = backend_type(CrawlConfig(destination_guard="off"))
    try:
        page = await backend.fetch(f"{site}/hop")
        binary = await backend.fetch(f"{site}/file.bin")
    finally:
        await backend.close()

    assert page.url == f"{site}/page"
    assert "café" in page.text
    assert page.headers.get("Content-Type") == "text/html; charset=ISO-8859-1"
    assert len(binary.body) == 256


@pytest.mark.asyncio
async def test_curl_cffi_reads_a_binary_typed_sitemap_whole(site: str) -> None:
    backend = CurlCffiBackend(CrawlConfig(backend="curl_cffi"))
    try:
        # No ".gz" in the path: the purpose, not the URL, says this is a sitemap.
        response = await backend.fetch_for_purpose(f"{site}/sitemap", "sitemap")
    finally:
        await backend.close()
    assert (len(response.body), response.body_truncated) == (200_000, False)


@pytest.mark.asyncio
async def test_curl_cffi_marks_a_binary_sniffed_over_several_chunks_as_truncated(site: str) -> None:
    backend = CurlCffiBackend(CrawlConfig(backend="curl_cffi"))
    try:
        response = await backend.fetch(f"{site}/slow.bin")
    finally:
        await backend.close()
    assert (len(response.body), response.body_truncated, response.body_sniffed) == (256, True, True)


class _Redirect:
    """A curl_cffi response; newer libcurl refuses two ``Location`` lines on the wire."""

    def __init__(self, status: int, headers: list[tuple[str, str]], url: str) -> None:
        self.status_code, self.url = status, url
        self.headers = dict(headers) if status == 200 else _Multi(headers)

    async def aiter_content(self):
        yield b""

    async def aclose(self) -> None:
        pass


class _Multi:
    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self.multi_items = lambda: pairs
        self.items = lambda: [("location", ", ".join(value for _, value in pairs))]


@pytest.mark.asyncio
async def test_curl_cffi_follows_the_first_of_repeated_locations() -> None:
    class _Session:
        async def get(self, url: str, **kwargs: object) -> _Redirect:
            if url.endswith("/hop"):
                return _Redirect(301, [("location", "/page"), ("location", "/elsewhere")], url)
            return _Redirect(200, [("content-type", "text/html")], url)

    backend = CurlCffiBackend(CrawlConfig(backend="curl_cffi"))
    backend._session = _Session()
    assert (await backend.fetch(f"{_URL}hop")).url == f"{_URL}page"


_STS = [
    "max-age=31536000; includeSubDomains; preload",
    "max-age=0",
]


class _RepeatHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        for value in [_STS[0]] if self.path == "/quoted" else _STS:
            suffix = '; ext="a, b"' if self.path == "/quoted" else ""
            self.send_header("Strict-Transport-Security", value + suffix)
        self.end_headers()
        self.wfile.write(b"<html></html>")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def repeat_site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RepeatHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _hsts_row(headers: dict[str, str]) -> dict[str, object]:
    """The transport-security host row for one stored response."""
    stored = {"final_url": _URL, "final_status_code": 200, "headers_json": json.dumps(headers)}
    return transport_security_report([stored])[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["aiohttp", "curl_cffi"])
@pytest.mark.parametrize("path", ["/repeated", "/quoted"])
async def test_every_hsts_instance_is_kept(repeat_site: str, backend_name: str, path: str) -> None:
    backend_type = CurlCffiBackend if backend_name == "curl_cffi" else AiohttpBackend
    backend = backend_type(CrawlConfig(destination_guard="off"))
    try:
        response = await backend.fetch(f"{repeat_site}{path}")
    finally:
        await backend.close()

    row = _hsts_row(response.headers)
    instances = 1 if path == "/quoted" else 2
    assert (row["hsts"]["header_instances"], row["hsts"]["max_age"]) == (instances, 31536000)
    assert ("multiple_sts_header_instances_first_used" in row["warnings"]) is (instances == 2)


@pytest.mark.parametrize("lines", [["/first", "/second"], ["/first", ""], ["", "/first"]])
def test_x_canonical_takes_the_first_non_empty_line(lines: list[str]) -> None:
    headers = ResponseHeaders(("x-canonical", line) for line in lines)
    extracted = extract_page_data("<html></html>", _URL, headers)
    assert headers["x-canonical"] == "/first"
    assert extracted.x_canonical == f"{_URL}first"
    assert [item["href"] for item in extracted.canonical_evidence] == [f"{_URL}first"]


@pytest.mark.parametrize("second", ['<{url}b>; rel="canonical"', "", "not a link; rel=canonical", "<{url}b"])
def test_every_link_canonical_survives_extraction_and_serialization(second: str) -> None:
    first = f'<{_URL}a>; rel="canonical"'
    second = second.format(url=_URL)
    headers = ResponseHeaders([("link", first), ("link", second)])
    extracted = extract_page_data("<html></html>", _URL, headers)
    expected = [f"{_URL}a", f"{_URL}b"] if second.endswith('rel="canonical"') else [f"{_URL}a"]
    assert [item["href"] for item in extracted.canonical_evidence] == expected
    result = CrawlResult(_URL, _URL, 200, headers, "text/html", "aiohttp", extracted, "<html></html>")
    assert serialize_crawl_result(result)["headers"]["link"] == f"{first}, {second}"


@pytest.mark.parametrize(
    ("cookie", "vendor"),
    [
        ("_ga=GA1.1.123", "universal-analytics"),
        ("_gid=GA1.1.456", "universal-analytics"),
        ("s_cc=true", "adobe-analytics"),
    ],
)
@pytest.mark.parametrize("cookie_first", [True, False])
def test_an_analytics_cookie_match_stays_on_its_own_line(cookie: str, vendor: str, cookie_first: bool) -> None:
    lines = [cookie, "session=secret; Secure"]
    headers = ResponseHeaders(("set-cookie", line) for line in (lines if cookie_first else lines[::-1]))
    response = FetchResponse(_URL, _URL, 200, headers, b"", "")

    (hit,) = AnalyticsDetector().detect(response).hits

    assert (hit.vendor, hit.identifier, hit.evidence_snippet) == (vendor, cookie, cookie)
