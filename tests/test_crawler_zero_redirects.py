"""B2: curl_cffi redirects keep every hop's status (its ``history`` is always empty)."""

from __future__ import annotations

import pytest

from crawler_cli.backends import CurlCffiBackend
from crawler_cli.config import CrawlConfig
from crawler_cli.auth import AuthConfig


class _Resp:
    def __init__(self, status, headers, body=b""):
        self.status_code = status
        self.headers = headers
        self.url = ""
        self._body = body
        self.closed = False

    async def aiter_content(self):
        yield self._body

    async def aclose(self):
        self.closed = True


class _RedirectSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        status, headers, body = self.routes[url]
        response = _Resp(status, headers, body)
        response.url = url
        return response

    async def close(self):
        return None


def _backend(routes, **config):
    backend = CurlCffiBackend(CrawlConfig(backend="curl_cffi", **config))
    session = _RedirectSession(routes)
    backend._session = session  # type: ignore[assignment]
    return backend, session


@pytest.mark.asyncio
async def test_redirect_hops_are_recorded_with_their_status():
    backend, session = _backend(
        {
            "https://e.test/old": (301, {"location": "/mid"}, b""),
            "https://e.test/mid": (302, {"Location": "https://e.test/new"}, b""),
            "https://e.test/new": (200, {"Content-Type": "text/html"}, b"<html>new</html>"),
        }
    )
    result = await backend.fetch("https://e.test/old")
    assert result.status == 200
    assert result.url == "https://e.test/new"
    assert result.requested_url == "https://e.test/old"
    assert result.redirect_chain == [
        {"url": "https://e.test/old", "status": 301},
        {"url": "https://e.test/mid", "status": 302},
    ]
    assert all(kwargs["allow_redirects"] is False for _, kwargs in session.calls)


@pytest.mark.asyncio
async def test_redirect_not_followed_when_disabled():
    backend, _ = _backend({"https://e.test/old": (301, {"location": "/new"}, b"")}, follow_redirects=False)
    result = await backend.fetch("https://e.test/old")
    assert result.status == 301
    assert result.redirect_chain == []


@pytest.mark.asyncio
async def test_credentials_headers_not_sent_to_other_host_on_redirect():
    backend, session = _backend(
        {
            "https://e.test/a": (301, {"location": "https://other.test/b"}, b""),
            "https://other.test/b": (200, {"Content-Type": "text/html"}, b"ok"),
        },
        auth=AuthConfig(domain="e.test", custom_headers={"Signature": "secret"}),
    )
    await backend.fetch("https://e.test/a")
    sent = {url: kwargs["headers"] for url, kwargs in session.calls}
    assert sent["https://e.test/a"]["Signature"] == "secret"
    assert "Signature" not in sent["https://other.test/b"]


@pytest.mark.asyncio
async def test_cross_origin_redirect_drops_cookies_and_authorization_headers():
    """QA P1: flat cookies and Authorization in request headers never follow a redirect off-origin."""
    backend, session = _backend(
        {
            "https://e.test/a": (302, {"location": "https://other.test/b"}, b""),
            "https://other.test/b": (302, {"location": "https://e.test/c"}, b""),
            "https://e.test/c": (200, {"Content-Type": "text/html"}, b"ok"),
        },
        cookies={"session": "s3cret"},
        request_headers={"authorization": "Bearer abc", "X-Trace": "1"},
    )
    await backend.fetch("https://e.test/a")
    sent = {url: {k.lower(): v for k, v in kwargs["headers"].items()} for url, kwargs in session.calls}
    assert "cookie" in sent["https://e.test/a"] and "authorization" in sent["https://e.test/a"]
    assert "cookie" not in sent["https://other.test/b"]
    assert "authorization" not in sent["https://other.test/b"]
    # Custom headers stop at the registrable domain too.
    assert "x-trace" not in sent["https://other.test/b"]
    # Back on the original origin, its own credentials apply again, but a
    # domainless cookie is not restored once the chain has left the site.
    assert "cookie" not in sent["https://e.test/c"]


@pytest.mark.asyncio
async def test_cross_origin_redirect_with_scoped_cookies_sends_only_destination_cookies():
    """QA round 2 P1: a Cookie request header never follows a redirect off-origin, even with scoped cookies."""
    from crawler_cli.cookies import Cookie

    backend, session = _backend(
        {
            "https://e.test/a": (302, {"location": "https://other.test/b"}, b""),
            "https://other.test/b": (200, {"Content-Type": "text/html"}, b"ok"),
        },
        request_headers={"Cookie": "global=leak"},
    )
    backend.config.scoped_cookies = [Cookie(name="s", value="1", domain="e.test", path="/")]
    await backend.fetch("https://e.test/a")
    sent = {url: {k.lower(): v for k, v in kwargs["headers"].items()} for url, kwargs in session.calls}
    assert "global=leak" in sent["https://e.test/a"].get("cookie", "")
    assert "cookie" not in sent["https://other.test/b"]


@pytest.mark.asyncio
async def test_cross_origin_redirect_keeps_only_the_destinations_scoped_cookie():
    from crawler_cli.cookies import Cookie

    backend, session = _backend(
        {
            "https://e.test/a": (302, {"location": "https://other.test/b"}, b""),
            "https://other.test/b": (200, {"Content-Type": "text/html"}, b"ok"),
        },
        request_headers={"Cookie": "global=leak"},
    )
    backend.config.scoped_cookies = [
        Cookie(name="s", value="1", domain="e.test", path="/"),
        Cookie(name="o", value="2", domain="other.test", path="/"),
    ]
    await backend.fetch("https://e.test/a")
    sent = {url: {k.lower(): v for k, v in kwargs["headers"].items()} for url, kwargs in session.calls}
    assert sent["https://other.test/b"]["cookie"] == "o=2"
