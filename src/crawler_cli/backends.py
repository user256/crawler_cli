from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import ipaddress
from ipaddress import ip_address, ip_network
import json
import os
import signal
import socket
import ssl
import sys
import time
import zlib
from abc import ABC, abstractmethod
from email.message import Message
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from typing import Any
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp
import brotli
from curl_cffi.requests import AsyncSession, Cookies

from .authorisation import ScopeManifestDenied
from .config import CrawlConfig
from .budget import BudgetReservation, RunBudget, RunBudgetExhausted
from .cookies import Cookie, build_scoped_cookie_header
from .javascript_urls import _normalise_http_url
from .models import BodyTruncationReason, BrowserRequestObservation, FetchResponse
from .proxy_pool import ProxyPool
from .response_headers import ResponseHeaders
from .exposure_inventory import registrable_domain
from .destination_policy import (
    DefaultDestinationPolicy,
    DestinationPolicy,
    DestinationRejection,
    classify_address,
    normalize_destination_url,
    select_permitted_address,
)
from .portal_policy import (
    ConnectionPurpose,
    PinnedConnection,
    PortalConnectionPolicy,
    PortalPolicyError,
    validate_pinned_connection,
)

# Content-type prefixes that are never HTML/XML and should not be fully
# downloaded. The list is intentionally conservative: only clearly binary
# or non-parseable types. Sitemaps and feeds (text/xml, application/xml,
# application/rss+xml, application/atom+xml) are NOT excluded here because
# the engine parses them. application/xhtml+xml is HTML so also kept.
_SKIP_CONTENT_TYPES = frozenset(
    [
        "image/",
        "audio/",
        "video/",
        "font/",
        "application/pdf",
        "application/zip",
        "application/x-zip",
        "application/octet-stream",
        "application/x-tar",
        "application/x-gzip",
        "application/gzip",
        "application/vnd.ms-",
        "application/vnd.openxmlformats",
    ]
)
# Sniff buffer: read only this many bytes for non-parseable types.
_SNIFF_BYTES = 256

# PerformanceObserver shim injected before page scripts run (ticket 046). It
# accumulates the latest LCP, summed CLS, and worst INP into window.__cwv so
# the backend can read lab Core Web Vitals after the page settles. LCP/CLS use
# buffered entries; INP is approximated from event-timing durations (real INP
# needs interaction — these are lab values, documented as such).
_WEB_VITALS_SHIM = """
(() => {
  if (window.__cwv) return;
  window.__cwv = { lcp: null, cls: 0, inp: null };
  try {
    new PerformanceObserver((list) => {
      const entries = list.getEntries();
      const last = entries[entries.length - 1];
      if (last) window.__cwv.lcp = last.renderTime || last.loadTime || last.startTime;
    }).observe({ type: 'largest-contentful-paint', buffered: true });
  } catch (e) {}
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.hadRecentInput) window.__cwv.cls += entry.value;
      }
    }).observe({ type: 'layout-shift', buffered: true });
  } catch (e) {}
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        const d = entry.duration;
        if (window.__cwv.inp === null || d > window.__cwv.inp) window.__cwv.inp = d;
      }
    }).observe({ type: 'event', buffered: true, durationThreshold: 16 });
  } catch (e) {}
})();
"""

_RENDER_LINK_SNAPSHOT_LIMIT = 2_000
_RENDER_LINK_SCROLL_STEPS = 8
_RENDER_LINK_SCROLL_SETTLE_MS = 100
_RENDER_IMAGE_LAYOUT_LIMIT = 2_000
_RENDER_IMAGE_DOM_SCAN_LIMIT = 10_000
_RENDER_LINK_SNAPSHOT_SCRIPT = """
limit => {
  const anchors = Array.from(document.querySelectorAll('a[href]'));
  const domPath = (node) => {
    const parts = [];
    let current = node;
    while (current && current.nodeType === Node.ELEMENT_NODE && current.tagName !== 'HTML') {
      const tag = current.tagName.toLowerCase();
      const siblings = current.parentElement
        ? Array.from(current.parentElement.children).filter((item) => item.tagName === current.tagName)
        : [];
      parts.unshift(`${tag}:nth-of-type(${siblings.indexOf(current) + 1})`);
      current = current.parentElement;
    }
    return `/html/${parts.join('/')}`;
  };
  const links = [];
  for (const anchor of anchors.slice(0, limit)) {
    let href;
    try { href = new URL(anchor.getAttribute('href'), document.baseURI).href; }
    catch (_) { continue; }
    if (!/^https?:/i.test(href)) continue;
    const style = window.getComputedStyle(anchor);
    const rect = anchor.getBoundingClientRect();
    const inViewport = rect.width > 0 && rect.height > 0 && rect.bottom > 0 &&
      rect.right > 0 && rect.top < window.innerHeight && rect.left < window.innerWidth;
    links.push({
      href,
      anchor_text: (anchor.innerText || anchor.getAttribute('aria-label') || anchor.title || '').trim().slice(0, 250),
      dom_path: domPath(anchor),
      rendered_visible: anchor.getClientRects().length > 0 && style.display !== 'none' &&
        style.visibility !== 'hidden' && Number(style.opacity || 1) > 0,
      in_viewport: inViewport,
    });
  }
  return { total: anchors.length, links };
}
"""


async def _capture_render_link_snapshot(page) -> tuple[list[dict[str, object]], int]:
    snapshot = await page.evaluate(_RENDER_LINK_SNAPSHOT_SCRIPT, _RENDER_LINK_SNAPSHOT_LIMIT)
    if not isinstance(snapshot, dict):
        return [], 0
    links = snapshot.get("links")
    if not isinstance(links, list):
        return [], int(snapshot.get("total", 0) or 0)
    return [dict(row) for row in links if isinstance(row, dict)], int(snapshot.get("total", len(links)) or 0)


_RENDER_IMAGE_LAYOUT_SCRIPT = r"""
(limits) => {
  const observations = [];
  const domPath = (node) => {
    const parts = [];
    let current = node;
    while (current && current.nodeType === Node.ELEMENT_NODE && parts.length < 8) {
      const tag = current.tagName.toLowerCase();
      const siblings = current.parentElement ? Array.from(current.parentElement.children) : [];
      const position = siblings.filter((item) => item.tagName === current.tagName).indexOf(current) + 1;
      parts.unshift(`${tag}:nth-of-type(${position})`);
      current = current.parentElement;
    }
    return `/html/${parts.join('/')}`;
  };
  const inViewport = (rect) => rect.width > 0 && rect.height > 0 && rect.bottom > 0 &&
    rect.right > 0 && rect.top < window.innerHeight && rect.left < window.innerWidth;
  const resourceTiming = (url) => {
    const entries = performance.getEntriesByName(url).filter((entry) => entry.entryType === 'resource');
    const entry = entries.length ? entries[entries.length - 1] : null;
    return entry ? {
      entry_count: entries.length,
      transfer_size: entry.transferSize,
      encoded_body_size: entry.encodedBodySize,
      decoded_body_size: entry.decodedBodySize,
      duration_ms: Math.round(entry.duration * 100) / 100,
    } : null;
  };
  const append = (element, sourceKind, url, naturalWidth, naturalHeight, backgroundSize) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    observations.push({
      source_kind: sourceKind,
      url,
      dom_path: domPath(element),
      natural_width: naturalWidth,
      natural_height: naturalHeight,
      display_width: Math.round(rect.width * 100) / 100,
      display_height: Math.round(rect.height * 100) / 100,
      width_attribute: element.getAttribute('width'),
      height_attribute: element.getAttribute('height'),
      object_fit: style.objectFit || null,
      background_size: backgroundSize,
      rendered_visible: element.getClientRects().length > 0 && style.display !== 'none' &&
        style.visibility !== 'hidden' && Number(style.opacity || 1) > 0,
      in_viewport: inViewport(rect),
      resource_timing: resourceTiming(url),
    });
  };
  const walker = document.createTreeWalker(document.documentElement, NodeFilter.SHOW_ELEMENT);
  let backgroundUrlCount = 0;
  let imageElementCount = 0;
  let truncated = false;
  const cssUrl = /url\((?:"([^"]*)"|'([^']*)'|([^)]*))\)/g;
  let scannedNodeCount = 0;
  let element = walker.nextNode();
  while (element && scannedNodeCount < limits.nodeLimit && observations.length < limits.observationLimit) {
    scannedNodeCount += 1;
    if (element.tagName === 'IMG') {
      imageElementCount += 1;
      const url = element.currentSrc || element.src;
      if (/^https?:/i.test(url)) {
        append(element, 'img', url, element.naturalWidth || 0, element.naturalHeight || 0, null);
      }
    } else {
      const style = window.getComputedStyle(element);
      const background = style.backgroundImage || '';
      if (background && background !== 'none') {
        for (const match of background.matchAll(cssUrl)) {
          let url;
          try { url = new URL((match[1] || match[2] || match[3] || '').trim(), document.baseURI).href; }
          catch (_) { continue; }
          if (!/^https?:/i.test(url)) continue;
          backgroundUrlCount += 1;
          append(element, 'css_background', url, null, null, style.backgroundSize || null);
          if (observations.length >= limits.observationLimit) {
            truncated = true;
            break;
          }
        }
      }
    }
    element = walker.nextNode();
  }
  if (element) truncated = true;
  return {
    scanned_node_count: scannedNodeCount,
    scanned_image_element_count: imageElementCount,
    background_url_count: backgroundUrlCount,
    truncated,
    observations,
  };
}
"""


