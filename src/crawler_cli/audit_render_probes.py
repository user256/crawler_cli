"""Browser producers for ``render-trace`` and ``mobile-render`` (ticket 409).

Pages are fetched with ``CrawlEngine.crawl`` on the Playwright backend, so
robots rules, scope, the destination guard, the rate limiter and challenge
detection apply. A :class:`PageProbe` attached to the backend takes the
measurements inside the same navigation.

Only a settled 2xx render of the admitted document is measured. A challenge,
block, refusal, error, settle timeout, client-side navigation, replaced document
or missing browser leaves the record with its ``state`` and no
measurements, which the answerers count as untested.
"""

from __future__ import annotations

import contextlib
import dataclasses
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from ipaddress import ip_network
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from .audit_observations import collection
from .auth import AuthConfig
from .backends import (
    AiohttpBackend,
    _CREDENTIAL_HEADERS,
    _browser_auth_headers,
    _merge_cookie_header,
    _override_headers,
    _RedirectChain,
    _request_headers,
    _without_headers,
)
from .config import CrawlConfig
from .destination_policy import DestinationPolicy
from .destination_proxy import CHECK_URL, PRIME_URL, USERNAME, DestinationProxy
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
from .response_headers import ResponseHeaders
from .technical_audit_observed_answers import _path_family, _template_name

MAX_RENDER_PAGES = 50
MOBILE_VIEWPORT = (390, 844)
_MAX_LISTED_URLS = 20
# Popups are second top-level pages that no check covers; WebRTC and WebTransport
# send UDP that no proxy sees.
_CONTAINMENT_SCRIPT = """
window.open = () => null;
for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport']) {
  try { Object.defineProperty(window, name, {value: undefined, configurable: false, writable: false}); } catch (e) {}
}
"""
_LAUNCH_ARGS = (
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
    # A prerender is an unadmitted page load.
    "--disable-features=Prerender2,SpeculationRulesPrefetchFuture",
)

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

