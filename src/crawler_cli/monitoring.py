from __future__ import annotations

from collections.abc import Mapping

from .backends import build_backend
from .config import BackendName, CrawlConfig
from .extract import extract_page_data
from .models import ExtractedContent, FetchResponse
from .response_headers import ResponseHeaders


async def fetch_page(
    url: str,
    *,
    user_agent: str = "canonicalbot/0.1",
    headers: Mapping[str, str] | None = None,
    timeout_seconds: float = 30.0,
    follow_redirects: bool = True,
    backend: BackendName = "aiohttp",
    verify_ssl: bool = True,
    max_response_bytes: int = 5_000_000,
    playwright_cdp_endpoint: str = "",
) -> FetchResponse:
    """Fetch a single page without invoking CrawlEngine or persistence."""
    config = CrawlConfig(
        backend=backend,
        user_agent=user_agent,
        timeout_seconds=timeout_seconds,
        follow_redirects=follow_redirects,
        verify_ssl=verify_ssl,
        max_response_bytes=max_response_bytes,
        playwright_cdp_endpoint=playwright_cdp_endpoint,
        request_headers=dict(headers or {}),
    )
    fetch_backend = build_backend(config)
    try:
        return await fetch_backend.fetch(url)
    finally:
        await fetch_backend.close()


def extract_page(
    html: str,
    headers: Mapping[str, str] | None,
    url: str,
) -> ExtractedContent:
    """Extract SEO-relevant fields from a fetched HTML document."""
    # Copying into a plain dict would lose the repeated field lines.
    if not isinstance(headers, ResponseHeaders):
        headers = ResponseHeaders((headers or {}).items())
    return extract_page_data(html, url, headers)
