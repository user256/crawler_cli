"""Browser producers for ``render-trace`` and ``mobile-render`` (ticket 409).

Pages are fetched with ``CrawlEngine.crawl`` on the Playwright backend, so
robots rules, scope, the destination guard, the rate limiter and challenge
detection apply. A :class:`PageProbe` attached to the backend takes the
measurements inside the same navigation.

Only a settled 2xx render is measured. A challenge, block, refusal, error,
settle timeout or missing browser leaves the record with its ``state`` and no
measurements, which the answerers count as untested.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urljoin, urlsplit

from .audit_observations import collection
from .audit_probes import (
    MAX_REDIRECT_HOPS,
    REFUSED_STATES,
    ProbeInputError,
    _population,
    _REDIRECTS,
    _unread,
    probe_url,
)
from .hashing import main_content_text
from .redaction import redact_url_without_digest
from .technical_audit_observed_answers import _path_family, _template_name

MAX_RENDER_PAGES = 50
MOBILE_VIEWPORT = (390, 844)
_MAX_LISTED_URLS = 20
# A popup is a second top-level page that no check or measurement covers.
_NO_POPUPS_SCRIPT = "window.open = () => null;"

_LCP_SCRIPT = """
(() => {
  window.__auditLcp = null;
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) window.__auditLcp = {element: entry.element, url: entry.url};
    }).observe({type: 'largest-contentful-paint', buffered: true});
  } catch (e) {}
})();
"""

_TRACE_SCRIPT = """
() => {
  const absolute = (value) => { try { return new URL(value, document.baseURI).href; } catch (e) { return null; } };
  const images = Array.from(document.images);
  const blocking = [
    ...Array.from(document.querySelectorAll('head link[rel~="stylesheet"]'))
      .filter((n) => !n.disabled && (!n.media || window.matchMedia(n.media).matches)).map((n) => n.href),
    ...Array.from(document.querySelectorAll('head script[src]'))
      .filter((n) => !n.async && !n.defer && n.type !== 'module').map((n) => n.src),
  ];
  let lcp = null;
  const entry = window.__auditLcp;
  if (entry && entry.element) {
    const node = entry.element;
    const url = entry.url ? absolute(entry.url) : null;
    lcp = {
      type: url ? 'image' : 'text', src: url, loading: node.getAttribute('loading'),
      fetchpriority: node.getAttribute('fetchpriority'), width: node.getAttribute('width'),
      height: node.getAttribute('height'),
      is_background: Boolean(url) && !['IMG', 'VIDEO', 'IMAGE'].includes(node.tagName.toUpperCase()),
    };
  }
  return {
    images_total: images.length,
    images_missing_dimensions: images.filter((n) => !(n.getAttribute('width') && n.getAttribute('height'))).length,
    blocking_urls: blocking,
    preconnect_urls: Array.from(document.querySelectorAll('link[rel~="preconnect"]')).map((n) => n.href),
    lcp_element: lcp,
  };
}
"""

# Share of a 20x20 viewport grid whose topmost element sits in a fixed or sticky
# layer that does not wrap the page's main content.
_OVERLAY_SCRIPT = """
() => {
  const columns = 20, rows = 20;
  const hits = new Map();
  for (let x = 0; x < columns; x++) {
    for (let y = 0; y < rows; y++) {
      let node = document.elementFromPoint((x + 0.5) * innerWidth / columns, (y + 0.5) * innerHeight / rows);
      let layer = null;
      for (; node && node !== document.body && node !== document.documentElement; node = node.parentElement) {
        const position = getComputedStyle(node).position;
        if (position === 'fixed' || position === 'sticky') layer = node;
      }
      if (layer && !layer.querySelector('main, [role="main"], article')) {
        hits.set(layer, (hits.get(layer) || 0) + 1);
      }
    }
  }
  let total = 0, largest = null;
  for (const [node, count] of hits) {
    total += count;
    if (!largest || count > hits.get(largest)) largest = node;
  }
  let kind = null;
  if (largest) {
    const text = (largest.id + ' ' + largest.className + ' ' + largest.textContent).toLowerCase();
    if (/cookie|consent/.test(text)) kind = 'cookie-consent';
    else if (/\\b(18|21)\\s*\\+|over (18|21)|your age|age verif|age-?gate/.test(text)) kind = 'age-gate';
    else kind = 'fixed overlay';
  }
  return {overlay_viewport_share: Math.round(total / (columns * rows) * 1000) / 1000, overlay_kind: kind};
}
"""


def _origin(url: str) -> str | None:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme in {"http", "https"} else None


class PageProbe:
    """Measurements taken on the Playwright page during one navigation.

    ``PlaywrightBackend.page_probe`` calls :meth:`attach` before navigating and
    :meth:`collect` once the page has settled. Pages are rendered one at a time.

    One navigation is allowed to leave the browser per render: the URL the
    engine admitted. A server, meta-refresh or script redirect is held back and
    reported in ``next_url``, so the caller checks it before it is requested.
    """

    def __init__(self, *, mobile: bool) -> None:
        self.mobile = mobile
        # A service worker would answer navigations without passing the route handler.
        self.context_options: dict[str, object] = {"service_workers": "block"}
        if mobile:
            self.context_options.update(is_mobile=True, has_touch=True)
        self._page: Any = None
        self.data: dict[str, Any] | None = None
        self._api_requests = 0
        self._uncacheable: dict[str, None] = {}
        self._fonts: list[str] = []

    def reset(self) -> None:
        self.data = None
        self.next_url: str | None = None
        self.refused_navigation: str | None = None
        self._navigated = False
        self._api_requests = 0
        self._uncacheable = {}
        self._fonts = []

    async def attach(self, page: Any) -> None:
        self.reset()
        self._page = page
        # Context level, so a popup's first request is seen as well.
        await page.context.unroute("**/*", self.route)
        await page.context.route("**/*", self.route)
        await page.add_init_script(_NO_POPUPS_SCRIPT)
        if self.mobile:
            return
        await page.add_init_script(_LCP_SCRIPT)
        page.on("request", self.on_request)
        page.on("response", self.on_response)

    async def route(self, route: Any, request: Any) -> None:
        """Hold every top-level navigation except the admitted first one."""
        if not request.is_navigation_request():
            await route.fallback()
            return
        try:
            frame = request.frame
            popup = frame.page != self._page
        except Exception:
            frame, popup = None, True
        if not popup and frame.parent_frame is not None:
            await route.fallback()
            return
        # 204 leaves the current document in place.
        if popup:
            await route.fulfill(status=204)
        elif request.method != "GET":
            self.refused_navigation = f"{request.method} navigation"
            await route.fulfill(status=204)
        elif self._navigated:
            self.next_url = self.next_url or str(request.url)
            await route.fulfill(status=204)
        else:
            self._navigated = True
            try:
                response = await route.fetch(max_redirects=0)
            except Exception:
                await route.abort("failed")
                return
            location = response.headers.get("location")
            if response.status in _REDIRECTS and location:
                # The browser would follow a 3xx without calling this handler again.
                self.next_url = urljoin(str(request.url), location)
                await route.fulfill(status=200, content_type="text/html", body="<!doctype html>")
            else:
                await route.fulfill(response=response)

    def on_request(self, request: Any) -> None:
        if request.resource_type in {"xhr", "fetch"}:
            self._api_requests += 1
        elif request.resource_type == "font":
            self._fonts.append(str(request.url))

    def on_response(self, response: Any) -> None:
        if response.request.resource_type not in {"xhr", "fetch"}:
            return
        control = str(response.headers.get("cache-control", "")).lower()
        if "no-store" in control or "private" in control:
            self._uncacheable[redact_url_without_digest(str(response.url))] = None

    async def collect(self, page: Any) -> None:
        try:
            if self.mobile:
                self.data = dict(await page.evaluate(_OVERLAY_SCRIPT))
                return
            measured = dict(await page.evaluate(_TRACE_SCRIPT))
        except Exception:
            self.data = None
            return
        element = measured.pop("lcp_element", None)
        critical = [*measured.pop("blocking_urls", []), *self._fonts]
        if element:
            if element.get("src"):
                critical.append(element["src"])
                element["src"] = redact_url_without_digest(element["src"])
            measured["lcp_element"] = element
        measured["critical_origins"] = list(dict.fromkeys(filter(None, map(_origin, critical))))
        measured["preconnect_origins"] = list(
            dict.fromkeys(filter(None, map(_origin, measured.pop("preconnect_urls", []))))
        )
        measured["api_request_count"] = self._api_requests
        measured["uncacheable_api_urls"] = list(self._uncacheable)[:_MAX_LISTED_URLS]
        self.data = measured


def select_render_pages(
    page_rows: Sequence[Mapping[str, object]],
    profile: Mapping[str, object] | None,
    *,
    per_template: int = 3,
    max_pages: int = 10,
) -> tuple[list[tuple[str, str]], int]:
    """Pick saved 200 HTML pages, round-robin by template.

    Returns ``([(url, template)], eligible_count)``; the template is empty when
    neither the crawl nor the site profile names one.
    """
    if per_template < 1 or not 1 <= max_pages <= MAX_RENDER_PAGES:
        raise ProbeInputError(f"render limits: per template at least 1, pages 1-{MAX_RENDER_PAGES}")
    groups: dict[str, list[tuple[str, str]]] = {}
    eligible = 0
    for row in sorted(page_rows, key=lambda item: str(item.get("url") or "")):
        url = str(row.get("url") or "")
        if row.get("kind") != "html" or row.get("final_status_code") != 200 or _origin(url) is None:
            continue
        eligible += 1
        template = str(row.get("template") or "") or _template_name(url, dict(profile or {}))
        groups.setdefault(template or _path_family(url), []).append((url, template))
    selected: list[tuple[str, str]] = []
    for index in range(per_template):
        for key in sorted(groups):
            if index < len(groups[key]) and len(selected) < max_pages:
                selected.append(groups[key][index])
    return selected, eligible


async def _render(engine: Any, probe: PageProbe, url: str) -> tuple[str, str | None, Any]:
    """Render *url*, admitting each redirect as a fresh guarded navigation."""
    current = url
    for hop in range(MAX_REDIRECT_HOPS + 1):
        probe.reset()
        fetch = await probe_url(engine, current)
        if probe.refused_navigation:
            return "redirect_refused", probe.refused_navigation, None
        if probe.next_url is None:
            break
        current = probe.next_url
    else:
        return "capped", "redirect_hop_limit", None
    if hop and fetch.state in REFUSED_STATES:
        return "redirect_refused", f"{fetch.state}: {fetch.reason}", None
    if not fetch.answered:
        return fetch.state, fetch.reason, fetch.result
    if not 200 <= fetch.result.status < 300:
        return ("server_error" if fetch.result.status >= 500 else "http_error"), f"http_{fetch.result.status}", None
    if fetch.result.render_settled is not True:
        return "timeout", "render_not_settled", None
    if probe.data is None:
        return "unavailable", "page_measurement_failed", None
    return "answered", None, fetch.result


async def collect_render_observations(
    engine: Any,
    probe: PageProbe,
    pages: Sequence[tuple[str, str]],
    *,
    eligible_count: int,
    max_pages: int,
) -> dict[str, object]:
    """One ``render-trace`` (desktop) or ``mobile-render`` collection.

    *engine* must use the Playwright backend. A browser that cannot start makes
    every page ``unavailable`` with the reason, and requests nothing.
    """
    kind = "mobile-render" if probe.mobile else "render-trace"
    unavailable: str | None = None
    try:
        engine.backend.page_probe = probe
        await engine.backend._ensure_started()
    except Exception as exc:
        # Playwright appends a boxed install banner; keep the error itself.
        message = re.sub(r"\s+", " ", str(exc).split("\u2554")[0]).strip()[:300]
        unavailable = f"browser unavailable: {type(exc).__name__}: {message}"
    records: list[dict[str, object]] = []
    for url, template in pages:
        record: dict[str, object] = {"url": redact_url_without_digest(url)}
        if template:
            record["template"] = template
        records.append(record)
        if unavailable:
            record.update(state="unavailable", reason=unavailable)
            continue
        state, reason, result = await _render(engine, probe, url)
        record["state"] = state
        if state != "answered":
            record["reason"] = reason
            continue
        assert probe.data is not None
        if result.final_url != url:
            record["final_url"] = redact_url_without_digest(result.final_url)
        if probe.mobile:
            record.update(probe.data)
            if result.render_raw_html is None or result.raw_html is None:
                record.update(state="inconclusive", reason="raw_baseline_unavailable")
            elif result.render_baseline_truncated or result.body_truncated:
                record.update(state="inconclusive", reason="raw_baseline_truncated")
            else:
                record["raw_primary_words"] = len(main_content_text(result.render_raw_html).split())
                record["rendered_primary_words"] = len(main_content_text(result.raw_html).split())
        else:
            record.update(probe.data)
            for field in ("lcp_ms", "cls", "inp_ms"):
                if getattr(result, field) is not None:
                    record[field] = getattr(result, field)
    complete = (
        bool(records) and len(records) == eligible_count and all(record["state"] == "answered" for record in records)
    )
    scope = f"{len(records)} of {eligible_count} saved 200 HTML pages (cap {max_pages})"
    scope += f"; {unavailable}" if unavailable else _unread(records, "url")
    flag = "--mobile-render" if probe.mobile else "--render-trace"
    view = (
        f"mobile viewport {MOBILE_VIEWPORT[0]}x{MOBILE_VIEWPORT[1]} with touch"
        if probe.mobile
        else "desktop viewport, no interaction (INP not measured)"
    )
    return collection(
        kind,
        records,
        source=f"crawler-cli technical-audit-observations {flag}: Playwright lab render, {view}",
        scope=scope,
        coverage_state="complete" if complete else "partial",
        population=_population("saved 200 HTML pages", eligible_count, len(records), max_pages),
    )