# Share of the viewport covered by all visible overlays together. It is hit-tested
# on a 4px grid, so clipping, stacking order and rounded corners are the browser's
# own. Each point goes to the topmost element that paints there; the outermost
# fixed or sticky ancestor of that element is its layer.
_OVERLAY_SCRIPT = r"""
() => {
  const FURNITURE = 'header, nav, [role="banner"], [role="navigation"], [role="toolbar"]';
  const REPLACED = /^(img|video|canvas|svg|iframe|object|embed|input|button|select|textarea)$/i;
  const DIALOG = 'dialog, [role="dialog"], [role="alertdialog"], [aria-modal="true"]';
  const COOKIE = /cookie|consent/;
  const AGE = /\b(18|21)\s*\+|over (18|21)|your age|age verif|age-?gate/;
  const parentOf = (node) => node.assignedSlot || node.parentElement || node.getRootNode().host || null;
  const memo = (compute) => {
    const seen = new Map();
    return (node) => {
      if (!seen.has(node)) seen.set(node, compute(node));
      return seen.get(node);
    };
  };
  const visible = (style) => {
    if (style.backgroundImage !== 'none') return true;
    const color = style.backgroundColor;
    if (color === 'transparent') return false;
    const alpha = color.match(/(?:rgba\([^,]+,[^,]+,[^,]+,|\/)\s*([\d.]+)(%?)\s*\)$/);
    return !alpha || Number(alpha[1]) / (alpha[2] ? 100 : 1) >= 0.05;
  };
  // A pseudo-element paints only as a dimmer, over half the viewport; smaller ones are decoration.
  const pseudoPaints = (node) => ['::before', '::after'].some((pseudo) => {
    const part = getComputedStyle(node, pseudo);
    return part.content !== 'none' && ['absolute', 'fixed'].includes(part.position) && visible(part)
      && part.visibility === 'visible' && opacity(node) * Number(part.opacity) >= 0.1
      && parseFloat(part.width) * parseFloat(part.height) >= innerWidth * innerHeight * 0.5;
  });
  const paints = memo((node) => {
    if (REPLACED.test(node.localName) || node.ownerSVGElement || node.matches(':modal')) return true;
    const style = getComputedStyle(node);
    if (visible(style) || (style.backdropFilter && style.backdropFilter !== 'none')) return true;
    return pseudoPaints(node);
  });
  const opacity = memo((node) => {
    let value = 1;
    for (; node && value >= 0.1; node = parentOf(node)) value *= Number(getComputedStyle(node).opacity);
    return value;
  });
  const layerOf = memo((node) => {
    let layer = null;
    for (; node && node !== document.body && node !== document.documentElement; node = parentOf(node)) {
      const style = getComputedStyle(node);
      if ((style.position === 'fixed' || style.position === 'sticky') && !(Number(style.zIndex) < 0)
          && (node.matches(DIALOG) || !node.querySelector('main, [role="main"]'))) layer = node;
    }
    return layer;
  });
  // A header or navigation inside a painted box is part of that box, not furniture.
  const furnitureOf = (node, layer) => {
    for (; node && !node.matches(FURNITURE); node = parentOf(node)) if (node === layer) return false;
    if (!node || node.getBoundingClientRect().height > innerHeight * 0.3) return false;
    for (let outer = node; outer !== layer;) {
      outer = parentOf(outer);
      if (!outer || paints(outer)) return false;
    }
    return true;
  };
  const textOf = (node) => {
    let text = node.id + ' ' + (node.getAttribute('class') || '') + ' ' + node.textContent;
    for (const inner of [node, ...node.querySelectorAll('*')]) {
      if (inner.shadowRoot) text += ' ' + Array.from(inner.shadowRoot.children, textOf).join(' ');
    }
    return text.toLowerCase();
  };
  const stack = (root, x, y, out, done) => {
    for (const node of root.elementsFromPoint(x, y)) {
      if (node.getRootNode() !== root || done.has(node)) continue;
      done.add(node);
      if (node.shadowRoot) stack(node.shadowRoot, x, y, out, done);
      out.push(node);
    }
    return out;
  };

  // Click-through overlays are still seen, so make them hit-testable for the
  // measurement. A constructed sheet is not subject to the page's style CSP.
  const sheet = new CSSStyleSheet();
  sheet.replaceSync('*, *::before, *::after { pointer-events: auto !important; }');
  const roots = [document];
  for (const root of roots) {
    for (const node of root.querySelectorAll('*')) if (node.shadowRoot) roots.push(node.shadowRoot);
  }

  const columns = Math.ceil(innerWidth / 4), rows = Math.ceil(innerHeight / 4);
  const layers = new Map();
  // Hit tests are slow on a large page, so only points a layer could paint are tested.
  const wanted = new Uint8Array(columns * rows);
  const want = (node) => {
    if (!paints(node)) return;
    // A pseudo-element or a modal's backdrop can reach beyond the element's box.
    const box = node.matches(':modal') || pseudoPaints(node) || !visible(getComputedStyle(node))
      ? {left: 0, top: 0, right: innerWidth, bottom: innerHeight} : node.getBoundingClientRect();
    const first = Math.max(0, Math.floor(box.top * rows / innerHeight));
    const last = Math.min(rows, Math.ceil(box.bottom * rows / innerHeight));
    const left = Math.max(0, Math.floor(box.left * columns / innerWidth));
    const right = Math.min(columns, Math.ceil(box.right * columns / innerWidth));
    for (let row = first; right > left && row < last; row++) wanted.fill(1, row * columns + left, row * columns + right);
  };
  const topAt = (x, y) => {
    let node = document.elementFromPoint(x, y);
    while (node?.shadowRoot) {
      const inner = node.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === node || inner.getRootNode() !== node.shadowRoot) break;
      node = inner;
    }
    return node;
  };
  const painting = (x, y) => {
    const top = topAt(x, y);
    if (top && opacity(top) >= 0.1 && paints(top)) return top;
    for (const node of stack(document, x, y, [], new Set())) {
      // What lies under the body is the page's background, not an overlay.
      if (node === document.body || node === document.documentElement) break;
      if (opacity(node) >= 0.1 && paints(node)) return node;
    }
    return null;
  };
  try {
    for (const root of roots) root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
    const outermost = new Set();
    for (const root of roots) {
      for (const node of root.querySelectorAll('*')) {
        const position = getComputedStyle(node).position;
        if (position !== 'fixed' && position !== 'sticky') continue;
        const layer = layerOf(node);
        if (layer) outermost.add(layer);
      }
    }
    const pending = [...outermost];
    while (pending.length) {
      const node = pending.pop();
      want(node);
      for (const child of node.shadowRoot?.children || []) pending.push(child);
      for (const child of node.children) pending.push(child);
    }
    for (let column = 0; column < columns; column++) {
      for (let row = 0; row < rows; row++) {
        if (!wanted[row * columns + column]) continue;
        const node = painting((column + 0.5) * innerWidth / columns, (row + 0.5) * innerHeight / rows);
        const layer = node && layerOf(node);
        if (!layer || furnitureOf(node, layer)) continue;
        const found = layers.get(layer) || {cells: 0, top: rows, bottom: 0};
        found.cells += 1;
        found.top = Math.min(found.top, row);
        found.bottom = Math.max(found.bottom, row + 1);
        layers.set(layer, found);
      }
    }
  } finally {
    for (const root of roots) root.adoptedStyleSheets = root.adoptedStyleSheets.filter((item) => item !== sheet);
  }

  let covered = 0, shown = 0, largest = null;
  for (const [node, found] of layers) {
    const text = textOf(node);
    // A thin bar along the top is a header even without the markup for one.
    // A taller painted box showing only its top edge is not such a bar. Settled: a clear
    // backdrop wrapper's remaining strip may be dropped; what covers the rest is over half.
    const tall = paints(node) && node.getBoundingClientRect().height > innerHeight * 0.2;
    if (!tall && found.top === 0 && found.bottom <= rows * 0.2 && !COOKIE.test(text) && !AGE.test(text)) continue;
    covered += found.cells;
    shown += 1;
    if (!largest || found.cells > largest.cells) largest = {cells: found.cells, text};
  }
  let kind = null;
  if (largest) {
    kind = COOKIE.test(largest.text) ? 'cookie-consent' : AGE.test(largest.text) ? 'age-gate' : 'fixed overlay';
    if (shown > 1) kind = `overlays (mainly ${kind})`;
  }
  // Unrounded: the finding threshold is strict, and rounding could cross it.
  return {overlay_viewport_share: covered / (columns * rows), overlay_kind: kind};
}
"""


