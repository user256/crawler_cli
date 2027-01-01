"""A repeated response header keeps every value on the real HTTP backends (ticket 433)."""

from __future__ import annotations

from ipaddress import ip_network
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from crawler_cli.backends import AiohttpBackend, CurlCffiBackend
from crawler_cli.challenge import detect_challenge
from crawler_cli.config import CrawlConfig
from crawler_cli.destination_policy import DefaultDestinationPolicy, DestinationPolicy
from crawler_cli.extract import extract_page_data

_LINKS = [
    ("Link", '<https://example.com/c>; rel="canonical"'),
    ("Link", '<https://example.com/fr>; rel="alternate"; hreflang="fr"'),
    ("Link", '<https://example.com/de>; rel="alternate"; hreflang="de"'),
]

_CASES = {
    "plain-first": ["max-snippet:50", "noindex"],
    "plain-last": ["noindex", "max-snippet:50"],
    "agent-first": ["googlebot: noindex", "max-snippet:50"],
    "agent-last": ["max-snippet:50", "googlebot: noindex"],
    "unlisted-first": ["foobot: index, noindex", "nofollow"],
    "unlisted-last": ["nofollow", "foobot: index, noindex"],
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        name = self.path.strip("/")
        if name.startswith("hop-"):
            self.send_response(301)
            self.send_header("Location", f"/{name.removeprefix('hop-')}")
            self.send_header("X-Robots-Tag", "none")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        for value in _CASES[name]:
            self.send_header("X-Robots-Tag", value)
        for header, value in [*_LINKS, ("Set-Cookie", "a=1; Path=/"), ("Set-Cookie", "_abck=2; Path=/")]:
            self.send_header(header, value)
        self.end_headers()
        self.wfile.write(b"<html><body>x</body></html>")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _scopes(extracted) -> dict[str, list[str]]:
    return {item.user_agent: item.directives for item in extracted.robots_directive_evidence}


def _assert_page(response, case: str) -> None:
    assert response.headers_lower["x-robots-tag"] == ", ".join(_CASES[case])
    extracted = extract_page_data(response.text, response.url, response.headers)
    expected = {
        "plain-first": ({"*": ["max-snippet:50", "noindex"]}, True),
        "plain-last": ({"*": ["noindex", "max-snippet:50"]}, True),
        "agent-first": ({"googlebot": ["noindex"], "*": ["max-snippet:50"]}, True),
        "agent-last": ({"*": ["max-snippet:50"], "googlebot": ["noindex"]}, True),
        "unlisted-first": ({"foobot": ["index", "noindex"], "*": ["nofollow"]}, False),
        "unlisted-last": ({"*": ["nofollow"], "foobot": ["index", "noindex"]}, False),
    }[case]
    assert (_scopes(extracted), extracted.x_robots_tag.noindex) == expected
    assert extracted.canonical_evidence[0]["href"] == "https://example.com/c"
    assert [link.hreflang for link in extracted.hreflang_links] == ["fr", "de"]


class _Response:
    def __init__(self, response) -> None:
        self.url, self.text, self.headers = response.url, response.text, response.headers
        self.headers_lower = {name.lower(): value for name, value in response.headers.items()}


def _guarded_config() -> CrawlConfig:
    # Loopback is denied by default; permit it to reach the pinned fetch path.
    policy = DefaultDestinationPolicy(DestinationPolicy(allow_networks=(ip_network("127.0.0.0/8"),)))
    return CrawlConfig(portal_connection_policy=policy, challenge_escalate_to_browser=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_CASES))
@pytest.mark.parametrize("kind", ["aiohttp", "guarded", "curl_cffi"])
async def test_repeated_headers_survive_fetch(site: str, kind: str, case: str) -> None:
    config = _guarded_config() if kind == "guarded" else CrawlConfig(destination_guard="off")
    backend = (CurlCffiBackend if kind == "curl_cffi" else AiohttpBackend)(config)
    try:
        # Through a redirect, so the final hop's headers are the ones kept.
        url = f"{site}/hop-{case}"
        if kind == "guarded":
            response = await backend.fetch_for_purpose(url, "page")
        else:
            response = await backend.fetch(url)
    finally:
        await backend.close()

    assert response.status == 200
    _assert_page(_Response(response), case)
    from crawler_cli.response_headers import header_lines

    cookie = next(value for name, value in response.headers.items() if name.lower() == "set-cookie")
    assert cookie == "a=1; Path=/"
    assert header_lines(response.headers, "set-cookie") == ["a=1; Path=/", "_abck=2; Path=/"]
    assert "_abck" not in repr(response.headers)
    assert detect_challenge(403, response.headers, "") == "akamai"


def test_directive_values_are_not_mistaken_for_agent_names() -> None:
    headers = {"X-Robots-Tag": "unavailable_after: Friday, 25-Jun-10 15:00:00 PST, max-snippet: 5, noindex"}
    extracted = extract_page_data("<html></html>", "https://example.com/", headers)
    assert list(_scopes(extracted)) == ["*"]
    assert extracted.x_robots_tag.noindex