async def _capture_render_image_layout(page) -> tuple[list[dict[str, object]], dict[str, object]]:
    snapshot = await page.evaluate(
        _RENDER_IMAGE_LAYOUT_SCRIPT,
        {"observationLimit": _RENDER_IMAGE_LAYOUT_LIMIT, "nodeLimit": _RENDER_IMAGE_DOM_SCAN_LIMIT},
    )
    if not isinstance(snapshot, dict):
        return [], {"state": "unavailable", "reason": "invalid_browser_snapshot"}
    raw = snapshot.get("observations")
    rows = [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    scanned_node_count = int(snapshot.get("scanned_node_count", 0) or 0)
    image_count = int(snapshot.get("scanned_image_element_count", 0) or 0)
    truncated = snapshot.get("truncated") is True
    return rows, {
        "state": "partial" if truncated else "complete",
        "scanned_node_count": scanned_node_count,
        "scanned_image_element_count": image_count,
        "background_url_count": int(snapshot.get("background_url_count", 0) or 0),
        "observation_count": len(rows),
        "observation_limit": _RENDER_IMAGE_LAYOUT_LIMIT,
        "dom_scan_limit": _RENDER_IMAGE_DOM_SCAN_LIMIT,
        "truncated": truncated,
        "timing_size_qualification": "cross_origin_resource_timing_sizes_may_be_zero_without_timing_allow_origin",
    }


# RFC 9309 §2.5: crawlers must parse at least 500 KiB of robots.txt.
_ROBOTS_MIN_BYTES = 500 * 1024

_FETCH_PURPOSE: ContextVar[str] = ContextVar("crawler_fetch_purpose", default="initial")


@contextlib.contextmanager
def fetch_purpose(purpose: str):
    """Tell every backend what the fetches inside this block are for.

    robots.txt and sitemaps are parsed, and servers often label them as binary,
    so they are read up to the full response limit instead of being sniffed.
    """
    token = _FETCH_PURPOSE.set(purpose)
    try:
        yield
    finally:
        _FETCH_PURPOSE.reset(token)


def _for_robots() -> bool:
    """Whether the current request reads robots.txt.

    Such a request, and every redirect hop of it, carries the host's effective
    User-Agent and the client's default headers, and nothing else configured:
    no custom headers, cookies (jar or configured) or auth.  Every backend gets
    its headers, Basic credentials and session here, so this is the one rule.
    """
    return _FETCH_PURPOSE.get() == "robots"


def _response_cap(config: CrawlConfig) -> int:
    if _FETCH_PURPOSE.get() == "robots":
        return max(config.max_response_bytes, _ROBOTS_MIN_BYTES)
    return config.max_response_bytes


def _sniffs(content_type: str | None, response_cap: int) -> bool:
    """Whether the binary sniff, not the configured limit, is what bounds this body."""
    return response_cap > _SNIFF_BYTES and _is_skippable_content_type(content_type)


def _is_skippable_content_type(content_type: str | None) -> bool:
    """Return True if the content-type is clearly non-HTML/XML and need not be fully read."""
    if not content_type or _FETCH_PURPOSE.get() in ("robots", "sitemap"):
        return False
    ct_lower = content_type.lower().split(";", 1)[0].strip()
    return any(ct_lower.startswith(skip) for skip in _SKIP_CONTENT_TYPES)


def _user_agent_headers(config: CrawlConfig, url: str) -> dict[str, str]:
    """The User-Agent header for *url*, or no header when none is configured.

    An empty User-Agent means "keep the client's own" (``--impersonate``
    without ``--custom-ua``). curl_cffi sends an empty header value as given,
    which would blank the impersonated profile's User-Agent.
    """
    user_agent = config.effective_user_agent(url)
    return {"User-Agent": user_agent} if user_agent else {}


def _override_headers(headers: dict[str, str], overrides: dict[str, str]) -> None:
    """Apply *overrides*, replacing same-named headers whatever their letter case."""
    names = {name.lower() for name in overrides}
    for name in [name for name in headers if name.lower() in names]:
        del headers[name]
    headers.update(overrides)


# Credentials keep their own, stricter scoping across redirects; every other
# configured header follows the registrable-domain rule below.
_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _same_site(first_url: str, url: str) -> bool:
    """True when *url* is within the registrable domain of *first_url*.

    Hosts without a registrable domain (IP addresses, ``localhost``) must match
    exactly.
    """
    first_host = (urlparse(first_url).hostname or "").rstrip(".")
    host = (urlparse(url).hostname or "").rstrip(".")
    if first_host == host:
        return True
    # The suffix list would read "0.1" as the registrable domain of 10.0.0.1.
    if first_host.rsplit(".", 1)[-1].isdigit() or ":" in first_host:
        return False
    domain = registrable_domain(first_host)
    return domain is not None and registrable_domain(host) == domain


def _site_key(url: str) -> str:
    """What ``_same_site`` compares: the registrable domain, or the host when it has none."""
    host = (urlparse(url).hostname or "").rstrip(".")
    if host.rsplit(".", 1)[-1].isdigit() or ":" in host:
        return host
    return registrable_domain(host) or host


def _named_port(url: str) -> int | None:
    """The port of *url*, or None for its scheme's own, so an https upgrade keeps it."""
    parsed = urlparse(url)
    return None if parsed.port == {"http": 80, "https": 443}.get(parsed.scheme.lower()) else parsed.port


@dataclass(frozen=True)
class SeedScope:
    """Where one run's unscoped cookies and credentials may go.

    *sites* pairs each seed's site with whether it was seeded over https;
    *ports* holds the non-default ports the seeds named.
    """

    sites: frozenset[tuple[str, bool]] = frozenset()
    ports: frozenset[tuple[str, int]] = frozenset()

    @classmethod
    def of(cls, seed_urls: Iterable[str]) -> SeedScope:
        sites: dict[str, bool] = {}
        ports: set[tuple[str, int]] = set()
        for url in seed_urls:
            key = _site_key(url)
            if port := _named_port(url):
                ports.add((key, port))
            sites[key] = sites.get(key, False) or urlparse(url).scheme.lower() == "https"
        return cls(frozenset(sites.items()), frozenset(ports))


class _Run:
    """One run: its scope, and the resource pools it has used."""

    def __init__(self, scope: SeedScope) -> None:
        self.scope = scope
        self.pools: set[_ScopePool] = set()
        self.ended = False

    def end(self) -> None:
        self.ended = True
        for pool in self.pools:
            pool.release(self.scope)
        self.pools.clear()


# Held by the run, never on the caller's config: tasks a run starts inherit it,
# and concurrent runs each see their own. None means no run: a backend used directly.
_RUN: ContextVar[_Run | None] = ContextVar("crawler_run", default=None)


def _current_scope() -> SeedScope | None:
    run = _RUN.get()
    return None if run is None else run.scope


@contextlib.contextmanager
def _holding_run(run: _Run | None):
    """For callbacks that do not inherit the fetch's context."""
    token = _RUN.set(run)
    try:
        yield
    finally:
        _RUN.reset(token)


@contextlib.contextmanager
def seed_scope(seed_urls: Iterable[str]):
    """Make the fetches inside this block one run, seeded with *seed_urls*.

    The outermost block decides, so following a redirect or probing a variant
    from inside it never widens the run. With no URLs, nothing unscoped is sent.

    Each scope gets its own HTTP client or browser context. Runs of one engine
    that are going at once with equal seeds share it, and so the cookies the
    site set (an idle one is also kept for the next such run); use a separate
    engine to isolate them.
    """
    if _RUN.get() is not None:
        yield
        return
    run = _Run(SeedScope.of(seed_urls))
    try:
        with _holding_run(run):
            yield
    finally:
        run.end()


class _ScopePool:
    """One client or browser context per run scope.

    It stays while any run with that scope is going. Of the idle ones only the
    most recently used is kept, so repeated calls for one site still reuse it.
    The None key belongs to direct backend use and is never dropped.
    """

    def __init__(self, dispose: Callable[[Any], Awaitable[object]]) -> None:
        self.items: dict[SeedScope | None, Any] = {}  # least recently used first
        self._runs: Counter[SeedScope] = Counter()
        self._dispose = dispose
        self._closing: set[asyncio.Task] = set()

    def use(self, scope: SeedScope | None) -> Any:
        """The resource for *scope*, if there is one; the current run now holds it."""
        run = _RUN.get()
        if run is not None and not run.ended and self not in run.pools:
            run.pools.add(self)
            self._runs[run.scope] += 1
        item = self.items.pop(scope, None)
        if item is not None:
            self.items[scope] = item
        return item

    def release(self, scope: SeedScope) -> None:
        self._runs[scope] -= 1
        if self._runs[scope] > 0:
            return
        del self._runs[scope]
        idle = [key for key in self.items if key is not None and key not in self._runs]
        for key in idle[:-1]:
            task = asyncio.get_running_loop().create_task(self._discard(self.items.pop(key)))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    async def _discard(self, item: Any) -> None:
        with contextlib.suppress(Exception):
            await self._dispose(item)

    async def close(self) -> None:
        items = list(self.items.values())
        self.items.clear()
        for item in items:
            await self._discard(item)
        await asyncio.gather(*self._closing)


def _seed_site_reaches(url: str) -> bool:
    """Whether a cookie or credential with no scope of its own may go to *url*."""
    scope = _current_scope()
    if scope is None:
        return True
    secure = dict(scope.sites).get(_site_key(url))
    return secure is not None and not (secure and urlparse(url).scheme.lower() == "http")


def _auth_port_allowed(url: str, chain: _RedirectChain | None) -> bool:
    """Unscoped credentials also stay off ports the seeds did not name.

    A cookie ignores ports, an ``Authorization`` value does not: the scheme's
    own port and a seed's are allowed, and without seeds (direct backend use) a
    redirect must keep the first URL's.
    """
    port = _named_port(url)
    if port is None:
        return True
    if (scope := _current_scope()) is not None:
        return (_site_key(url), port) in scope.ports
    return chain is None or port == _named_port(chain.first_url)


def _authorization(config: CrawlConfig, url: str, chain: _RedirectChain | None) -> str:
    """The ``Authorization`` that the ``--auth-*`` credentials add to one request.

    With an explicit domain: that host, and across redirects only the first
    origin.  Without one they follow the domainless-cookie rule, narrowed by
    ``_auth_port_allowed``.
    """
    auth = config.auth
    if not auth:
        return ""
    if auth.domain:
        allowed = auth.applies_to_domain(url) and (chain is None or chain.credentials_allowed)
    else:
        if chain is None:
            allowed = _seed_site_reaches(url) and _auth_port_allowed(url, chain)
        else:
            allowed = chain.auth_allowed(url)
    return auth.authorization() if allowed else ""


class _RedirectChain:
    """What may still be sent along one redirect chain; ``visit`` every hop in order.

    Custom headers stop for the rest of the chain once it leaves the first
    URL's registrable domain, or reaches http after any https hop. Credentials
    go only to the exact origin first requested, and never to http after https.
    Whatever is dropped on a hop is not restored on a later one.
    """

    def __init__(self, first_url: str) -> None:
        self.first_url = first_url
        self.custom_allowed = True
        self.credentials_allowed = True
        self._domainless = True
        self._auth = True
        self._headers_held = False
        self._headers_left = False
        self._seen_https = False
        self.visit(first_url)

    def visit(self, url: str) -> None:
        secure = urlparse(url).scheme.lower() == "https"
        downgraded = self._seen_https and not secure
        self._seen_https = self._seen_https or secure
        if downgraded or not _same_site(self.first_url, url):
            self.custom_allowed = False
        self.credentials_allowed = (
            self.credentials_allowed and not downgraded and _origin(url) == _origin(self.first_url)
        )

    def domainless_allowed(self, url: str) -> bool:
        """Whether domainless cookies go with the hop to *url*; once dropped, never restored."""
        self._domainless = self._domainless and self.custom_allowed and _seed_site_reaches(url)
        return self._domainless

    def auth_allowed(self, url: str) -> bool:
        """Whether ``--auth-*`` credentials without a domain go with the hop to *url*."""
        self._auth = self._auth and self.custom_allowed and _seed_site_reaches(url) and _auth_port_allowed(url, self)
        return self._auth

    def header_scope(self, applies: bool) -> bool:
        """*applies*, until the chain has been in the ``--header`` scope and left it."""
        self._headers_left = self._headers_left or (self._headers_held and not applies)
        self._headers_held = self._headers_held or applies
        return applies and not self._headers_left


def _custom_header_names(config: CrawlConfig) -> set[str]:
    """Lowercased names of configured headers that are neither User-Agent nor credentials."""
    names = {name.lower() for name in config.request_headers}
    if config.auth:
        names.update(name.lower() for name in config.auth.custom_headers)
    return names - _CREDENTIAL_HEADERS - {"user-agent"}


def _without_headers(headers: dict[str, str], names: set[str] | frozenset[str]) -> dict[str, str]:
    return {name: value for name, value in headers.items() if name.lower() not in names}


def _all_cookies(config: CrawlConfig) -> list[Cookie]:
    """Configured cookies; the flat map (ticket 028) is a set of domainless ones."""
    if config.scoped_cookies:
        return list(config.scoped_cookies)
    return [Cookie(name=name, value=value) for name, value in config.cookies.items()]


def _domainless_cookies(config: CrawlConfig) -> list[Cookie]:
    return [cookie for cookie in _all_cookies(config) if not cookie.domain]


def _cookie_header(config: CrawlConfig, url: str, chain: _RedirectChain | None) -> str:
    """Configured cookies for one request.

    A cookie with a domain matches by its own rules (ticket 048). A domainless
    one (``--cookie name=value``) goes only to the seeds' registrable domains,
    and within a redirect chain also follows the custom-header rule.
    """
    follow = _seed_site_reaches(url) if chain is None else chain.domainless_allowed(url)
    return build_scoped_cookie_header([cookie for cookie in _all_cookies(config) if cookie.domain or follow], url)


def _cookie_names(header: str) -> set[str]:
    return {pair.split("=", 1)[0].strip() for pair in header.split(";") if pair.strip()}


def _merge_cookie_header(jar: str, configured: str) -> str:
    """One ``Cookie`` value: the *jar* pairs, with *configured* ones replacing same names."""
    taken = _cookie_names(configured)
    kept = [pair.strip() for pair in jar.split(";") if pair.strip() and pair.split("=", 1)[0].strip() not in taken]
    return "; ".join(filter(None, [*kept, configured]))


# Names the current curl request sends itself, so the session jar must not.
_CONFIGURED_COOKIE_NAMES: ContextVar[frozenset[str]] = ContextVar("configured_cookie_names", default=frozenset())


class _SessionCookies(Cookies):
    """curl_cffi's session jar, minus the names configured for this request."""

    def get_cookies_for_curl(self, request: Any) -> list[Any]:
        taken = _CONFIGURED_COOKIE_NAMES.get()
        return [morsel for morsel in super().get_cookies_for_curl(request) if morsel.name not in taken]


def _merge_header_cookie(header: str, cookies: str) -> str:
    """Merge a configured ``Cookie`` header with configured cookies by name.

    Both are already scoped to the request. A cookie wins over the header's
    same name, every other name is kept, and no name is sent twice.
    """
    if not cookies:
        # Sent exactly as typed, a name repeated in it included.
        return header
    by_name = {pair.split("=", 1)[0].strip(): pair.strip() for pair in header.split(";") if pair.strip()}
    return _merge_cookie_header("; ".join(by_name.values()), cookies)


def _request_headers(config: CrawlConfig, url: str, chain: _RedirectChain | None = None) -> dict[str, str]:
    """Headers for a request to *url*; *chain* is given when it belongs to a redirect chain."""
    headers = _user_agent_headers(config, url)
    if _for_robots():
        return headers
    _override_headers(headers, config.request_headers)
    # Scoped cookies (ticket 048) take precedence over the flat map (ticket 028).
    cookie_value = _cookie_header(config, url, chain)
    auth = config.auth
    if auth:
        credentials = chain is None or chain.credentials_allowed
        applies = auth.applies_to(url) if chain is None else chain.header_scope(auth.applies_to(url))
        if applies and credentials:
            _override_headers(headers, auth.custom_headers)
        elif applies or (chain is not None and auth.applies_to(chain.first_url)):
            # A redirect off the credential origin: only non-credential headers go on.
            _override_headers(headers, _without_headers(auth.custom_headers, _CREDENTIAL_HEADERS))
    if chain is not None:
        if not chain.credentials_allowed:
            # Whatever their source; configured cookies are already filtered to this hop.
            headers = _without_headers(headers, _CREDENTIAL_HEADERS)
        if not chain.custom_allowed:
            headers = _without_headers(headers, _custom_header_names(config))
    authorization = _authorization(config, url, chain)
    if authorization:
        _override_headers(headers, {"Authorization": authorization})
    # Whatever Cookie header is still in scope for this hop joins the cookies.
    header_cookie = next((value for name, value in headers.items() if name.lower() == "cookie"), "")
    merged = _merge_header_cookie(header_cookie, cookie_value)
    if merged:
        _override_headers(headers, {"Cookie": merged})
    return headers


# The policy-guarded path disables aiohttp's transparent decompression so the
# run ledger can see real transfer bytes.  aiohttp's default Accept-Encoding is
# built from whatever optional codecs happen to be installed ("br"/"zstd" when
# brotli/zstandard are importable), so it must be pinned to what
# ``_WireBodyDecoder`` can actually decode rather than inherited.  ``brotli``
# is a declared dependency precisely so "br" can be both advertised here and
# decoded under the same bounded leases as gzip/deflate.
_GUARDED_ACCEPT_ENCODING = "gzip, deflate, br"


def _guarded_request_headers(config: CrawlConfig, url: str, *, chain: _RedirectChain | None = None) -> dict[str, str]:
    """Headers for one policy-pinned request."""
    headers = _request_headers(config, url, chain)
    headers["Accept-Encoding"] = _GUARDED_ACCEPT_ENCODING
    return headers


def _proxy_url(config: CrawlConfig) -> str | None:
    """Build the effective proxy URL, folding in ``proxy_auth`` if given.

    Returns None when no proxy is configured. When ``proxy_auth`` is set and the
    proxy URL has no embedded credentials, ``user:pass@`` is injected after the
    scheme.
    """
    if not config.proxy:
        return None
    proxy = config.proxy
    if config.proxy_auth and "@" not in proxy.split("://", 1)[-1]:
        scheme, _, rest = proxy.partition("://")
        if rest:
            return f"{scheme}://{config.proxy_auth}@{rest}"
        return f"{config.proxy_auth}@{proxy}"
    return proxy


def _playwright_proxy(config: CrawlConfig) -> dict[str, str] | None:
    """Playwright wants the proxy split into server + optional username/password."""
    if not config.proxy:
        return None
    proxy_setting: dict[str, str] = {"server": config.proxy}
    if config.proxy_auth and ":" in config.proxy_auth:
        user, password = config.proxy_auth.split(":", 1)
        proxy_setting["username"] = user
        proxy_setting["password"] = password
    return proxy_setting


def _robots_hop_scope(config: CrawlConfig):
    """aiohttp middleware giving every robots.txt redirect hop its own host's User-Agent."""

    async def scope(request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType):
        request.headers.popall("User-Agent", None)
        request.headers.update(_user_agent_headers(config, str(request.url)))
        return await handler(request)

    return scope


def _decode_body(body: bytes, content_type: str | None) -> str:
    # Parameter names are case-insensitive and values may be quoted.
    header = Message()
    header["content-type"] = content_type or ""
    try:
        return body.decode(header.get_content_charset() or "utf-8", errors="replace")
    except (LookupError, ValueError):
        return body.decode("utf-8", errors="replace")


class _WireBodyDecoder:
    """Incrementally decode a policy-path response without hiding wire bytes.

    aiohttp's default transparent decompression deliberately stays enabled for
    legacy backends. The policy/budget path turns it off so its artifact can
    distinguish transfer bytes from decoded bytes. Unsupported and composite
    encodings are rejected before bytes can reach parsers; gzip members are
    decoded one-by-one so a partial/concatenated transfer cannot look complete.
    """

    def __init__(self, content_encoding: str | None) -> None:
        self._encoding = (content_encoding or "").lower().strip()
        self._decoder: zlib.Decompress | None = None
        self._brotli: brotli.Decompressor | None = None
        self._pending_input = b""
        # Brotli honours ``output_buffer_limit`` only as a floor to stop
        # growing at, so one call can return up to an internal chunk more than
        # asked for.  The overshoot is held here and served under a later
        # lease, which keeps every settlement inside the bytes it reserved.
        self._pending_output = b""
        self._member_open = False
        self._flushed = False
        self._complete = self._encoding in {"", "identity"}
        self._supported = self._encoding in {"", "identity", "gzip", "deflate", "br"}

    @property
    def supported(self) -> bool:
        return self._supported

    @property
    def complete(self) -> bool:
        return self._complete

    @property
    def has_unconsumed_tail(self) -> bool:
        """Whether the decoder still owes output from bytes already read.

        Brotli additionally forbids new input while it is working through what
        it has, so that state counts as a tail too: the caller must take
        another output-only lease instead of pulling from the socket.
        """
        if self._pending_input or self._pending_output:
            return True
        return self._brotli is not None and not self._brotli.can_accept_more_data()

    def _take_pending_output(self, limit: int) -> bytes:
        """Serve buffered decoder output without exceeding the lease."""
        out = self._pending_output[:limit]
        self._pending_output = self._pending_output[limit:]
        return out

    def _decode_brotli(self, wire: bytes, limit: int) -> bytes:
        """Decode one bounded brotli step, buffering any overshoot.

        Brotli has no member concatenation: input arriving after the stream
        finishes is a malformed transfer, which ``process`` reports by raising.
        """
        if self._brotli is None:
            self._brotli = brotli.Decompressor()
            self._member_open = True
            self._complete = False
        produced = self._brotli.process(wire, limit)
        self._complete = self._brotli.is_finished()
        if self._complete:
            self._member_open = False
        if len(produced) > limit:
            self._pending_output = produced[limit:]
            produced = produced[:limit]
        return produced

    def _new_decoder(self) -> zlib.Decompress:
        if self._encoding == "gzip":
            return zlib.decompressobj(16 + zlib.MAX_WBITS)
        return zlib.decompressobj()

    def decode(self, wire: bytes, limit: int, *, _draining_tail: bool = False) -> bytes:
        if self.has_unconsumed_tail and not _draining_tail:
            raise RuntimeError("decoder input must be drained before reading more wire bytes")
        if self._encoding in {"", "identity"}:
            return wire[:limit]
        if self._encoding == "br":
            return self._decode_brotli(wire, limit)

        chunks: list[bytes] = []
        remaining = limit
        pending = wire
        while pending and remaining > 0:
            if self._decoder is None:
                self._decoder = self._new_decoder()
                self._member_open = True
                self._complete = False
            decoded = self._decoder.decompress(pending, remaining)
            if decoded:
                chunks.append(decoded)
                remaining -= len(decoded)
            if self._decoder.eof:
                pending = self._decoder.unused_data
                self._decoder = None
                self._member_open = False
                self._complete = True
                # ``pending`` starts the next gzip member (RFC 1952 permits
                # concatenation). For deflate, trailing bytes are rejected as
                # a second malformed member rather than silently ignored.
                if pending and self._encoding == "deflate":
                    self._complete = False
                    self._member_open = True
                    break
                if remaining == 0:
                    # Preserve a following gzip member for a fresh output
                    # lease rather than losing already-read wire bytes.
                    self._pending_input = pending
                    break
                continue
            pending = self._decoder.unconsumed_tail
            if pending:
                # A bounded decompress output left wire input in zlib. Keep
                # it for ``decode_unconsumed_tail`` rather than reading the
                # next socket chunk and overwriting the implicit state.
                self._pending_input = pending
                break
            if remaining == 0:
                break
            if not self._decoder.eof:
                # All supplied input belongs to an unfinished member. Its
                # validity is decided only once the stream reaches EOF.
                break
        return b"".join(chunks)

    def decode_unconsumed_tail(self, limit: int) -> bytes:
        """Drain input or output the decoder retained after a bounded decode.

        Those bytes were already consumed from the socket, so callers must
        account them as decoded output under a fresh lease with *zero* wire
        bytes.  Reading another socket chunk first would silently discard the
        tail and truncate otherwise permitted large compressed bodies.
        """
        if limit <= 0:
            return b""
        if self._pending_output:
            return self._take_pending_output(limit)
        if self._pending_input:
            pending = self._pending_input
            self._pending_input = b""
            return self.decode(pending, limit, _draining_tail=True)
        return self.drain_buffered_output(limit)

    def drain_buffered_output(self, limit: int) -> bytes:
        """Pull decoded output brotli still holds with no further wire input.

        Brotli buffers internally, so a finished transfer can still owe several
        chunks after its last socket read. ``process`` with empty input is the
        documented way to collect them, and an empty return is the only
        reliable signal that nothing is left.
        """
        if limit <= 0:
            return b""
        if self._pending_output:
            return self._take_pending_output(limit)
        if self._encoding != "br" or self._brotli is None:
            return b""
        return self._decode_brotli(b"", limit)

    def flush(self, limit: int) -> bytes:
        if self._encoding == "br":
            return self.drain_buffered_output(limit)
        if self._decoder is None or limit <= 0 or not self._decoder.eof or self._flushed:
            return b""
        # zlib's flush finalises the object, so it is called exactly once.
        self._flushed = True
        return self._decoder.flush(limit)


async def _read_budgeted_body(
    response: aiohttp.ClientResponse,
    *,
    budget: RunBudget | None,
    reservation: BudgetReservation | None,
    max_response_bytes: int,
    content_type: str | None,
) -> tuple[bytes, int, int, bool, BodyTruncationReason | None]:
    """Read a body using bounded wire leases and explicit decode accounting.

    ``max_bytes`` charges ``max(wire, decoded)``.  Every lease bounds both the
    next wire read and decoder output, so a compressed response cannot expand
    beyond the remaining run capacity before the ledger observes it. Decoded
    bytes are also capped by ``max_response_bytes`` before they can reach
    parsing/hashing. A budget hit is a partial terminal response, not an
    uncaught worker exception.
    """
    cap = _SNIFF_BYTES if _sniffs(content_type, max_response_bytes) else max_response_bytes
    decoder = _WireBodyDecoder(response.headers.get("Content-Encoding"))
    if not decoder.supported:
        # A composite encoding needs reverse-order decoding and an unknown one
        # cannot be safely represented as HTML. Keep the response opaque.
        return b"", 0, 0, True, "unsupported_content_encoding"
    chunks: list[bytes] = []
    wire_total = 0
    decoded_total = 0
    truncated = False
    stop_reason: BodyTruncationReason | None = None

    while decoded_total < cap and wire_total < cap:
        # Cap both transfer and decoded bytes per response.  The transfer cap
        # prevents a badly-compressible/opaque encoding from bypassing the
        # response ceiling while the decoded cap prevents expansion bombs.
        drain_unconsumed_tail = decoder.has_unconsumed_tail
        wanted = min(65536, cap - decoded_total)
        if not drain_unconsumed_tail:
            wanted = min(wanted, cap - wire_total)
        lease = None
        wire = b""
        decoded = b""
        try:
            if budget is not None and reservation is not None:
                lease = await budget.reserve_bytes(reservation, wanted)
                wanted = lease.reserved_bytes
            # The decoder output limit is the byte lease as well as the
            # per-response cap.  A gzip/deflate expansion therefore cannot
            # overspend ``max_bytes`` between ledger settlements.
            decoded_limit = min(cap - decoded_total, wanted)
            if drain_unconsumed_tail:
                # The next lease is decoded-output capacity for input that
                # zlib already buffered; it intentionally performs no socket
                # read and therefore settles with wire_bytes=0.
                decoded = decoder.decode_unconsumed_tail(decoded_limit)
            else:
                wire = await response.content.read(wanted)
                decoded = decoder.decode(wire, decoded_limit) if wire else b""
        except RunBudgetExhausted as exc:
            truncated = True
            stop_reason = exc.reason
            break
        except (zlib.error, brotli.error):
            # Treat a corrupt encoded body exactly like a premature EOF: its
            # prefix is diagnostics only and must never be extracted/hashed.
            truncated = True
            stop_reason = "incomplete_content_encoding"
            break
        finally:
            if lease is not None:
                # A failed read accounts no wire/decoded bytes but must always
                # release the concurrent lease.
                await budget.settle_bytes(lease, wire_bytes=len(wire), decoded_bytes=len(decoded))

        wire_total += len(wire)
        decoded_total += len(decoded)
        if decoded:
            chunks.append(decoded)
        if drain_unconsumed_tail:
            if decoded_total >= cap:
                truncated = True
                stop_reason = "max_response_bytes"
                break
            # Keep draining already-read compressed input before pulling a
            # fresh socket chunk. A non-empty tail always makes progress under
            # a positive output limit; the next iteration gets a fresh lease.
            continue
        if not wire:
            # No more transfer bytes, but the decoder can still owe output: a
            # gzip trailer is one chunk, while brotli buffers internally and
            # may owe several. Drain until it stops producing or the response
            # cap binds.
            while decoded_total < cap:
                try:
                    tail = decoder.flush(cap - decoded_total)
                except (zlib.error, brotli.error):
                    truncated = True
                    stop_reason = "incomplete_content_encoding"
                    break
                if not tail:
                    break
                if budget is not None and reservation is not None:
                    try:
                        # ``record_decoded_bytes`` charges accounted capacity
                        # and so can hit ``max_bytes``. That is still a partial
                        # terminal response, never an exception out of the
                        # read: drop the unaccountable tail and stop.
                        await budget.record_decoded_bytes(reservation, len(tail))
                    except RunBudgetExhausted as exc:
                        truncated = True
                        stop_reason = exc.reason
                        break
                chunks.append(tail)
                decoded_total += len(tail)
            if stop_reason is None and not decoder.complete:
                truncated = True
                stop_reason = "max_response_bytes" if decoded_total >= cap else "incomplete_content_encoding"
            break
        if decoded_total >= cap or wire_total >= cap:
            truncated = True
            stop_reason = "max_response_bytes"
            break

    return b"".join(chunks), wire_total, decoded_total, truncated, stop_reason


_COOKIE_HEADERS = frozenset({"cookie", "set-cookie", "set-cookie2"})


async def _playwright_response_headers(response: Any) -> ResponseHeaders:
    """Headers with repeated fields intact and, like ``response.headers``, no cookies.

    ``response.headers`` joins repeated ``Link`` fields with a newline and
    loses ``X-Robots-Tag`` line boundaries; ``headers_array`` keeps both.
    """
    try:
        pairs = [(item["name"], item["value"]) for item in await response.headers_array()]
    except Exception:
        pairs = list(response.headers.items())
    return ResponseHeaders((name.lower(), value) for name, value in pairs if name.lower() not in _COOKIE_HEADERS)


async def _playwright_redirect_chain(response: object) -> list[dict[str, object]]:
    """Reconstruct the redirect chain for a Playwright navigation (ticket 122).

    Playwright has no ``history`` list; it links each request to the one it was
    ``redirected_from``. Walk that backwards, reading each hop's response status
    where available, and return the hops in request order. Best-effort — a hop
    whose response isn't retrievable is recorded with ``status=None``."""
    if response is None:
        return []
    chain: list[dict[str, object]] = []
    request = getattr(response, "request", None)
    request = getattr(request, "redirected_from", None) if request is not None else None
    while request is not None:
        status: int | None = None
        try:
            hop_response = await request.response()
            if hop_response is not None:
                status = hop_response.status
        except Exception:
            status = None
        chain.append({"url": request.url, "status": status})
        request = getattr(request, "redirected_from", None)
    chain.reverse()
    return chain


def build_proxy_pool(config: CrawlConfig) -> "ProxyPool | None":
    """Build a ProxyPool from config, honouring gateway vs list mode.

    Gateway mode (ticket 072): the single ``proxy`` endpoint (with ``proxy_auth``
    folded in) is the one rotating-gateway URL. List mode (ticket 045): the
    ``proxies`` list. Returns None when no proxy is configured.
    """
    if config.proxy_mode == "gateway":
        endpoint = _proxy_url(config)
        if not endpoint:
            return None
        return ProxyPool(proxies=[endpoint], mode="gateway")
    if config.proxies:
        return ProxyPool(
            proxies=list(config.proxies),
            mode="list",
            rotation=config.proxy_rotation,
            max_failures=config.proxy_max_failures,
            cooldown_seconds=config.proxy_cooldown_seconds,
        )
    return None


class FetchBackend(ABC):
    def __init__(self, config: CrawlConfig) -> None:
        self.config = config
        self._proxy_pool: ProxyPool | None = build_proxy_pool(config)

    def _select_proxy(self, url: str) -> str | None:
        """Pick a proxy for *url*: from the pool if configured, else the single
        ``proxy`` (ticket 027/045)."""
        if self._proxy_pool is not None:
            return self._proxy_pool.select(url)
        return _proxy_url(self.config)

    def _report_proxy(self, proxy: str | None, *, ok: bool) -> None:
        if self._proxy_pool is None or proxy is None:
            return
        if ok:
            self._proxy_pool.report_success(proxy)
        else:
            self._proxy_pool.report_failure(proxy)

    @abstractmethod
    async def fetch(self, url: str) -> FetchResponse:
        raise NotImplementedError

    async def fetch_resilient(self, url: str) -> FetchResponse:
        """fetch() with gateway retry-on-failure (ticket 072).

        In gateway mode a failed fetch (status 0, i.e. connection/proxy error)
        is retried through the same endpoint up to ``proxy_gateway_max_retries``
        times — each retry gets a fresh server-side exit IP. In list mode (or no
        proxy) this is a plain single fetch; the list pool's own eviction handles
        bad proxies. Non-zero HTTP statuses (incl. 403/blocks) are returned as-is
        for the engine's challenge handling (ticket 074), not retried here.
        """
        if self._proxy_pool is None or not self._proxy_pool.is_gateway:
            return await self.fetch(url)
        attempts = max(1, self.config.proxy_gateway_max_retries + 1)
        result = await self.fetch(url)
        for _ in range(attempts - 1):
            if result.status != 0:
                return result
            result = await self.fetch(url)
        return result

    async def fetch_for_purpose(self, url: str, purpose: ConnectionPurpose) -> FetchResponse:
        """Fetch a URL from a known call site.

        Backends without Portal policy support preserve their usual behaviour;
        the engine refuses to use them when a policy is configured.
        """
        if self.config.portal_connection_policy is not None:
            raise PortalPolicyError("This backend cannot enforce the Portal connection policy")
        with fetch_purpose(purpose):
            return await self.fetch_resilient(url)

    async def close(self) -> None:
        return None


class AiohttpBackend(FetchBackend):
    def __init__(self, config: CrawlConfig) -> None:
        super().__init__(config)
        self._session: aiohttp.ClientSession | None = None
        self._scoped = _ScopePool(lambda session: session.close())
        self._robots_session: aiohttp.ClientSession | None = None
        self._ssl_context: ssl.SSLContext | None = None
        # Set per CrawlEngine run.  Direct backend users retain the legacy
        # unlimited behaviour unless they explicitly attach a RunBudget.
        self._run_budget: RunBudget | None = None

    def set_run_budget(self, budget: RunBudget | None) -> None:
        """Attach the engine-owned ledger for policy-pinned requests."""
        self._run_budget = budget

    def _get_ssl_context(self) -> ssl.SSLContext | None:
        if not self.config.verify_ssl:
            if self._ssl_context is None:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                self._ssl_context = ctx
            return self._ssl_context
        return None

    def _destination_policy(self) -> DestinationPolicy | None:
        """Return the built-in guard for this run, or None when it is off.

        An external Portal policy owns the decision when one is configured, so
        the built-in guard stands down rather than second-guessing it.
        """
        if self.config.portal_connection_policy is not None or self.config.destination_guard == "off":
            return None
        return DestinationPolicy(
            allow_private_network=self.config.allow_private_network,
            allow_networks=tuple(ip_network(cidr, strict=False) for cidr in self.config.allow_network_cidrs),
        )

    def _guard_request_url(self, url: str) -> None:
        """Reject a URL the guarding resolver would never be asked about.

        aiohttp connects straight to a literal-IP URL without consulting a
        resolver, so without this check ``http://169.254.169.254/`` would pass
        the resolver guard untouched.
        """
        policy = self._destination_policy()
        if policy is None:
            return
        _url, hostname, _port = normalize_destination_url(url)
        try:
            literal = ip_address(hostname)
        except ValueError:
            return
        reason = classify_address(literal, policy)
        if reason is not None:
            raise DestinationRejection(reason, hostname)

    async def _guard_redirect(
        self,
        _session: aiohttp.ClientSession,
        _context: aiohttp.TraceConfigCtx,
        params: aiohttp.TraceRequestRedirectParams,
    ) -> None:
        """Refuse a redirect target before aiohttp opens the next hop."""
        # aiohttp also follows the obsolete URI header.
        location = params.response.headers.get("Location") or params.response.headers.get("URI")
        if location:
            target = urljoin(str(params.response.url), location)
            self._guard_request_url(target)
            # As in the pinned path, an out-of-scope hop is refused before it
            # is requested (ticket 148).
            if self.config.scope_predicate is not None:
                self.config.scope_predicate.require(target, purpose="redirect")

    async def _get_session(self) -> aiohttp.ClientSession:
        robots = _for_robots()
        scope = _current_scope()
        session = self._robots_session if robots else self._cached_session(scope)
        if session is None or session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.timeout_seconds)
            policy = self._destination_policy()
            connector = aiohttp.TCPConnector(
                limit=max(self.config.max_concurrency, 10),
                ssl=self._get_ssl_context(),
                resolver=_GuardedResolver(policy) if policy is not None else None,
                # A cached answer would let a name that resolved to a permitted
                # address earlier be reused after it starts resolving elsewhere.
                use_dns_cache=policy is None,
            )
            trace = aiohttp.TraceConfig()

            trace.on_request_redirect.append(self._guard_redirect)
            session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                trace_configs=[trace],
                # robots.txt neither sends nor keeps cookies.
                cookie_jar=aiohttp.DummyCookieJar() if robots else None,
                # With no configured User-Agent, send none rather than aiohttp's own.
                skip_auto_headers=("User-Agent",),
            )
            if robots:
                self._robots_session = session
            elif scope is None:
                self._session = session
            else:
                self._scoped.items[scope] = session
        return session

    def _cached_session(self, scope: SeedScope | None) -> aiohttp.ClientSession | None:
        """The client for *scope*: a run with other seeds never sees its cookie jar."""
        return self._session if scope is None else self._scoped.use(scope)

    def _redirect_header_kwargs(self, first_url: str) -> dict[str, Any]:
        """Re-scope configured headers on every hop aiohttp follows by itself."""
        if _for_robots():
            return {"middlewares": (_robots_hop_scope(self.config),)}
        names = _custom_header_names(self.config)
        configured = [*self.config.request_headers, *(self.config.auth.custom_headers if self.config.auth else ())]
        authorization = self.config.auth.authorization() if self.config.auth else ""
        if authorization:
            configured.append("Authorization")
        carries_credentials = any(name.lower() in _CREDENTIAL_HEADERS for name in configured)
        if not (names or carries_credentials or self.config.cookies or self.config.scoped_cookies):
            return {}
        chain = _RedirectChain(first_url)

        async def scope(request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType):
            url = str(request.url)
            chain.visit(url)
            for name in names:
                request.headers.popall(name, None)
            computed = _request_headers(self.config, url, chain)
            if authorization:
                # Decided afresh for each hop, like the Cookie below.
                request.headers.popall("Authorization", None)
            if not chain.credentials_allowed:
                # Not left to aiohttp: releases within our pin drop only
                # Authorization, and it removes one spelling of a header.
                for name in _CREDENTIAL_HEADERS:
                    request.headers.popall(name, None)
            for name, value in computed.items():
                if name.lower() in names or name.lower() == "authorization":
                    request.headers[name] = value
            # aiohttp carries the first request's Cookie along, whatever the
            # path, so rebuild it for each hop and merge the session jar back.
            request.headers.popall("Cookie", None)
            cookie = next((value for name, value in computed.items() if name.lower() == "cookie"), "")
            if cookie:
                request.headers["Cookie"] = cookie
            if (session := self._cached_session(_current_scope())) is not None:
                # A configured value wins over one the site set.
                taken = _cookie_names(cookie)
                stored = session.cookie_jar.filter_cookies(request.url)
                request.update_cookies({name: morsel for name, morsel in stored.items() if name not in taken})
            return await handler(request)

        return {"middlewares": (scope,)}

    async def fetch(self, url: str) -> FetchResponse:
        self._guard_request_url(url)
        session = await self._get_session()
        headers = _request_headers(self.config, url)
        proxy = self._select_proxy(url)
        started = time.monotonic()
        try:
            response_cm = session.get(
                url,
                headers=headers,
                allow_redirects=self.config.follow_redirects,
                ssl=self._get_ssl_context(),
                proxy=proxy,
                **self._redirect_header_kwargs(url),
            )
            response = await response_cm.__aenter__()
        except ScopeManifestDenied:
            # The proxy delivered the redirect; the refusal is ours.
            self._report_proxy(proxy, ok=True)
            raise
        except Exception:
            self._report_proxy(proxy, ok=False)
            raise
        try:
            # Response headers are available here, before the body is read,
            # so this is a good proxy for time-to-first-byte.
            ttfb = time.monotonic() - started
            header_map = ResponseHeaders(response.headers.items())
            ct = header_map.get("Content-Type")
            cap = _response_cap(self.config)
            sniff = _sniffs(ct, cap)
            if sniff:
                cap = _SNIFF_BYTES
            truncated = False
            # Stream in chunks, stopping as soon as we hit the cap.
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(65536):
                remaining = cap - total
                # A sniff that ends exactly at the cap has left nothing behind.
                if len(chunk) > remaining or (len(chunk) == remaining and not sniff):
                    chunks.append(chunk[:remaining])
                    total += remaining
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)
            body = b"".join(chunks)

            elapsed = time.monotonic() - started
            # aiohttp keeps each redirect response in ``history`` (ticket 122).
            redirect_chain = [{"url": str(hop.url), "status": hop.status} for hop in response.history]
            result = FetchResponse(
                url=str(response.url),
                requested_url=url,
                status=response.status,
                headers=header_map,
                body=body,
                text=_decode_body(body, ct),
                ttfb_seconds=ttfb,
                elapsed_seconds=elapsed,
                body_truncated=truncated,
                body_sniffed=sniff and truncated,
                redirect_chain=redirect_chain,
            )
        except Exception:
            await response_cm.__aexit__(*sys.exc_info())
            self._report_proxy(proxy, ok=False)
            raise
        else:
            await response_cm.__aexit__(None, None, None)
            self._report_proxy(proxy, ok=True)
            return result

    async def fetch_for_purpose(self, url: str, purpose: ConnectionPurpose) -> FetchResponse:
        """Fetch through a connection policy, following redirects manually."""
        with fetch_purpose(purpose):
            return await self._fetch_through_policy(url, purpose)

    async def _fetch_through_policy(self, url: str, purpose: ConnectionPurpose) -> FetchResponse:
        policy: PortalConnectionPolicy | None = self.config.portal_connection_policy
        if policy is None and self.config.destination_guard == "pinned":
            # The strict tier reuses this loop rather than growing a second
            # one: it re-authorizes and pins every hop already (ticket 149).
            builtin = self._destination_policy()
            if builtin is not None:
                policy = DefaultDestinationPolicy(builtin)
        if policy is None:
            return await self.fetch_resilient(url)

        requested_url = url
        current_url = url
        current_purpose = purpose
        redirect_chain: list[dict[str, object]] = []
        chain = _RedirectChain(url)
        max_redirects = 10
        for _ in range(max_redirects + 1):
            pinned = await policy.authorize(current_url, current_purpose)
            validate_pinned_connection(current_url, pinned)
            result, location = await self._fetch_pinned(current_url, pinned, requested_url, chain=chain)
            if not self.config.follow_redirects or result.status not in {301, 302, 303, 307, 308}:
                result.redirect_chain = redirect_chain
                return result
            if not location:
                result.redirect_chain = redirect_chain
                return result
            redirect_chain.append({"url": current_url, "status": result.status})
            current_url = urljoin(current_url, location)
            chain.visit(current_url)
            current_purpose = "redirect"
            # This path follows redirects by hand, so an out-of-scope hop can be
            # refused before its connection is opened rather than discovered
            # afterwards (ticket 148).
            if self.config.scope_predicate is not None:
                self.config.scope_predicate.require(current_url, purpose="redirect")
        raise PortalPolicyError(f"Too many redirects while fetching {requested_url!r}")

    async def _fetch_pinned(
        self,
        url: str,
        pinned: PinnedConnection,
        requested_url: str,
        *,
        chain: _RedirectChain | None = None,
    ) -> tuple[FetchResponse, str | None]:
        """Open one connection whose resolver can return only *pinned.address*."""
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_seconds)
        connector = aiohttp.TCPConnector(
            resolver=_PinnedResolver(pinned),
            use_dns_cache=False,
            force_close=True,
            limit=1,
            ssl=self._get_ssl_context(),
        )
        reservation = await self._run_budget.reserve() if self._run_budget is not None else None
        try:
            started = time.monotonic()
            # Disable transparent decompression only on this guarded path so
            # the run ledger sees the actual transfer bytes and we can report
            # decoded bytes separately.
            async with aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                auto_decompress=False,
                skip_auto_headers=("User-Agent",),
            ) as session:
                async with session.get(
                    url,
                    headers=_guarded_request_headers(self.config, url, chain=chain),
                    allow_redirects=False,
                    ssl=self._get_ssl_context(),
                ) as response:
                    ttfb = time.monotonic() - started
                    header_map = ResponseHeaders(response.headers.items())
                    ct = header_map.get("Content-Type")
                    body, wire_bytes, decoded_bytes, truncated, truncation_reason = await _read_budgeted_body(
                        response,
                        budget=self._run_budget,
                        reservation=reservation,
                        max_response_bytes=_response_cap(self.config),
                        content_type=ct,
                    )
                    elapsed = time.monotonic() - started
                    return (
                        FetchResponse(
                            url=str(response.url),
                            requested_url=requested_url,
                            status=response.status,
                            headers=header_map,
                            body=body,
                            text=_decode_body(body, ct),
                            ttfb_seconds=ttfb,
                            elapsed_seconds=elapsed,
                            body_truncated=truncated,
                            body_sniffed=truncation_reason == "max_response_bytes"
                            and _sniffs(ct, _response_cap(self.config)),
                            wire_bytes=wire_bytes,
                            decoded_bytes=decoded_bytes,
                            accounted_bytes=max(wire_bytes, decoded_bytes),
                            body_truncation_reason=truncation_reason,
                        ),
                        response.headers.get("Location"),
                    )
        finally:
            if reservation is not None:
                await self._run_budget.settle(reservation)

    async def close(self) -> None:
        for session in (self._session, self._robots_session):
            if session is not None and not session.closed:
                await session.close()
        self._session = self._robots_session = None
        await self._scoped.close()