def _origin(url: str) -> str | None:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme in {"http", "https"} else None


class PageProbe:
    """Measurements taken on the Playwright page during one navigation.

    ``PlaywrightBackend.page_probe`` calls :meth:`attach` before navigating and
    :meth:`collect` once the page has settled. Pages are rendered one at a time.

    One top-level navigation is allowed to leave the browser per render: the URL
    the engine admitted. A server redirect is held back and reported in
    ``next_url``, so the caller checks it before it is requested. A meta-refresh
    or script navigation is held back and not followed, because a second page
    would not keep the first one's state.

    Settled decision: a scope manifest governs the pages a render navigates to,
    top-level redirects and script navigations included, not the subresources or
    iframes they load. That matches ordinary ``--js`` crawls, and the render
    trace exists to measure those resources. The destination guard applies to all.

    Every connection goes through a :class:`DestinationProxy`. Configured
    headers, cookies and credentials are scoped as in any ``--js`` crawl: the
    backend's interception adds them to what the browser requests itself. The
    one request fulfilled here, the top-level navigation, takes them from the
    same rules, carried across redirect hops from the first URL.
    """

    def __init__(self, *, mobile: bool) -> None:
        self.mobile = mobile
        # A service worker would answer navigations without passing the route handler.
        self.context_options: dict[str, object] = {"service_workers": "block"}
        if mobile:
            self.context_options.update(is_mobile=True, has_touch=True)
        self.launch_args = _LAUNCH_ARGS
        self.first_url: str | None = None
        self.chain: _RedirectChain | None = None
        self._config: Any = None
        self._proxy: DestinationProxy | None = None
        self._page: Any = None
        self.guard_error: str | None = None
        self.reset()

    def reset(self) -> None:
        self.data: dict[str, Any] | None = None
        self.next_url: str | None = None
        self.refused_navigation: str | None = None
        self.client_navigation = False
        self.document_url: str | None = None
        self._watching = False
        self._committed = False
        self._replaced = False
        self._navigated = False
        self._api_requests = 0
        self._uncacheable: dict[str, None] = {}
        self._fonts: list[str] = []

    async def start(self, config: Any) -> None:
        """Start the guarding proxy; call before the browser context is created."""
        self._config = config
        self._proxy = DestinationProxy(
            DestinationPolicy(
                allow_private_network=config.allow_private_network,
                allow_networks=tuple(ip_network(cidr, strict=False) for cidr in config.allow_network_cidrs),
            )
        )
        # Chromium skips the proxy for loopback unless told not to.
        self.context_options["proxy"] = {
            "server": await self._proxy.start(),
            "bypass": "<-loopback>",
            "username": USERNAME,
            "password": self._proxy.password,
        }

    @property
    def limit_counts(self) -> Counter[str]:
        """How often each proxy bound has been reached in this run."""
        return Counter(self._proxy.limit_counts) if self._proxy is not None else Counter()

    async def _authenticate(self, page: Any) -> None:
        """Let the browser authenticate to the proxy without offering the secret to any site.

        Playwright answers every login challenge, a site's 401 included, with the
        proxy credentials. They are narrowed to a URL only the proxy answers, and
        the browser keeps them for the proxy once it has used them there.
        """
        proxy = self._proxy
        assert proxy is not None
        credentials = {"username": USERNAME, "password": proxy.password, "origin": PRIME_URL.rstrip("/")}
        context = page.context
        setter = getattr(context, "set_http_credentials", None)
        if setter is not None:
            await setter(credentials)
        else:
            # Newer Playwright dropped the public method; the protocol call remains.
            await context._impl_obj._channel.send("setHTTPCredentials", None, {"httpCredentials": credentials})
        response = await page.goto(PRIME_URL)
        proxy.secret_offered = None
        # A refused login may surface as a navigation error; what the proxy saw is the test.
        with contextlib.suppress(Exception):
            await page.goto(CHECK_URL)
        if response is None or response.status != 200 or proxy.secret_offered is not False:
            raise RuntimeError("the browser's proxy login could not be contained")

    async def close(self) -> None:
        if self._proxy is not None:
            await self._proxy.close()
            self._proxy = None

    @property
    def document_replaced(self) -> bool:
        """The page may hold a document other than the admitted one (or none was seen to load)."""
        return self._replaced or (self._watching and not self._committed)

    def _on_document_cleared(self, _event: Any) -> None:
        # Only clears after the admitted document committed; the blank start page clears too.
        if self._committed:
            self._replaced = True

    def _on_frame_navigated(self, event: Any) -> None:
        frame = event["frame"]
        if frame.get("parentId"):
            return
        if self._committed:
            self._replaced = True
        elif str(frame.get("url", "")).startswith(("http://", "https://")):
            self._committed = True

    def _on_document_opened(self, _event: Any) -> None:
        self._replaced = True

    async def attach(self, page: Any) -> None:
        self.reset()
        self._page = page
        # Context level, so a popup's first request is seen as well.
        await page.context.unroute("**/*", self.route)
        if self._proxy is not None:
            try:
                await self._authenticate(page)
            except Exception as exc:
                self.guard_error = f"proxy_login_unavailable: {type(exc).__name__}"
                raise
        await page.context.route("**/*", self.route)
        await page.add_init_script(_CONTAINMENT_SCRIPT)
        # about:, blob: and javascript: documents make no request, so watch the documents themselves.
        session = await page.context.new_cdp_session(page)
        session.on("Runtime.executionContextsCleared", self._on_document_cleared)
        session.on("Page.frameNavigated", self._on_frame_navigated)
        session.on("Page.documentOpened", self._on_document_opened)
        await session.send("Page.enable")
        await session.send("Runtime.enable")
        self._watching = True
        if self.mobile:
            return
        await page.add_init_script(_LCP_SCRIPT)
        page.on("request", self.on_request)
        page.on("response", self.on_response)

    async def route(self, route: Any, request: Any) -> None:
        """Admit one top-level navigation and fulfil it; everything else falls through."""
        navigation = request.is_navigation_request()
        try:
            frame = request.frame
            popup = frame.page != self._page
        except Exception:
            frame, popup = None, navigation
        top = navigation and not popup and frame is not None and frame.parent_frame is None
        # 204 leaves the current document in place.
        if popup and navigation:
            await route.fulfill(status=204)
        elif top and request.method != "GET":
            self.refused_navigation = f"{request.method} navigation"
            await route.fulfill(status=204)
        elif top and self._navigated:
            self.client_navigation = True
            await route.fulfill(status=204)
        elif top:
            self._navigated = True
            self.document_url = str(request.url)
            try:
                response = await self._fetch(route, request)
            except Exception:
                await route.abort("failed")
                return
            # ``APIResponse.headers`` joins a repeated field, which is no URL to follow.
            location = ResponseHeaders((item["name"], item["value"]) for item in response.headers_array).get("location")
            if response.status in _REDIRECTS and location:
                # The browser would follow a 3xx without calling this handler again.
                self.next_url = urljoin(str(request.url), location)
                await route.fulfill(status=200, content_type="text/html", body="<!doctype html>")
            else:
                await route.fulfill(response=response)
        else:
            await route.fallback()

    async def _fetch(self, route: Any, request: Any) -> Any:
        """Send the top-level navigation without following redirects.

        ``route.fetch`` leaves the browser, so the backend's interception does
        not see it; the same header rules are applied here.
        """
        config, url = self._config, str(request.url)
        scoped = _request_headers(config, url, self.chain)
        auth = config.auth
        if auth and auth.applies_to(url) and (self.chain is None or self.chain.credentials_allowed):
            _override_headers(scoped, _browser_auth_headers(auth))
        # Drop whatever the interception already wrote for this hop.
        configured = {name.lower() for name in config.request_headers} | _CREDENTIAL_HEADERS
        if auth:
            configured |= {name.lower() for name in auth.custom_headers}
        headers = _without_headers(dict(request.headers), configured)
        cookie = next((value for name, value in scoped.items() if name.lower() == "cookie"), "")
        if cookie:
            # A Cookie header replaces the jar's, so keep what the browser holds.
            jar = "; ".join(f"{item['name']}={item['value']}" for item in await self._page.context.cookies(url))
            _override_headers(scoped, {"Cookie": _merge_cookie_header(jar, cookie)})
        _override_headers(headers, scoped)
        return await route.fetch(max_redirects=0, headers=headers)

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
        # A script may change the address in place (history API); the page then shows another URL's view.
        if self.document_url and urldefrag(str(page.url)).url != urldefrag(self.document_url).url:
            self.client_navigation = True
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