def _browser_url_denied(url: str, policy: DestinationPolicy) -> bool:
    """Decide a browser URL the guard could not reduce to a literal address."""
    try:
        normalize_destination_url(url)
    except DestinationRejection:
        return True
    return False


def _browser_request_denied(url: str, policy: DestinationPolicy) -> bool:
    """Whether the guard refuses a URL Chromium is about to request."""
    try:
        _url, hostname, _port = normalize_destination_url(url)
        literal = ip_address(hostname)
    except (DestinationRejection, ValueError):
        # Either the URL is structurally disallowed, or the host is a name
        # this process cannot resolve on Chromium's behalf.
        return _browser_url_denied(url, policy)
    return classify_address(literal, policy) is not None


class _GuardedResolver(aiohttp.abc.AbstractResolver):
    """Classify every resolved address at connect time (ticket 149).

    This is the default ``resolver`` guard tier. Because the check runs inside
    resolution, it sees exactly the addresses the socket will use and there is
    no window between checking and connecting -- it closes the rebinding gap
    structurally, and far more cheaply than a per-request pinned connector.

    It cannot see a URL that names a literal IP, because aiohttp connects to
    those without consulting a resolver at all. ``AiohttpBackend`` therefore
    also checks the request URL before the request is made.
    """

    def __init__(self, policy: DestinationPolicy, inner: aiohttp.abc.AbstractResolver | None = None) -> None:
        self._policy = policy
        self._inner = inner or aiohttp.DefaultResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict[str, object]]:
        hosts = await self._inner.resolve(host, port, family)
        addresses = [str(entry["host"]) for entry in hosts]
        # Fail closed on the whole answer set: see select_permitted_address.
        select_permitted_address(addresses, self._policy)
        return hosts

    async def close(self) -> None:
        await self._inner.close()


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolver for one request; it never asks DNS for a policy-guarded host."""

    def __init__(self, pinned: PinnedConnection) -> None:
        self._pinned = pinned

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict[str, object]]:
        if host.lower().rstrip(".") != self._pinned.hostname.lower().rstrip(".") or port != self._pinned.port:
            raise PortalPolicyError("Resolver request differs from the policy-approved origin")
        parsed = ipaddress.ip_address(self._pinned.address)
        resolved_family = socket.AF_INET6 if parsed.version == 6 else socket.AF_INET
        return [
            {
                "hostname": host,
                "host": self._pinned.address,
                "port": port,
                "family": resolved_family,
                "proto": 0,
                "flags": 0,
            }
        ]

    async def close(self) -> None:
        return None


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urlparse(url)
    port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), port


class CurlCffiBackend(FetchBackend):
    def __init__(self, config: CrawlConfig) -> None:
        super().__init__(config)
        self._session: AsyncSession | None = None
        self._scoped = _ScopePool(lambda session: session.close())
        self._robots_session: AsyncSession | None = None

    async def _get_session(self) -> AsyncSession:
        robots = _for_robots()
        scope = _current_scope()
        if robots:
            session = self._robots_session
        else:
            session = self._session if scope is None else self._scoped.use(scope)
        if session is None:
            session_kwargs: dict[str, object] = {
                "verify": self.config.verify_ssl,
            }
            # When a proxy pool is active the proxy is chosen per request, so
            # don't bind a session-level proxy (ticket 045).
            if self.config.proxy and self._proxy_pool is None:
                session_kwargs["proxy"] = self.config.proxy
                if self.config.proxy_auth:
                    session_kwargs["proxy_auth"] = tuple(self.config.proxy_auth.split(":", 1))
            if self.config.curl_impersonate and self.config.curl_impersonate != "none":
                session_kwargs["impersonate"] = self.config.curl_impersonate
            if robots:
                # robots.txt neither sends nor keeps cookies.
                session_kwargs["discard_cookies"] = True
                session = self._robots_session = AsyncSession(**session_kwargs)
            elif scope is None:
                session = self._session = AsyncSession(**session_kwargs)
            else:
                session = self._scoped.items[scope] = AsyncSession(**session_kwargs)
        return session

    _MAX_REDIRECTS = 30

    async def _open(self, session: AsyncSession, url: str, chain: _RedirectChain) -> tuple[Any, str | None]:
        """Open one hop (no redirect following); return the streamed response and its proxy."""
        headers = _request_headers(self.config, url, chain)
        # Per-request proxy only when a pool is active; otherwise the session's
        # single proxy is already bound in _get_session.
        request_proxy = self._proxy_pool.select(url) if self._proxy_pool is not None else None
        get_kwargs: dict[str, object] = {}
        if request_proxy is not None:
            get_kwargs["proxy"] = request_proxy
        # A configured value wins over one the site set: keep the jar's copy off
        # this request, so the name is sent once.
        jar = getattr(session, "cookies", None)
        if isinstance(jar, Cookies) and not isinstance(jar, _SessionCookies):
            session._cookies = _SessionCookies(jar.jar)
        configured = next((value for name, value in headers.items() if name.lower() == "cookie"), "")
        names = _CONFIGURED_COOKIE_NAMES.set(frozenset(_cookie_names(configured)))
        try:
            response = await session.get(
                url,
                headers=headers,
                timeout=self.config.timeout_seconds,
                allow_redirects=False,
                stream=True,
                **get_kwargs,
            )
        except Exception:
            self._report_proxy(request_proxy, ok=False)
            raise
        finally:
            _CONFIGURED_COOKIE_NAMES.reset(names)
        return response, request_proxy

    async def fetch(self, url: str) -> FetchResponse:
        session = await self._get_session()
        cap = _response_cap(self.config)
        started = time.monotonic()
        # Stream the response so we can record time-to-first-byte (the moment
        # the first body chunk arrives) without relying on curl's
        # STARTTRANSFER_TIME handle lookup, which is version-fragile on the
        # pooled AsyncSession handle (ticket 047). This also lets us honour the
        # byte cap and content-type gate the same way the aiohttp backend does.
        #
        # Redirects are followed here, one hop at a time, because curl_cffi's
        # ``history`` stays empty: following them inside curl lost every hop's
        # status, so a 301 was stored as a 200 (B2). Following by hand also
        # recomputes the auth headers per hop, so credentials stay scoped.
        redirect_chain: list[dict[str, object]] = []
        current_url = url
        chain = _RedirectChain(url)
        for _ in range(self._MAX_REDIRECTS + 1):
            response, request_proxy = await self._open(session, current_url, chain)
            location = (
                ResponseHeaders(getattr(response.headers, "multi_items", response.headers.items)()).get("location")
                if self.config.follow_redirects
                else None
            )
            if response.status_code not in _REDIRECT_STATUSES or not location:
                break
            redirect_chain.append({"url": current_url, "status": response.status_code})
            with contextlib.suppress(Exception):
                await response.aclose()
            self._report_proxy(request_proxy, ok=True)
            current_url = urljoin(current_url, location)
            chain.visit(current_url)
            # As in the pinned aiohttp path, an out-of-scope hop is refused
            # before it is requested (ticket 148).
            if self.config.scope_predicate is not None:
                self.config.scope_predicate.require(current_url, purpose="redirect")
        else:
            from curl_cffi.requests.exceptions import TooManyRedirects

            raise TooManyRedirects(f"Too many redirects while fetching {url!r}")
        try:
            # ``multi_items`` keeps each field line; names are lowercased as ``dict()`` did.
            raw = response.headers
            header_map = ResponseHeaders(
                ((k.lower(), v or "") for k, v in raw.multi_items()) if hasattr(raw, "multi_items") else raw.items()
            )
            ct = header_map.get("Content-Type")
            ttfb: float | None = None
            truncated = False
            chunks: list[bytes] = []
            total = 0
            sniff = _sniffs(ct, cap)
            if sniff:
                cap = _SNIFF_BYTES
            async for chunk in response.aiter_content():
                if ttfb is None:
                    ttfb = time.monotonic() - started
                if not chunk:
                    continue
                remaining = cap - total
                # A sniff that ends exactly at the cap has left nothing behind.
                if len(chunk) > remaining or (len(chunk) == remaining and not sniff):
                    chunks.append(chunk[:remaining])
                    total += remaining
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)
            body = b"".join(chunks)
        except Exception:
            self._report_proxy(request_proxy, ok=False)
            raise
        finally:
            with contextlib.suppress(Exception):
                await response.aclose()
        self._report_proxy(request_proxy, ok=True)
        elapsed = time.monotonic() - started
        return FetchResponse(
            url=str(response.url),
            requested_url=url,
            status=response.status_code,
            headers=header_map,
            body=body,
            text=_decode_body(body, ct),
            ttfb_seconds=ttfb,
            elapsed_seconds=elapsed,
            body_truncated=truncated,
            body_sniffed=sniff and truncated,
            redirect_chain=redirect_chain,
        )

    async def close(self) -> None:
        for session in (self._session, self._robots_session):
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.close()
        self._session = self._robots_session = None
        await self._scoped.close()


def _linux_descendant_pids(root_pid: int) -> set[int]:
    children_path = Path(f"/proc/{root_pid}/task/{root_pid}/children")
    if not children_path.exists():
        return set()

    descendants: set[int] = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        path = Path(f"/proc/{pid}/task/{pid}/children")
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        for part in raw.split():
            if not part.isdigit():
                continue
            child_pid = int(part)
            if child_pid in descendants:
                continue
            descendants.add(child_pid)
            stack.append(child_pid)
    return descendants


def _browser_like_descendants(root_pid: int) -> set[int]:
    matches: set[int] = set()
    for pid in _linux_descendant_pids(root_pid):
        try:
            cmdline = (
                Path(f"/proc/{pid}/cmdline")
                .read_bytes()
                .replace(b"\x00", b" ")
                .decode(
                    "utf-8",
                    errors="ignore",
                )
            )
        except OSError:
            continue
        lowered = cmdline.lower()
        if any(token in lowered for token in ("chromium", "chrome", "playwright")):
            matches.add(pid)
    return matches


@dataclass
class _ContextSlot:
    context: Any = None
    owns: bool = True
    requests: int = 0
    recycle: bool = False
    pages: int = 0


class PlaywrightBackend(FetchBackend):
    """Playwright backend with bounded context reuse and explicit shutdown."""

    def __init__(self, config: CrawlConfig) -> None:
        super().__init__(config)
        self._playwright = None
        self._browser = None
        self._context = None
        self._persistent_context = False
        # True when we connected to an external CDP browser (Obscura or an
        # explicit CDP endpoint) rather than launching Chromium ourselves. CDP
        # servers like Obscura expose a single default BrowserContext and do not
        # fully back additional contexts created via new_context(), so we must
        # reuse contexts()[0] and never close it (see Obscura's Use-with-
        # Playwright guide). _owns_context tracks whether we may close it.
        self._cdp_connected = False
        self._owns_context = True
        self._lock = asyncio.Lock()
        self._context_request_count = 0
        self._context_recycle_requested = False
        self._active_pages = 0
        # A context per run scope. The ``_context*`` fields describe the one last
        # used; ``_load_slot`` and ``_store_slot`` move a scope's in and out.
        self._slots = _ScopePool(self._close_slot)
        self._baseline_browser_pids: set[int] = set()
        self._tracked_browser_pids: set[int] = set()
        self._managed_obscura_proc: asyncio.subprocess.Process | None = None
        self._obscura_stderr: list[str] = []
        # Optional per-navigation measurement hook (audit_render_probes.PageProbe).
        self.page_probe: Any = None

    @staticmethod
    def _timeout_ms(seconds: float) -> int:
        return max(1, int(seconds * 1000))

    async def _scope_browser_headers(self, context: Any, page: Any, url: str) -> None:
        """Add auth and custom headers to *page*'s requests, hop by hop.

        Chromium's own interception is used because it pauses every redirect
        hop while the browser still navigates natively, so the final URL,
        document base and redirect evidence are the real ones. A Playwright
        route sees only the first request of a chain. Does nothing when there
        is neither auth, a configured cookie nor a configured header besides
        User-Agent.
        """
        configured = _without_headers(dict(self.config.request_headers), {"user-agent"})
        # Cookies are written per request as well. A domainless one cannot live
        # in the browser's jar, which would send it again whenever a chain came
        # back; and the site's Set-Cookie would replace one that does.
        configured_cookies = _all_cookies(self.config)
        auth = self.config.auth if self.config.auth and self.config.auth.enabled else None
        if not configured and not auth and not configured_cookies:
            return
        auth_netloc: str = ""
        auth_headers: dict[str, str] = {}
        if auth:
            auth_netloc = (auth.headers_domain or auth.domain or urlparse(url).netloc).lower()
            auth_headers = auth.custom_headers
        own = auth.authorization() if auth else ""

        session = await context.new_cdp_session(page)
        chains: dict[str, tuple[_RedirectChain, dict[str, str]]] = {}
        # The protocol's callbacks do not run in the fetch's context.
        run = _RUN.get()
        policy = self._destination_policy()

        def decide(event: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            request = event["request"]
            target = request["url"]
            previous = event.get("redirectedRequestId")
            entry = chains.get(previous) if previous else None
            if entry:
                entry[0].visit(target)
            else:
                crawled = _origin(target) == _origin(url)
                send = dict(configured) if crawled else {}
                if auth and urlparse(target).netloc.lower() == auth_netloc:
                    _override_headers(send, auth_headers)
                entry = (_RedirectChain(target), send)
            chains[event["requestId"]] = entry
            params: dict[str, Any] = {"requestId": event["requestId"]}
            # The guard's context route never sees a redirect hop; this does.
            if policy is not None and _browser_request_denied(target, policy):
                return "Fetch.failRequest", {**params, "errorReason": "BlockedByClient"}
            chain, send = entry
            cookie_header = _cookie_header(self.config, target, chain)
            if send or cookie_header or own:
                replaced = {name.lower() for name in send} - {"cookie"}
                headers = _without_headers(request["headers"], replaced)
                if own:
                    # Chromium carries an earlier hop's overrides forward.
                    headers = {
                        name: value
                        for name, value in headers.items()
                        if name.lower() != "authorization" or value != own
                    }
                header_cookie = ""
                for name, value in send.items():
                    lowered = name.lower()
                    if lowered == "user-agent":
                        allowed = True
                    elif lowered in _CREDENTIAL_HEADERS:
                        allowed = chain.credentials_allowed
                    else:
                        allowed = chain.custom_allowed
                    if not allowed:
                        continue
                    if lowered == "cookie":
                        header_cookie = value
                    else:
                        _override_headers(headers, {name: value})
                authorization = _authorization(self.config, target, chain)
                if authorization:
                    _override_headers(headers, {"Authorization": authorization})
                # An overridden Cookie replaces the jar's, so keep what Chromium put there.
                jar = next((value for name, value in headers.items() if name.lower() == "cookie"), "")
                merged = _merge_cookie_header(jar, _merge_header_cookie(header_cookie, cookie_header))
                if merged:
                    _override_headers(headers, {"Cookie": merged})
                params["headers"] = [{"name": name, "value": value} for name, value in headers.items()]
            return "Fetch.continueRequest", params

        async def on_paused(event: dict[str, Any]) -> None:
            try:
                with _holding_run(run):
                    command = decide(event)
                await session.send(*command)
            except Exception:
                # A refused command (an invalid header value, say) must not
                # leave the request paused. The request may also be gone
                # already: page closed, or the context route aborted it.
                with contextlib.suppress(Exception):
                    await session.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "Failed"})

        session.on("Fetch.requestPaused", on_paused)
        await session.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})

    def _playwright_proxy_setting(self) -> dict[str, str] | None:
        """Build Playwright's proxy dict (server + optional user/pass) from the
        pool (gateway or list) or the single configured proxy (ticket 073).

        Playwright wants credentials split out, so embedded ``user:pass@`` in a
        pooled URL is parsed into username/password.
        """
        if self._proxy_pool is not None:
            selected = self._proxy_pool.select("")
            if not selected:
                return None
            parsed = urlparse(selected)
            setting: dict[str, str] = {
                "server": f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
            }
            if parsed.username:
                setting["username"] = parsed.username
            if parsed.password:
                setting["password"] = parsed.password
            return setting
        return _playwright_proxy(self.config)

    def _uses_persistent_profile(self) -> bool:
        return bool(self.config.playwright_user_data_dir)

    def _persistent_context_launch_kwargs(self) -> dict[str, object]:
        launch_kwargs = self._context_kwargs()
        launch_kwargs["headless"] = self.config.playwright_headless
        if self.config.playwright_browser_channel:
            launch_kwargs["channel"] = self.config.playwright_browser_channel
        if self.config.playwright_executable_path:
            launch_kwargs["executable_path"] = self.config.playwright_executable_path
        if self.config.playwright_profile_directory:
            launch_kwargs["args"] = [f"--profile-directory={self.config.playwright_profile_directory}"]
        return launch_kwargs

    def _context_kwargs(self) -> dict[str, object]:
        # Only User-Agent is safe to set context-wide: these headers reach every
        # subresource and redirect host. The rest is added per request by
        # _scope_browser_headers. Scoped cookies (ticket 048) go into the cookie
        # jar via context.add_cookies, so Chromium matches domain and path.
        extra_headers = {k: v for k, v in self.config.request_headers.items() if k.lower() == "user-agent"}
        context_kwargs: dict[str, object] = {
            "ignore_https_errors": not self.config.verify_ssl,
            "extra_http_headers": extra_headers,
            "viewport": {
                "width": self.config.playwright_viewport_width,
                "height": self.config.playwright_viewport_height,
            },
        }
        # Without a configured User-Agent the browser keeps its own.
        if self.config.user_agent:
            context_kwargs["user_agent"] = self.config.user_agent
        # Obscura handles its own proxy via the obscura binary's --proxy flag;
        # only apply the generic proxy to plain Playwright contexts (ticket 027).
        if not self.config.obscura_enabled:
            # Proxy is a per-context setting in Playwright. In GATEWAY mode this
            # is fine — the single endpoint goes on the context and the gateway
            # rotates the exit IP server-side per request, so a reused context
            # still gets rotating IPs (ticket 073). In LIST mode rotation is at
            # context granularity (one proxy per context, re-picked on recycle).
            proxy_setting = self._playwright_proxy_setting()
            if proxy_setting is not None:
                context_kwargs["proxy"] = proxy_setting
        if self.page_probe is not None:
            context_kwargs.update(self.page_probe.context_options)
        # Auth and custom headers are applied per request by
        # _scope_browser_headers so they can be scoped (ticket 129).
        return context_kwargs

    def _playwright_cookie_payload(self) -> list[dict[str, object]]:
        """Convert scoped Cookie objects to Playwright add_cookies entries.

        Playwright requires either a ``url`` or an explicit ``domain``+``path``.
        Cookies without a domain (the ``--cookie name=value`` form) are skipped
        here; ``_scope_browser_headers`` adds them to requests to the crawled
        origin, and lets every configured value win over the jar's.
        """
        payload: list[dict[str, object]] = []
        for cookie in self.config.scoped_cookies:
            if not cookie.domain:
                continue
            payload.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path or "/",
                    "secure": cookie.secure,
                    "httpOnly": cookie.httponly,
                }
            )
        return payload

    def _destination_policy(self) -> DestinationPolicy | None:
        """Return the built-in guard for this browser run, or None when off."""
        if self.config.portal_connection_policy is not None or self.config.destination_guard == "off":
            return None
        return DestinationPolicy(
            allow_private_network=self.config.allow_private_network,
            allow_networks=tuple(ip_network(cidr, strict=False) for cidr in self.config.allow_network_cidrs),
        )

    async def _install_destination_route_locked(self) -> None:
        """Reject disallowed browser URLs before Chromium dispatches them.

        This is URL interception, not connection pinning: Chromium resolves DNS
        inside its own process, so a hostname that passes here can still resolve
        to a denied address. Ticket 149 requires that distinction be reported
        rather than presented as rebinding safety, so the capability object
        keeps browser paths false and records the interception separately.

        It still blocks the cases that matter most in practice -- a literal
        metadata or loopback URL, and any non-HTTP scheme -- across navigation
        and every subresource.
        """
        assert self._context is not None
        policy = self._destination_policy()
        if policy is None:
            return

        async def _guard(route: object, request: object) -> None:
            if _browser_request_denied(str(getattr(request, "url", "")), policy):
                with contextlib.suppress(Exception):
                    await route.abort("blockedbyclient")  # type: ignore[attr-defined]
                return
            with contextlib.suppress(Exception):
                await route.continue_()  # type: ignore[attr-defined]

        with contextlib.suppress(Exception):
            await self._context.route("**/*", _guard)

    async def _initialize_context_locked(self) -> None:
        assert self._context is not None
        self._context_request_count = 0
        self._context_recycle_requested = False
        await self._install_destination_route_locked()
        cookie_payload = self._playwright_cookie_payload()
        if cookie_payload:
            with contextlib.suppress(Exception):
                await self._context.add_cookies(cookie_payload)
        if self.config.collect_web_vitals:
            # Inject before any page script so the observers capture from load
            # (ticket 046). Suppressed: a CDP browser may reject init scripts.
            with contextlib.suppress(Exception):
                await self._context.add_init_script(_WEB_VITALS_SHIM)

    async def _create_context_locked(self) -> None:
        assert self._browser is not None
        if self._cdp_connected:
            # Reuse the CDP server's default context rather than allocating a new
            # one. Obscura's docs prescribe `browser.contexts()[0] || newContext()`;
            # calling new_context() against Obscura yields a context whose pages
            # never navigate, which surfaces as "0 crawled" / connect wedges.
            ours = [slot.context for slot in self._slots.items.values() if slot.owns]
            existing = [context for context in self._browser.contexts if context not in ours]
            if existing:
                self._context = existing[0]
                self._owns_context = False
            else:
                self._context = await self._browser.new_context(**self._context_kwargs())
                self._owns_context = True
        else:
            self._context = await self._browser.new_context(**self._context_kwargs())
            self._owns_context = True
        await self._initialize_context_locked()

    async def _read_web_vitals(self, page) -> tuple[float | None, float | None, float | None]:
        """Read accumulated lab CWV from the injected shim (ticket 046)."""
        try:
            data = await page.evaluate("() => window.__cwv || null")
        except Exception:
            return None, None, None
        if not isinstance(data, dict):
            return None, None, None
        lcp = data.get("lcp")
        cls = data.get("cls")
        inp = data.get("inp")
        return (
            float(lcp) if isinstance(lcp, (int, float)) else None,
            float(cls) if isinstance(cls, (int, float)) else None,
            float(inp) if isinstance(inp, (int, float)) else None,
        )

    def _shares_one_context(self) -> bool:
        """A persistent profile or borrowed context is the operator's own, used by every run."""
        return self._persistent_context or (self._cdp_connected and not self._owns_context)

    def _load_slot(self, slot: _ContextSlot) -> None:
        self._context, self._owns_context = slot.context, slot.owns
        self._context_request_count, self._context_recycle_requested = slot.requests, slot.recycle

    def _store_slot(self, slot: _ContextSlot) -> None:
        slot.context, slot.owns = self._context, self._owns_context
        slot.requests, slot.recycle = self._context_request_count, self._context_recycle_requested

    async def _slot_locked(self) -> _ContextSlot:
        """The current run's context, created if it has none."""
        shared = self._shares_one_context()
        scope = None if shared else _current_scope()
        slot = self._slots.use(scope)
        if slot is None:
            slot = _ContextSlot()
            # The context made at startup goes to whoever asks first.
            if self._slots.items or (self._context is None and self._browser is not None):
                self._context, self._context_request_count, self._context_recycle_requested = None, 0, False
                await self._create_context_locked()
            self._store_slot(slot)
            self._slots.items[scope] = slot
        return slot

    async def _recycle_slot_locked(self, slot: _ContextSlot) -> None:
        self._load_slot(slot)
        try:
            await self._recycle_context_locked()
        finally:
            self._store_slot(slot)

    async def _close_slot(self, slot: _ContextSlot) -> None:
        if slot.owns and slot.context is not None:
            await slot.context.close()

    async def _recycle_context_locked(self) -> None:
        # A borrowed CDP context (an operator's own Chrome, or Obscura's default
        # context) is the same object before and after a "recycle", so recycling
        # would only stack another guard route, cookie set and init script onto
        # it. Treat it like a persistent profile: reset the counters, keep it.
        if self._shares_one_context():
            self._context_request_count = 0
            self._context_recycle_requested = False
            return
        old_context = self._context
        owned = self._owns_context
        self._context = None
        self._context_request_count = 0
        self._context_recycle_requested = False
        # Never close a context we borrowed from a CDP server (Obscura's single
        # default context) — closing it would tear down the only context the
        # server has. Only close contexts we created ourselves.
        if old_context is not None and owned:
            with contextlib.suppress(Exception):
                await old_context.close()
        if self._browser is not None:
            await self._create_context_locked()

    def _obscura_cdp_endpoint(self) -> str:
        return f"http://{self.config.obscura_host}:{self.config.obscura_port}"

    async def _start_managed_obscura(self) -> None:
        """Spawn obscura serve and wait for CDP readiness."""
        assert self._playwright is not None
        argv = [
            self.config.obscura_binary,
            "serve",
            "--port",
            str(self.config.obscura_port),
            "--workers",
            str(self.config.obscura_workers),
        ]
        # Prefer the explicit obscura_proxy; otherwise fall back to the general
        # proxy pool/gateway so `--proxy <gateway>` works with --obscura too
        # (ticket 073). Gateway rotates the IP server-side per request.
        obscura_proxy = self.config.obscura_proxy
        if not obscura_proxy and self._proxy_pool is not None:
            obscura_proxy = self._proxy_pool.select("") or ""
        if obscura_proxy:
            argv.extend(["--proxy", obscura_proxy])
        effective_stealth = self.config.obscura_stealth
        if effective_stealth is None and not self.config.analytics_detection:
            effective_stealth = True
        if effective_stealth:
            argv.append("--stealth")

        self._managed_obscura_proc = await asyncio.create_subprocess_exec(
            *argv,
            stderr=asyncio.subprocess.PIPE,
        )

        deadline = asyncio.get_running_loop().time() + 10.0
        last_err = ""
        while asyncio.get_running_loop().time() < deadline:
            try:
                browser = await self._playwright.chromium.connect_over_cdp(self._obscura_cdp_endpoint())
                await browser.close()
                return
            except Exception as exc:
                last_err = str(exc)
                # Collect any stderr for diagnostics
                if self._managed_obscura_proc.stderr is not None and self._managed_obscura_proc.returncode is None:
                    with contextlib.suppress(Exception):
                        data = await asyncio.wait_for(self._managed_obscura_proc.stderr.read(4096), timeout=0.2)
                        if data:
                            self._obscura_stderr.append(data.decode("utf-8", errors="replace"))
                await asyncio.sleep(0.3)

        # Startup failed — terminate subprocess and raise
        await self._terminate_managed_obscura()
        stderr_snippet = "".join(self._obscura_stderr)[-800:]
        raise RuntimeError(
            f"Managed Obscura failed to start within 10s: {' '.join(argv)}\n"
            f"Last error: {last_err}\n"
            f"Stderr snippet: {stderr_snippet or '(none captured)'}"
        )

    async def _terminate_managed_obscura(self) -> None:
        proc = self._managed_obscura_proc
        if proc is None:
            return
        if proc.returncode is not None:
            self._managed_obscura_proc = None
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass
        finally:
            self._managed_obscura_proc = None

    async def _ensure_started(self) -> None:
        if self._browser is not None or self._context is not None:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("playwright backend requested but playwright is not installed") from exc
        self._baseline_browser_pids = _browser_like_descendants(os.getpid())
        self._playwright = await async_playwright().start()
        try:
            if self.config.obscura_enabled:
                if self.config.obscura_managed:
                    await self._start_managed_obscura()
                self._browser = await self._playwright.chromium.connect_over_cdp(self._obscura_cdp_endpoint())
                self._cdp_connected = True
                self._persistent_context = False
                self._tracked_browser_pids = set()
            elif self.config.playwright_cdp_endpoint:
                self._browser = await self._playwright.chromium.connect_over_cdp(self.config.playwright_cdp_endpoint)
                self._cdp_connected = True
                self._persistent_context = False
                self._tracked_browser_pids = set()
            elif self._uses_persistent_profile():
                self._context = await self._playwright.chromium.launch_persistent_context(
                    self.config.playwright_user_data_dir,
                    **self._persistent_context_launch_kwargs(),
                )
                self._browser = None
                self._cdp_connected = False
                self._persistent_context = True
                self._owns_context = True
                self._tracked_browser_pids = _browser_like_descendants(os.getpid()) - self._baseline_browser_pids
                await self._initialize_context_locked()
            else:
                launch_kwargs: dict[str, object] = {"headless": self.config.playwright_headless}
                if self.config.playwright_browser_channel:
                    launch_kwargs["channel"] = self.config.playwright_browser_channel
                if self.config.playwright_executable_path:
                    launch_kwargs["executable_path"] = self.config.playwright_executable_path
                if self.page_probe is not None:
                    launch_kwargs["args"] = list(self.page_probe.launch_args)
                self._browser = await self._playwright.chromium.launch(**launch_kwargs)
                self._cdp_connected = False
                self._persistent_context = False
                self._tracked_browser_pids = _browser_like_descendants(os.getpid()) - self._baseline_browser_pids
            if not self._persistent_context:
                await self._create_context_locked()
        except Exception:
            if self._context is not None:
                with contextlib.suppress(Exception):
                    await self._context.close()
                self._context = None
            if self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close()
                self._browser = None
            if self._playwright is not None:
                with contextlib.suppress(Exception):
                    await self._playwright.stop()
                self._playwright = None
            await self._terminate_managed_obscura()
            self._tracked_browser_pids.clear()
            self._baseline_browser_pids.clear()
            self._persistent_context = False
            raise

    async def fetch(self, url: str) -> FetchResponse:
        async with self._lock:
            await self._ensure_started()
            slot = await self._slot_locked()
            if slot.recycle and slot.pages == 0:
                await self._recycle_slot_locked(slot)
            context = slot.context
            assert context is not None
            slot.pages += 1
            slot.requests += 1
            self._active_pages += 1
            if (
                not self._persistent_context
                and self.config.max_requests_per_context > 0
                and slot.requests >= self.config.max_requests_per_context
            ):
                slot.recycle = True
            self._load_slot(slot)

        page = None
        try:
            page = await context.new_page()
            if self.page_probe is not None:
                await self.page_probe.attach(page)
            observed: dict[tuple[str, str, str], BrowserRequestObservation] = {}
            request_keys: dict[int, tuple[str, str, str]] = {}
            if self.config.discover_render_urls:

                def _on_request(request) -> None:
                    normalized = _normalise_http_url(request.url)
                    if normalized is None:
                        return
                    key = (normalized, str(request.method).upper(), str(request.resource_type))
                    request_keys[id(request)] = key
                    prior = observed.get(key)
                    if prior is not None:
                        prior.occurrence_count += 1
                        prior.outcome = "issued"
                        return
                    if len(observed) >= self.config.max_render_requests_per_page:
                        return
                    observed[key] = BrowserRequestObservation(
                        url=normalized,
                        method=key[1],
                        resource_type=key[2],
                    )

                def _on_response(browser_response) -> None:
                    key = request_keys.get(id(browser_response.request))
                    if key is None or key not in observed:
                        return
                    observed[key].status = int(browser_response.status)
                    observed[key].content_type = browser_response.headers.get("content-type")
                    observed[key].outcome = "response"

                def _on_request_finished(request) -> None:
                    key = request_keys.get(id(request))
                    if key is not None and key in observed:
                        observed[key].outcome = "finished"

                def _on_request_failed(request) -> None:
                    key = request_keys.get(id(request))
                    if key is not None and key in observed:
                        observed[key].outcome = "failed"
                        failure = request.failure
                        observed[key].failure = str(failure) if failure else None

                page.on("request", _on_request)
                page.on("response", _on_response)
                page.on("requestfinished", _on_request_finished)
                page.on("requestfailed", _on_request_failed)

            # A probe re-navigates for each redirect hop; scope stays with its first URL.
            first_url = (self.page_probe.first_url if self.page_probe is not None else None) or url
            await self._scope_browser_headers(context, page, first_url)

            # Per-domain User-Agent override (ticket 080). The context carries the
            # default UA; a per-page extra header swaps the sent User-Agent for
            # this domain without recycling the shared context.
            if self.config.ua_map:
                # Every request of the page carries these, third parties
                # included, so a host-scoped --header value is left to
                # _scope_browser_headers.
                user_agent = self.config.unscoped_user_agent(url)
                if user_agent:
                    await page.set_extra_http_headers({"User-Agent": user_agent})
            timeout_ms = self._timeout_ms(self.config.timeout_seconds)
            page.set_default_timeout(timeout_ms)
            page.set_default_navigation_timeout(timeout_ms)
            started = time.monotonic()
            response = await asyncio.wait_for(
                page.goto(
                    url,
                    timeout=timeout_ms,
                    wait_until="domcontentloaded",
                ),
                timeout=self.config.timeout_seconds + 1.0,
            )
            ttfb = time.monotonic() - started
            render_settled = True
            if self.config.playwright_network_idle_timeout_seconds > 0:
                try:
                    await asyncio.wait_for(
                        page.wait_for_load_state(
                            "networkidle",
                            timeout=self._timeout_ms(self.config.playwright_network_idle_timeout_seconds),
                        ),
                        timeout=self.config.playwright_network_idle_timeout_seconds + 1.0,
                    )
                except Exception:
                    render_settled = False
            # Ticket 031: wait for a specific selector on SPAs that hydrate
            # content asynchronously. Times out gracefully (suppressed) so a
            # missing selector degrades to "snapshot what we have" rather than
            # failing the fetch.
            selector = self.config.playwright_wait_for_selector
            if selector:
                sel_timeout = self.config.playwright_wait_for_selector_timeout_seconds
                try:
                    await asyncio.wait_for(
                        page.wait_for_selector(selector, timeout=self._timeout_ms(sel_timeout)),
                        timeout=sel_timeout + 1.0,
                    )
                except Exception:
                    render_settled = False
            if self.page_probe is not None:
                await self.page_probe.collect(page)
            html = await asyncio.wait_for(page.content(), timeout=self.config.timeout_seconds + 1.0)
            raw_text = None
            raw_text_truncated = False
            if (self.config.discover_render_urls or self.config.capture_render_baseline) and response is not None:
                with contextlib.suppress(Exception):
                    raw_body = await asyncio.wait_for(
                        response.body(),
                        timeout=self.config.timeout_seconds + 1.0,
                    )
                    raw_text_truncated = len(raw_body) > self.config.max_response_bytes
                    raw_text = _decode_body(
                        raw_body[: self.config.max_response_bytes],
                        response.headers.get("content-type"),
                    )
            lcp_ms = cls = inp_ms = None
            if self.config.collect_web_vitals:
                lcp_ms, cls, inp_ms = await self._read_web_vitals(page)
            render_link_observations: list[dict[str, object]] = []
            render_link_capture: dict[str, object] | None = None
            if self.config.capture_render_link_states:
                before_links, before_total = await _capture_render_link_snapshot(page)
                viewport_height = max(1, self.config.playwright_viewport_height)
                scroll_height = int(
                    await page.evaluate("() => document.documentElement.scrollHeight") or viewport_height
                )
                scroll_steps = 0
                last_scroll_y = 0
                for step in range(1, _RENDER_LINK_SCROLL_STEPS + 1):
                    target_y = min(step * viewport_height, max(0, scroll_height - viewport_height))
                    if target_y <= last_scroll_y:
                        break
                    await page.evaluate("y => window.scrollTo(0, y)", target_y)
                    await page.wait_for_timeout(_RENDER_LINK_SCROLL_SETTLE_MS)
                    scroll_steps += 1
                    last_scroll_y = target_y
                    scroll_height = int(
                        await page.evaluate("() => document.documentElement.scrollHeight") or scroll_height
                    )
                after_links, after_total = await _capture_render_link_snapshot(page)
                before_signatures = {
                    (str(item.get("href") or ""), str(item.get("anchor_text") or ""), str(item.get("dom_path") or ""))
                    for item in before_links
                }
                for item in before_links:
                    render_link_observations.append({"capture_phase": "pre_interaction", **item})
                newly_revealed_count = 0
                for item in after_links:
                    signature = (
                        str(item.get("href") or ""),
                        str(item.get("anchor_text") or ""),
                        str(item.get("dom_path") or ""),
                    )
                    reveal_state = "present_before_scroll" if signature in before_signatures else "scroll_revealed"
                    newly_revealed_count += reveal_state == "scroll_revealed"
                    render_link_observations.append(
                        {"capture_phase": "after_bounded_scroll", "reveal_state": reveal_state, **item}
                    )
                reached_document_end = last_scroll_y + viewport_height >= scroll_height
                render_link_capture = {
                    "state": "complete"
                    if render_settled
                    and before_total <= _RENDER_LINK_SNAPSHOT_LIMIT
                    and after_total <= _RENDER_LINK_SNAPSHOT_LIMIT
                    and reached_document_end
                    else "partial",
                    "render_settled": render_settled,
                    "pre_interaction_link_count": before_total,
                    "after_scroll_link_count": after_total,
                    "scroll_revealed_link_count": newly_revealed_count,
                    "scroll_steps": scroll_steps,
                    "scroll_step_limit": _RENDER_LINK_SCROLL_STEPS,
                    "snapshot_link_limit": _RENDER_LINK_SNAPSHOT_LIMIT,
                    "snapshot_truncated": before_total > _RENDER_LINK_SNAPSHOT_LIMIT
                    or after_total > _RENDER_LINK_SNAPSHOT_LIMIT,
                    "reached_document_end": reached_document_end,
                    "controls_activated": False,
                }
                await page.evaluate("() => window.scrollTo(0, 0)")
            render_image_observations: list[dict[str, object]] = []
            render_image_capture: dict[str, object] | None = None
            if self.config.capture_render_image_layout:
                render_image_observations, render_image_capture = await _capture_render_image_layout(page)
                if not render_settled and render_image_capture.get("state") == "complete":
                    render_image_capture["state"] = "partial"
                    render_image_capture["reason"] = "render_not_settled"
            elapsed = time.monotonic() - started
            header_map = await _playwright_response_headers(response) if response else {}
            body = html.encode("utf-8")[: self.config.max_response_bytes]
            redirect_chain = await _playwright_redirect_chain(response)
            return FetchResponse(
                url=page.url,
                requested_url=url,
                status=response.status if response else 0,
                headers=header_map,
                body=body,
                text=html,
                ttfb_seconds=ttfb,
                elapsed_seconds=elapsed,
                lcp_ms=lcp_ms,
                cls=cls,
                inp_ms=inp_ms,
                redirect_chain=redirect_chain,
                raw_text=raw_text,
                raw_text_truncated=raw_text_truncated,
                observed_requests=list(observed.values()),
                render_settled=render_settled,
                render_link_observations=render_link_observations,
                render_link_capture=render_link_capture,
                render_image_observations=render_image_observations,
                render_image_capture=render_image_capture,
            )
        finally:
            if page is not None:
                with contextlib.suppress(Exception):
                    await page.close()
            async with self._lock:
                self._active_pages = max(0, self._active_pages - 1)
                slot.pages -= 1
                if slot.recycle and slot.pages == 0:
                    await self._recycle_slot_locked(slot)

    async def _kill_tracked_browser_processes(self) -> None:
        candidate_pids = set(self._tracked_browser_pids)
        if self._baseline_browser_pids:
            candidate_pids |= _browser_like_descendants(os.getpid()) - self._baseline_browser_pids
        if not candidate_pids:
            return

        signals = [signal.SIGTERM]
        if hasattr(signal, "SIGKILL"):
            signals.append(signal.SIGKILL)

        for sig in signals:
            survivors: set[int] = set()
            for pid in sorted(candidate_pids):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    survivors.add(pid)
                else:
                    survivors.add(pid)
            if not survivors:
                break
            await asyncio.sleep(0.2)
            candidate_pids = {pid for pid in survivors if Path(f"/proc/{pid}").exists()}

    async def close(self) -> None:
        try:
            await self._slots.close()
            if self._context:
                # Don't close a context borrowed from a CDP server (Obscura's
                # single default context); just drop our reference. browser.close()
                # below detaches the CDP connection and leaves the server intact.
                if self._owns_context:
                    with contextlib.suppress(Exception):
                        await self._context.close()
                self._context = None
            if self._browser:
                with contextlib.suppress(Exception):
                    await self._browser.close()
                self._browser = None
            if self._playwright:
                with contextlib.suppress(Exception):
                    await self._playwright.stop()
                self._playwright = None
        finally:
            await self._terminate_managed_obscura()
            await self._kill_tracked_browser_processes()
            self._tracked_browser_pids.clear()
            self._baseline_browser_pids.clear()
            self._context_request_count = 0
            self._context_recycle_requested = False
            self._active_pages = 0
            self._persistent_context = False
            self._obscura_stderr.clear()