def _robots_config(config: CrawlConfig) -> CrawlConfig:
    """*config* for the render probes' robots.txt fetches: no credentials, only any User-Agent."""

    def agent(headers: Mapping[str, str]) -> dict[str, str]:
        return {name: value for name, value in headers.items() if name.lower() == "user-agent"}

    auth = config.auth
    scoped = agent(auth.custom_headers) if auth else {}
    return dataclasses.replace(
        config,
        backend="aiohttp",
        request_headers=agent(config.request_headers),
        cookies={},
        scoped_cookies=[],
        auth=AuthConfig(custom_headers=scoped, domain=auth.domain) if auth and scoped else None,
    )


async def _render(engine: Any, probe: PageProbe, url: str) -> tuple[str, str | None, Any]:
    """Render *url*, admitting each server redirect as a fresh guarded navigation."""
    probe.first_url, probe.chain = url, _RedirectChain(url)
    current = url
    limits_before = probe.limit_counts
    probe.guard_error = None
    for hop in range(MAX_REDIRECT_HOPS + 1):
        probe.reset()
        fetch = await probe_url(engine, current)
        if probe.guard_error:
            return "unavailable", probe.guard_error, None
        reached = probe.limit_counts - limits_before
        if reached:
            return "capped", f"proxy_limit:{next(iter(reached))}", None
        if probe.refused_navigation:
            return "redirect_refused", probe.refused_navigation, None
        if probe.client_navigation:
            return "inconclusive", "client_side_navigation", None
        if probe.next_url is None:
            break
        current = probe.next_url
        probe.chain.visit(current)
    else:
        return "capped", "redirect_hop_limit", None
    if probe.document_replaced:
        return "inconclusive", "document_replaced", None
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
    config = engine.config
    if config.proxy or config.proxies or config.obscura_enabled or config.playwright_cdp_endpoint:
        raise ProbeInputError("render probes use their own guarding proxy and cannot run behind another one")
    # Without this, an unpinned robots.txt fetch carries the browser's credentials.
    engine._document_backend = AiohttpBackend(_robots_config(config))
    try:
        await probe.start(config)
        return await _collect_renders(engine, probe, pages, eligible_count=eligible_count, max_pages=max_pages)
    finally:
        await probe.close()


async def _collect_renders(
    engine: Any,
    probe: PageProbe,
    pages: Sequence[tuple[str, str]],
    *,
    eligible_count: int,
    max_pages: int,
) -> dict[str, object]:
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
            elif not main_content_text(result.render_raw_html).split():
                record.update(state="inconclusive", reason="raw_baseline_empty", raw_primary_words=0)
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