# Eval expression run on the rendered page to return the final URL and full
# serialized DOM in one JSON payload, so a single `obscura fetch` yields both.
_OBSCURA_FETCH_EVAL = "JSON.stringify({u:location.href,h:document.documentElement.outerHTML})"
# URL suffixes / markers that should be fetched as the raw HTTP body (sitemaps,
# feeds, plain text) rather than a rendered DOM. `obscura fetch --dump original`
# streams the verbatim response body, which is what the sitemap parser expects.
_OBSCURA_RAW_SUFFIXES = (".xml", ".xml.gz", ".gz", ".txt", ".rss", ".atom")


class ObscuraFetchBackend(FetchBackend):
    """Fetch via Obscura's one-shot ``obscura fetch`` subprocess (no CDP).

    Each request spawns the ``obscura`` binary, which renders the page in a
    stealth browser and prints the result. This trades per-request process
    spawn cost for robustness: it sidesteps the persistent CDP session
    (``connect_over_cdp``/``page.goto``) that can hang indefinitely in some
    sandboxes. Honours ``obscura_stealth`` and ``obscura_proxy``.
    """

    def __init__(self, config: CrawlConfig) -> None:
        super().__init__(config)
        self._binary = config.obscura_binary or "obscura"
        # Stealth defaults on for resilience unless explicitly disabled.
        self._stealth = config.obscura_stealth is not False

    def _is_raw_url(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        if any(path.endswith(suffix) for suffix in _OBSCURA_RAW_SUFFIXES):
            return True
        return "sitemap" in path

    def _build_argv(self, url: str, *, raw: bool) -> list[str]:
        argv = [self._binary, "fetch"]
        if self._stealth:
            argv.append("--stealth")
        if self.config.obscura_proxy:
            argv.extend(["--proxy", self.config.obscura_proxy])
        elif self._proxy_pool is not None:
            proxy = self._proxy_pool.select(url)
            if proxy:
                argv.extend(["--proxy", proxy])
        ua = next((v for k, v in _request_headers(self.config, url).items() if k.lower() == "user-agent"), "")
        if ua:
            argv.extend(["--user-agent", ua])
        # Per-fetch timeout (whole-page) — keep below our own wait_for budget.
        argv.extend(["--timeout", str(max(5, int(self.config.timeout_seconds)))])
        if raw:
            argv.extend(["--dump", "original", url])
        else:
            argv.extend(["--eval", _OBSCURA_FETCH_EVAL, url])
        return argv

    async def fetch(self, url: str) -> FetchResponse:
        raw = self._is_raw_url(url)
        argv = self._build_argv(url, raw=raw)
        started = time.monotonic()
        # Hard cap so a stuck subprocess can't wedge the crawl. The binary also
        # has its own --timeout; this is a belt-and-braces parent-side bound.
        deadline = self.config.timeout_seconds + 15.0
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=deadline)
        except asyncio.TimeoutError:
            if proc is not None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            return self._error_response(url, started, "obscura fetch timed out")
        except Exception as exc:  # noqa: BLE001 - surface as a status-0 fetch
            return self._error_response(url, started, f"{type(exc).__name__}: {exc}")

        elapsed = time.monotonic() - started
        if proc.returncode != 0 or not stdout:
            detail = (stderr or b"").decode("utf-8", "replace")[:200]
            return self._error_response(url, started, f"exit {proc.returncode}: {detail}")

        cap = self.config.max_response_bytes
        if raw:
            body = stdout[:cap]
            final_url = url
            content_type = (
                "application/xml"
                if url.lower().rstrip("/").endswith((".xml", ".gz", ".rss", ".atom"))
                else "text/plain"
            )
            text = _decode_body(body, content_type)
        else:
            try:
                payload = json.loads(stdout.decode("utf-8", "replace"))
                html = payload.get("h") or ""
                final_url = payload.get("u") or url
            except (ValueError, AttributeError):
                # Fall back to treating stdout as raw HTML if eval JSON parsing fails.
                html = stdout.decode("utf-8", "replace")
                final_url = url
            text = html[:cap]
            body = text.encode("utf-8")
            content_type = "text/html; charset=utf-8"

        return FetchResponse(
            url=final_url,
            requested_url=url,
            status=200,
            headers={"content-type": content_type},
            body=body,
            text=text,
            ttfb_seconds=elapsed,
            elapsed_seconds=elapsed,
            body_truncated=len(body) >= cap,
        )

    @staticmethod
    def _error_response(url: str, started: float, _detail: str) -> FetchResponse:
        elapsed = time.monotonic() - started
        return FetchResponse(
            url=url,
            requested_url=url,
            status=0,
            headers={},
            body=b"",
            text="",
            ttfb_seconds=elapsed,
            elapsed_seconds=elapsed,
        )


def build_backend(config: CrawlConfig) -> FetchBackend:
    if config.obscura_enabled and config.obscura_fetch_subprocess:
        return ObscuraFetchBackend(config)
    if config.backend == "aiohttp":
        return AiohttpBackend(config)
    if config.backend == "curl_cffi":
        return CurlCffiBackend(config)
    if config.backend == "playwright":
        return PlaywrightBackend(config)
    raise ValueError(f"Unsupported backend: {config.backend}")


class RateLimiter:
    def __init__(self, min_interval_seconds: float) -> None:
        self.min_interval_seconds = min_interval_seconds
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def wait(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            wait_for = self.min_interval_seconds - (now - self._last_request_at)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
                now = loop.time()
            self._last_request_at = now
