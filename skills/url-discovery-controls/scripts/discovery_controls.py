#!/usr/bin/env python3
"""URL discovery controls audit.

Joins a crawler_cli crawl artifact (crawl-artifact/9 NDJSON; /8 also read), a robots.txt and
sitemap snapshot, and Index Monitor URL Inspection records, and inventories
every mechanism by which the site feeds a URL to crawlers:

  internal links, canonical tags, hreflang annotations, redirects, XML
  sitemaps, and URLs left in HTML outside href (data-*, onclick, inline JSON).

For each mechanism it lists the URLs it exposes that are NOT indexable, groups
internal links into template/module patterns, and proposes a candidate action
(remove / replace / mask). Google's own discovery hints from URL Inspection
(referring URLs, sitemaps) are joined so the crawl can be checked against what
Google says it found.

Subcommands:
  snapshot   fetch robots.txt and every sitemap into the run folder
  im-pull    fetch Index Monitor URL Inspection records (with diagnostics)
  analyse    build the report from the three inputs

Standard library only. Never prints the Index Monitor token.
"""

from __future__ import annotations

import argparse
import collections
import csv
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

UA = "url-discovery-controls/1 (+crawler_cli)"
SM_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
KNOWN_SCHEMAS = ("crawler-cli/crawl-artifact/8", "crawler-cli/crawl-artifact/9")
# X-Robots-Tag directives that take a value. Any other leading "token:" names a user agent.
VALUED_DIRECTIVES = ("max-snippet", "max-image-preview", "max-video-preview", "unavailable_after")
AGENT_TOKEN = re.compile(r"[a-z*][\w.*/-]*")
GOOGLE_AGENTS = ("*", "robots", "googlebot")


# ---------------------------------------------------------------- helpers
def http_get(url: str, timeout: int = 60) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip" or body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return r.status, body, r.geturl()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b"", url


def norm(url: str | None, base: str | None = None) -> str | None:
    """Absolute URL, fragment removed, scheme/host lower-cased. Path and query kept."""
    if not url:
        return None
    url = html.unescape(url.strip())
    if base:
        url = urllib.parse.urljoin(base, url)
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https"):
        return None
    netloc = p.netloc.lower()
    if netloc.endswith(":443") and p.scheme == "https":
        netloc = netloc[:-4]
    return urllib.parse.urlunsplit((p.scheme.lower(), netloc, p.path or "/", p.query, ""))


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc.lower()


def section(url: str) -> str:
    """Template bucket: first path segment ('/' for the home page)."""
    path = urllib.parse.urlsplit(url).path
    seg = [s for s in path.split("/") if s]
    return "/" if not seg else f"/{seg[0]}/" + ("*" if len(seg) > 1 else "")


def target_pattern(url: str) -> str:
    """Generalise a link target: first segment, depth, and query keys."""
    p = urllib.parse.urlsplit(url)
    seg = [s for s in p.path.split("/") if s]
    base = "/" if not seg else "/" + seg[0] + ("/*" * (len(seg) - 1)) + ("/" if p.path.endswith("/") else "")
    if p.query:
        keys = sorted({k for k, _ in urllib.parse.parse_qsl(p.query, keep_blank_values=True)})
        base += "?" + "&".join(f"{k}=" for k in keys)
    return base


XPATH_IDX = re.compile(r"\[\d+\]")


def module_of(xpath: str | None) -> str:
    """Strip positional indices so links from the same template module group together."""
    if not xpath:
        return "?"
    x = XPATH_IDX.sub("", xpath).replace("/[document]", "")
    return x


def header_directives(value: object, agent: str = "*", joined: bool = False):
    """Yield (directive, certain) for what an X-Robots-Tag value may say to Google.

    An agent prefix owns the rest of its line. With joined=True the value may be several
    header lines joined by commas: a directive after another agent's first one is then
    ambiguous (certain=False). agent is the one whose prefix was already stripped.
    """
    for index, segment in enumerate(str(value or "").lower().split(",")):
        head, sep, rest = segment.partition(":")
        head = head.strip()
        attached = index == 0
        if sep and head not in VALUED_DIRECTIVES and AGENT_TOKEN.fullmatch(head):
            agent, segment, attached = head, rest, True
        if agent in GOOGLE_AGENTS:
            yield segment.strip(), True
        elif joined and not attached:
            yield segment.strip(), False


def has_directive(values, name: str) -> bool:
    """True if any value gives Google the directive or "none". "max-image-preview:none" is neither."""
    return any(d in (name, "none") for v in values or [] for d, certain in header_directives(v) if certain)


def is_noindex(values) -> bool:
    return has_directive(values, "noindex")


def google_robots(extracted: dict) -> tuple[list[tuple[str, bool]], bool]:
    """(directive, certain) pairs that may apply to Google, and whether they are per-bot.

    Header values are re-parsed here: the artifact's user_agent grouping only knows some
    bot names, and its values are comma-joined. Artifacts without directive evidence only
    have the flattened fields, whose meta values mix in other bots'.
    """
    pairs: list[tuple[str, bool]] = []
    if "robots_directive_evidence" in extracted:
        for item in extracted["robots_directive_evidence"] or []:
            agent = item.get("user_agent") or "*"
            if item.get("channel") == "http_header":
                pairs += header_directives(item.get("raw_value"), agent, joined=True)
            elif agent in GOOGLE_AGENTS:
                pairs += header_directives(item.get("raw_value"))
        return pairs, True
    for value in extracted.get("meta_robots") or []:
        pairs += header_directives(value)
    header = ", ".join(str(v) for v in extracted.get("x_robots_tag") or [])
    pairs += header_directives(header, joined=True)
    return pairs, False


def google_directive(extracted: dict, name: str) -> bool | None:
    """Whether Google is given the directive on this page; None when that is ambiguous."""
    found = {certain for d, certain in google_robots(extracted)[0] if d in (name, "none")}
    return True if True in found else None if found else False


class _AnchorRel(HTMLParser):
    """Collect (href, is_nofollow) for every <a href> outside <template>."""

    def __init__(self):
        super().__init__()
        self.anchors: list[tuple[str, bool]] = []
        self.in_template = 0

    def handle_starttag(self, tag, attrs):
        if tag == "template":
            self.in_template += 1
        elif tag == "a" and not self.in_template:
            a = dict(attrs)
            if a.get("href") is not None:
                self.anchors.append((a["href"].strip(), "nofollow" in (a.get("rel") or "").lower().split()))

    def handle_endtag(self, tag):
        if tag == "template" and self.in_template:
            self.in_template -= 1


def link_follow_states(doc: dict, base: str):
    """Return target URL -> link mechanism, from page directives and the saved HTML.

    The crawl artifact's discovered_links carry no rel, so it is read back from raw_html.
    A target is followed if any anchor to it lacks nofollow. Where the saved HTML cannot
    show that, the state is "link-unknown", never assumed followed. raw_html is the
    rendered DOM for a browser crawl; an HTTP crawl that also rendered the page saved only
    the HTML from before rendering, so a nofollow anchor there settles nothing.
    A followed anchor there does settle it: URLs can be discovered from the initial HTML
    before any script adds nofollow.
    """
    page = google_directive(doc.get("extracted") or {}, "nofollow")
    if page:
        return lambda target: "link-nofollow"
    raw = doc.get("raw_html")
    if not raw:
        return lambda target: "link-unknown"
    truncated = bool(doc.get("body_truncated"))
    rendered_unsaved = bool(doc.get("render_discovery_attempted")) and doc.get("fetch_backend") != "playwright"
    # Always parse: only the anchors show whether a link is in the saved HTML at all (a script
    # may have added it) and what its entity-decoded rel says.
    parser = _AnchorRel()
    parser.feed(raw)
    parser.close()
    followed: dict[str, bool] = {}
    for href, nofollow in parser.anchors:
        target = norm(urllib.parse.urljoin(base, href))
        if target:
            followed[target] = followed.get(target, False) or not nofollow

    def state(target: str) -> str:
        if followed.get(target):
            return "link-unknown" if page is None else "link"
        # a truncated or pre-render body may lack a followed anchor
        complete = not truncated and not rendered_unsaved
        return "link-nofollow" if target in followed and complete else "link-unknown"

    return state


# ---------------------------------------------------------------- snapshot
def cmd_snapshot(a):
    os.makedirs(a.run_dir, exist_ok=True)
    origin = a.origin.rstrip("/")
    try:
        status, body, _ = http_get(origin + "/robots.txt")
    except Exception as e:  # unreachable: RFC 9309 treats this as disallow-all
        status, body = 0, b""
        print(f"robots.txt unreachable: {type(e).__name__}", file=sys.stderr)
    robots_txt = body.decode("utf-8", "replace") if status == 200 else ""
    with open(os.path.join(a.run_dir, "robots.txt"), "w") as f:
        f.write(robots_txt)
    with open(os.path.join(a.run_dir, "robots-meta.json"), "w") as f:
        json.dump({"url": origin + "/robots.txt", "status": status}, f)
    sitemaps = [
        line.split(":", 1)[1].strip() for line in robots_txt.splitlines() if line.lower().startswith("sitemap:")
    ]
    if not sitemaps:
        sitemaps = [origin + "/sitemap.xml"]
    seen, rows, docs = set(), [], []
    queue = list(sitemaps)
    while queue:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        st, body, final = http_get(sm)
        docs.append({"sitemap": sm, "status": st, "final_url": final, "bytes": len(body)})
        if st != 200:
            continue
        try:
            root = ET.fromstring(body)
        except ET.ParseError as e:
            docs[-1]["error"] = f"parse: {e}"
            continue
        if root.tag == SM_NS + "sitemapindex":
            for loc in root.iter(SM_NS + "loc"):
                queue.append(loc.text.strip())
        else:
            for u in root.findall(SM_NS + "url"):
                loc = u.find(SM_NS + "loc")
                lm = u.find(SM_NS + "lastmod")
                if loc is not None and loc.text:
                    rows.append((loc.text.strip(), sm, lm.text.strip() if lm is not None and lm.text else ""))
                for alt in u.findall("{http://www.w3.org/1999/xhtml}link"):
                    if alt.get("rel") == "alternate" and alt.get("href"):
                        rows.append((alt.get("href").strip(), sm + "#hreflang", ""))
    with open(os.path.join(a.run_dir, "sitemap-urls.tsv"), "w", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["url", "sitemap", "lastmod"])
        w.writerows(rows)
    with open(os.path.join(a.run_dir, "sitemap-docs.json"), "w") as f:
        json.dump(docs, f, indent=1)
    print(f"robots.txt {len(robots_txt)} bytes; {len(docs)} sitemap documents; {len(rows)} sitemap entries")


# ---------------------------------------------------------------- im-pull
def cmd_im_pull(a):
    token = os.environ.get("INDEX_MONITOR_TOKEN", "")
    if not token:
        sys.exit("INDEX_MONITOR_TOKEN is not set (export it in ~/.bashrc)")
    portal = (os.environ.get("INDEX_MONITOR_PORTAL") or "https://index-monitor.johnfegan.org").rstrip("/")
    out_path = os.path.join(a.run_dir, "im-urls.jsonl")
    keep = (
        "url",
        "priority_tier",
        "coverage_state",
        "indexing_state",
        "indexed_verdict",
        "is_canonical",
        "last_checked_at",
        "last_crawl_time",
        "source_tag",
        "is_rejected",
    )
    diag_keep = (
        "verdict",
        "coverage_state",
        "indexing_state",
        "robots_txt_state",
        "page_fetch_state",
        "user_canonical",
        "google_canonical",
        "inspection_time",
        "last_crawl_time",
        "sitemaps",
        "referring_urls",
    )
    page, n = 1, 0
    with open(out_path, "w") as out:
        while True:
            qs = urllib.parse.urlencode(
                {"property_id": a.property_id, "per_page": 500, "page": page, "show_rejected": 1}
            )
            req = urllib.request.Request(
                f"{portal}/api/v1/index-monitor/urls?{qs}", headers={"Authorization": f"Bearer {token}"}
            )
            for attempt in range(5):
                try:
                    with urllib.request.urlopen(req, timeout=90) as r:
                        body = json.load(r)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429 and attempt < 4:
                        time.sleep(2**attempt)
                        continue
                    sys.exit(f"Index Monitor HTTP {e.code} on page {page}")
            if body.get("error"):
                sys.exit(f"Index Monitor: {body.get('code')} {body.get('message')}")
            d = body["data"]
            for u in d.get("urls", []):
                rec = {k: u.get(k) for k in keep}
                diag = u.get("inspection_diagnostics") or {}
                rec["diag"] = {k: diag.get(k) for k in diag_keep} if diag else None
                out.write(json.dumps(rec) + "\n")
                n += 1
            pg = d.get("pagination", {})
            if page == 1:
                print(f"{d.get('property', {}).get('site_url')}: {pg.get('total', 0)} tracked URLs", file=sys.stderr)
            if page >= pg.get("total_pages", 1):
                break
            page += 1
            time.sleep(0.6)
    print(f"wrote {n} records to {out_path}")


# ---------------------------------------------------------------- analyse
# URLs left in markup outside <a href>: the article's "moving a URL to another
# attribute is not masking" lesson. Looks at data-* attributes, inline event
# handlers, and quoted path-like strings inside <script> blocks.
ATTR_URL = re.compile(r"""\s(data-[\w-]+|on\w+|action|formaction|value)\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
SCRIPT_BLOCK = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.I | re.S)
QUOTED_PATH = re.compile(r"""["'](https?://[^"'\s<>]+|//[A-Za-z0-9.-]+/[^"'\s<>]*|/[A-Za-z0-9][^"'\s<>]*)["']""")


ASSET = re.compile(r"\.(js|mjs|css|png|jpe?g|webp|avif|gif|svg|woff2?|ttf|ico|mp4|webm)(\?|$)", re.I)
TEMPLATE_CHARS = re.compile(r"[*{}$<>|\\]|%7B|%7D", re.I)


def leaked_urls(raw_html: str, base: str, site_hosts: set[str]):
    """Yield (url, where) for same-site URLs that appear outside href/src."""
    for u, where in _leaked_urls(raw_html, base, site_hosts):
        if not ASSET.search(u) and not TEMPLATE_CHARS.search(u):
            yield u, where


URLISH_ATTR = re.compile(r"url|href|link|path|src|target|action", re.I)
RELATIVE_PATH = re.compile(r"^(?![a-z][a-z0-9+.-]*:)[\w.~-]+(/[\w.~%-]*)*/?(\?[^\s]*)?$", re.I)


def _leaked_urls(raw_html: str, base: str, site_hosts: set[str]):
    for m in ATTR_URL.finditer(raw_html):
        attr = m.group(1).lower()
        val = html.unescape(m.group(3) or m.group(4) or m.group(5) or "").strip()
        if attr.startswith("data-") or attr in ("action", "formaction", "value"):
            cands = [val]
        else:  # inline handler: quoted strings inside the decoded JS
            cands = QUOTED_PATH.findall(val)
        for cand in cands:
            absolute = cand.startswith(("/", "http://", "https://"))
            # bare relative paths only from attributes whose name says they hold a URL
            relative = RELATIVE_PATH.match(cand) and (
                (attr.startswith("data-") and URLISH_ATTR.search(attr[5:])) or attr in ("action", "formaction")
            )
            if not (absolute or relative):
                continue
            u = norm(cand, base)
            if u and host_of(u) in site_hosts:
                yield u, f"attr:{attr if not attr.startswith('data-') else 'data-*'}"
    for sm in SCRIPT_BLOCK.finditer(raw_html):
        attrs, body = sm.group(1), sm.group(2)
        script = {
            m.group(1).lower(): html.unescape(m.group(3) or m.group(4) or m.group(5) or "")
            for m in ATTR.finditer(attrs)
        }
        script_type = script.get("type", "").strip().lower()
        if "src" in script or script_type in ("speculationrules", "importmap"):
            continue
        kind = "script:json-ld" if "ld+json" in script_type else "script:inline"
        for cand in QUOTED_PATH.findall(body.replace("\\/", "/")):
            if TEMPLATE_CHARS.search(cand):
                continue
            u = norm(cand, base)
            if u and host_of(u) in site_hosts:
                yield u, kind


def load_robots(run_dir: str, origin: str):
    rp = urllib.robotparser.RobotFileParser()
    path = os.path.join(run_dir, "robots.txt")
    rp.parse(open(path).read().splitlines() if os.path.exists(path) else [])
    return rp


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


ATTR = re.compile(r"""([\w:-]+)\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+))""")
PROBE_BYTES = 600_000


class _Head(HTMLParser):
    """Robots meta values for Google (entities decoded), and whether the head was closed."""

    def __init__(self):
        super().__init__()
        self.robots: list[str] = []
        self.head_closed = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and (a.get("name") or "").strip().lower() in ("robots", "googlebot"):
            self.robots.append(a.get("content") or "")
        elif tag == "body":
            self.head_closed = True

    def handle_endtag(self, tag):
        if tag == "head":
            self.head_closed = True


def parse_head(body: str) -> _Head:
    parser = _Head()
    parser.feed(body)
    parser.close()
    return parser


def retry_after_seconds(value: str | None) -> float:
    """Retry-After as delta-seconds or HTTP-date; 10 s when absent or unreadable."""
    if not value:
        return 10.0
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        from email.utils import parsedate_to_datetime
        import datetime

        return max(0.0, (parsedate_to_datetime(value) - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return 10.0


def probe_status(run_dir: str, urls: list[str], limit: int, rate: float, allowed) -> dict:
    """Status of each URL without following redirects; cached in probe-status.json.

    Only URLs for which allowed(url) is true are requested (same-site and robots-allowed).
    Stops on repeated throttling (429/503), honouring Retry-After up to 60 s once per hit.
    """
    path = os.path.join(run_dir, "probe-status.json")
    cache = json.load(open(path)) if os.path.exists(path) else {}
    opener = urllib.request.build_opener(_NoRedirect)
    eligible = [u for u in urls if allowed(u)]
    budget = max(0, limit - sum(1 for u in eligible if u in cache))
    todo = [u for u in eligible if u not in cache][:budget]
    throttled = 0
    for i, u in enumerate(todo):
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        try:
            with opener.open(req, timeout=30) as r:
                body = r.read(PROBE_BYTES)
                text = body.decode("utf-8", "replace")
                xrt = r.headers.get_all("X-Robots-Tag") or []
                head = parse_head(text)
                ni = is_noindex(head.robots) or is_noindex(xrt)
                # a truncated body without </head> cannot prove the absence of a meta noindex
                uncertain = not ni and len(body) >= PROBE_BYTES and not head.head_closed
                ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if not ctype:
                    cache[u] = {"status": r.status, "noindex": ni, "uncertain": not ni}
                elif ctype != "text/html":
                    cache[u] = {"status": r.status, "non_html": ctype, "noindex": is_noindex(xrt)}
                else:
                    cache[u] = {"status": r.status, "noindex": ni, "uncertain": uncertain}
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            cache[u] = {"status": e.code, "location": urllib.parse.urljoin(u, loc) if loc else None}
            if e.code in (429, 503):
                del cache[u]  # not an answer about the URL
                throttled += 1
                if throttled >= 3:
                    print("probe: stopped after repeated throttling (429/503)", file=sys.stderr)
                    break
                wait = retry_after_seconds(e.headers.get("Retry-After"))
                if wait > 60:
                    print(f"probe: server asked to wait {wait:.0f}s; stopping", file=sys.stderr)
                    break
                time.sleep(wait)
                continue
        except Exception as e:  # network error: record, do not guess
            cache[u] = {"status": 0, "error": type(e).__name__}
        if i % 25 == 0:
            print(f"probe {i + 1}/{len(todo)}", file=sys.stderr)
        time.sleep(1 / rate)
    json.dump(cache, open(path, "w"), indent=1)
    return {u: cache[u] for u in eligible if u in cache}


def status_label(pr: dict, classify) -> str:
    st = pr["status"]
    if st == 200:
        if pr.get("non_html"):
            return "200-non-html"
        if pr.get("noindex"):
            return "200-noindex"
        return "200-unverified" if pr.get("uncertain") else "200-not-linked"
    if st in (301, 302, 303, 307, 308):
        loc = norm(pr.get("location") or "", pr.get("url"))
        ok, reason = classify(loc) if loc else (None, "not-crawled")
        unknown = "uncrawled-target" if reason == "not-crawled" else "unverified-target"
        return f"{st}->" + ("indexable" if ok else "non-indexable" if ok is False else unknown)
    return str(st) if st else f"error:{pr.get('error')}"


def cmd_analyse(a):
    run = a.run_dir
    out_dir = a.out or os.path.join(run, "discovery-controls")
    os.makedirs(out_dir, exist_ok=True)
    origin = a.origin.rstrip("/")
    site_hosts = {host_of(origin)} | {h.strip().lower() for h in (a.site_hosts or "").split(",") if h.strip()}
    rp = load_robots(run, origin)

    have_robots = os.path.exists(os.path.join(run, "robots.txt"))
    meta_path = os.path.join(run, "robots-meta.json")
    robots_status = json.load(open(meta_path)).get("status") if os.path.exists(meta_path) else 200
    # RFC 9309: 4xx means allow-all (valid evidence); 5xx or unreachable means disallow-all
    robots_unreadable = have_robots and not (robots_status == 200 or 400 <= (robots_status or 0) < 500)

    def robots_ok(u: str) -> bool:
        # RobotFileParser applies the Googlebot group when there is one, else the * group.
        # Without a snapshot only the crawl's own robots decision is used (see classify).
        if robots_unreadable:
            return False
        return rp.can_fetch("Googlebot", u) if have_robots else True

    robots_disagree = 0

    # ---- IM / Google evidence: only rows for this site, checked before the slow passes
    im = {}
    im_foreign = 0
    im_path = os.path.join(run, "im-urls.jsonl")
    if os.path.exists(im_path):
        with open(im_path) as f:
            for line in f:
                r = json.loads(line)
                u = norm(r.get("url"))
                if u and host_of(u) in site_hosts:
                    im[u] = r
                else:
                    im_foreign += 1
    if im_foreign and not im:
        sys.exit(
            f"{im_path}: none of the {im_foreign} inspection rows is on {', '.join(sorted(site_hosts))}. "
            "Wrong Index Monitor property, --origin or --site-hosts?"
        )

    # ---- pass 1: page states
    pages: dict[str, dict] = {}  # keyed by requested URL
    redirect_to: dict[str, str] = {}  # requested -> final
    leaks = collections.defaultdict(set)  # url -> set of (where, source)
    edges = []  # (source, target, mechanism, extra)
    summary_rec = None
    self_canon_noindex = set()
    external_targets = collections.Counter()
    n_html = 0
    unscoped_robots = 0
    ambiguous_robots = 0
    processed_docs = set()
    deferred_aliases = []  # documents reached through a redirect; used only if never fetched directly

    def process_doc(d, fin, st, ex):
        nonlocal n_html, unscoped_robots, ambiguous_robots
        processed_docs.add(fin)
        n_html += 1
        unscoped_robots += not google_robots(ex)[1]
        ambiguous_robots += None in (google_directive(ex, "noindex"), google_directive(ex, "nofollow"))
        follow_state = link_follow_states(d, fin)
        for lk in d.get("discovered_links") or []:
            t = norm(lk.get("href"), fin)
            if not t or host_of(t) not in site_hosts or t == fin:
                continue
            extra = {"module": module_of(lk.get("xpath")), "anchor": (lk.get("anchor_text") or "")[:80]}
            edges.append((fin, t, follow_state(t), extra))
        if st["canonical"] and st["canonical"] != fin and host_of(st["canonical"]) not in site_hosts:
            external_targets["canonical"] += 1
        elif st["canonical"] and st["canonical"] != fin:
            edges.append((fin, st["canonical"], "canonical", {}))
        elif st["canonical"] and st["noindex"]:
            self_canon_noindex.add(fin)
        for hl in ex.get("hreflang_links") or []:
            t = norm(hl.get("href"), fin)
            if t and t != fin and host_of(t) not in site_hosts:
                external_targets["hreflang"] += 1
            elif t and t != fin:
                edges.append((fin, t, "hreflang", {"lang": hl.get("hreflang"), "src": hl.get("source")}))
        raw = d.get("raw_html") or ""
        if raw and not a.no_leak_scan:
            for u, where in leaked_urls(raw, fin, site_hosts):
                if u != fin:
                    leaks[u].add((where, fin))

    with open(a.crawl) as f:
        for line in f:
            d = json.loads(line)
            if d.get("__type") == "summary":
                summary_rec = d
                continue
            req = norm(d.get("requested_url"))
            fin = norm(d.get("final_url")) or req
            ex = d.get("extracted") or {}
            ctype = (d.get("content_type") or "").split(";")[0].strip().lower()
            chain = d.get("redirect_chain") or []
            crawl_robots = d.get("allowed_by_robots")
            if have_robots and (
                crawl_robots is False and robots_ok(req) or crawl_robots is True and not robots_ok(req)
            ):
                robots_disagree += 1
            st = {
                "status": d.get("status"),
                "final": fin,
                "ctype": ctype,
                "chain_len": len(chain),
                "noindex": google_directive(ex, "noindex"),
                "canonical": norm(ex.get("canonical") or ex.get("x_canonical"), fin),
                "crawl_blocked": crawl_robots is False,
                "skip": d.get("skip_reason"),
            }
            if fin and fin != req:
                redirect_to[req] = fin
                pages[req] = {
                    "status": (chain[0].get("status") if chain and isinstance(chain[0], dict) else 301),
                    "final": fin,
                    "ctype": "",
                    "noindex": False,
                    "canonical": None,
                    "crawl_blocked": crawl_robots is False,
                    "skip": None,
                    "chain_len": len(chain),
                }
                edges.append((req, fin, "redirect", {"hops": len(chain)}))
                # the final document's own state; robots for it is judged on its own URL
                if fin not in pages or fin in redirect_to:
                    pages[fin] = dict(st, chain_len=0, crawl_blocked=False)
            else:
                pages[req] = st
            if ctype != "text/html" or not ex or fin in processed_docs:
                continue
            if fin != req:
                deferred_aliases.append((d, fin, st, ex))
            else:
                process_doc(d, fin, st, ex)
    for d, fin, st, ex in deferred_aliases:
        if fin not in processed_docs:
            process_doc(d, fin, st, ex)
    del deferred_aliases

    schema = (summary_rec or {}).get("schema_version")
    if schema not in KNOWN_SCHEMAS:
        print(
            f"warning: unknown crawl artifact schema {schema!r} (expected one of {', '.join(KNOWN_SCHEMAS)}); "
            "check the results",
            file=sys.stderr,
        )

    # sitemap entries
    sm_path = os.path.join(run, "sitemap-urls.tsv")
    sitemap_urls = {}
    if os.path.exists(sm_path):
        for r in csv.DictReader(open(sm_path), delimiter="\t"):
            u = norm(r["url"])
            if u and host_of(u) not in site_hosts:
                external_targets["sitemap"] += 1
            elif u:
                sitemap_urls[u] = r["sitemap"]
                edges.append(("(sitemap) " + r["sitemap"], u, "sitemap", {}))

    # ---- classify any URL
    def classify(u: str) -> tuple[bool | None, str]:
        """Return (indexable, reason). None = not observed."""
        st = pages.get(u)
        # The crawl's robots decision is for its own user agent: on the origin, the snapshot's
        # Googlebot rules replace it.
        crawl_blocked = bool(st and st.get("crawl_blocked"))
        snapshot_applies = have_robots and host_of(u) == host_of(origin)
        if not robots_ok(u) or (crawl_blocked and not snapshot_applies):
            return False, "blocked-robots"
        if st is None or (crawl_blocked and not st["status"]):
            return None, "not-crawled"
        if u in redirect_to:
            return False, "redirect"
        s = st["status"] or 0
        if s >= 400 or s == 0:
            return False, f"status-{s}"
        if s >= 300:
            return False, "redirect"
        if st["ctype"] and st["ctype"] != "text/html":
            return True, "non-html"  # files are not the subject here; not counted as a problem
        if st["noindex"]:
            return False, "noindex"
        if st["canonical"] and st["canonical"] != u:
            return False, "canonicalised"
        if st["noindex"] is None:
            return None, "noindex-unknown"
        return True, "indexable"

    states = {u: classify(u) for u in pages}

    # ---- violations by mechanism
    mech_rows = collections.defaultdict(list)
    exposed = collections.defaultdict(set)  # mechanism -> target URLs
    for src, tgt, mech, extra in edges:
        ok, reason = states.get(tgt) or classify(tgt)
        exposed[mech].add(tgt)
        if ok is False:
            mech_rows[mech].append((src, tgt, reason, extra))

    # link patterns: group crawlable link edges to non-indexable targets
    PAGINATION = re.compile(r"/page/\d+/?$|[?&](page|p|pg|paged|offset|start)=\d+", re.I)
    pat = collections.defaultdict(
        lambda: {
            "follow": collections.Counter(),
            "edges": 0,
            "sources": set(),
            "targets": set(),
            "reasons": collections.Counter(),
            "anchors": collections.Counter(),
            "example": None,
            "paginated": 0,
        }
    )
    link_rows = [(m, row) for m in ("link", "link-nofollow", "link-unknown") for row in mech_rows[m]]
    for mech, (src, tgt, reason, extra) in link_rows:
        key = (section(src), extra.get("module", "?"), target_pattern(tgt))
        g = pat[key]
        g["edges"] += 1
        g["follow"][{"link": "followed", "link-nofollow": "nofollow", "link-unknown": "unknown"}[mech]] += 1
        g["sources"].add(src)
        g["targets"].add(tgt)
        g["reasons"][reason] += 1
        g["paginated"] += bool(PAGINATION.search(tgt))
        g["anchors"][extra.get("anchor", "")] += 1
        g["example"] = g["example"] or (src, tgt)

    def suggest(g: dict, tgt_pat: str) -> str:
        reasons = g["reasons"]
        top = reasons.most_common(1)[0][0]
        if top in ("noindex", "canonicalised") and g["paginated"] * 2 > g["edges"]:
            return (
                "pagination: either make page 2+ indexable with a self-canonical, or keep noindex and make sure "
                "every item it lists is linked from an indexable page or the sitemap; do not mask pagination "
                "unless deep items have another path"
            )
        if top == "redirect":
            return "replace: point href at the redirect destination"
        if top.startswith("status-4") or top.startswith("status-5"):
            return "remove or replace: link to a live indexable page"
        if top == "canonicalised":
            return "replace: link the canonical URL instead"
        if "?" in tgt_pat or top == "blocked-robots":
            return "mask: GET form / button (URL must leave the HTML); or remove if unused"
        return "decide: remove if unused, replace with an indexable page, or mask via resolver form"

    # unique link edges (dedupe same src->tgt)
    link_pairs = {(s, t) for s, t, m, _ in edges if m == "link"}
    bad_link_pairs = {(s, t) for s, t, _, _ in mech_rows["link"]}

    # indexable pages whose only followed inlinks come from non-indexable pages: masking or removing
    # those links (pagination especially) would leave them reachable only through the sitemap, or not at all.
    # A link of unknown follow state can neither prove nor rule that out, so it is counted separately.
    unknown_pairs = {(s, t) for s, t, m, _ in edges if m == "link-unknown"} - link_pairs
    inl = collections.defaultdict(set)
    for s_, t in link_pairs:
        inl[t].add(s_)
    unknown_inl = collections.defaultdict(set)
    for s_, t in unknown_pairs:
        unknown_inl[t].add(s_)
    only_via_nonidx = []
    undetermined = 0
    for t in set(inl) | set(unknown_inl):
        srcs = inl.get(t, set())
        ok_t = (states.get(t) or classify(t))[1] == "indexable"
        source_states = [(states.get(x) or classify(x))[0] for x in srcs]
        if not ok_t or any(source_states):
            continue
        if t in unknown_inl or None in source_states:
            undetermined += 1
        else:
            only_via_nonidx.append((t, len(srcs), t in sitemap_urls, sorted(srcs)[0]))
    only_via_nonidx.sort()

    # ---- leaks of non-indexable URLs outside href
    leak_rows = []
    for u, hits in leaks.items():
        ok, reason = states.get(u) or classify(u)
        if ok is False or not any(u in exposed.get(m, ()) for m in ("link", "link-nofollow", "link-unknown")):
            wheres = collections.Counter(w for w, _ in hits)
            leak_rows.append(
                (
                    u,
                    reason,
                    len({s for _, s in hits}),
                    ";".join(f"{k}:{v}" for k, v in wheres.most_common()),
                    next(iter(hits))[1],
                )
            )
    leak_rows.sort(key=lambda r: -r[2])

    # ---- Google side join
    g_rows = []
    cov = collections.Counter()
    for u, r in im.items():
        c = (r.get("coverage_state") or "").strip() or "(not yet inspected)"
        cov[c] += 1
        ok, reason = states.get(u) or classify(u)
        diag = r.get("diag") or {}
        refs = diag.get("referring_urls") or []
        mechs = sorted({m for m, s in exposed.items() if u in s})
        g_rows.append(
            {
                "url": u,
                "coverage_state": c,
                "crawl_state": reason,
                "crawl_indexable": "" if ok is None else ok,
                "exposed_by": "+".join(mechs) or "not-observed",
                "in_sitemap": u in sitemap_urls,
                "google_referring_urls": " ".join(refs[:5]),
                "google_sitemaps": " ".join(diag.get("sitemaps") or []),
                "google_canonical": diag.get("google_canonical") or "",
                "last_crawl_time": diag.get("last_crawl_time") or r.get("last_crawl_time") or "",
            }
        )
    OK_OR_UNKNOWN = (
        "Submitted and indexed",
        "Indexed, not submitted in sitemap",
        "(not yet inspected)",
        "URL is unknown to Google",
    )
    google_problem = [g for g in g_rows if g["coverage_state"] not in OK_OR_UNKNOWN]
    # URLs Google knows about that the crawl never fetched: what do they return today?
    probe_targets = [
        g["url"]
        for g in g_rows
        if g["crawl_state"] == "not-crawled"
        and g["coverage_state"] not in ("URL is unknown to Google", "(not yet inspected)")
    ]
    live = (
        probe_status(
            run, probe_targets, a.probe_limit, a.probe_rate, lambda u: u.startswith(origin + "/") and robots_ok(u)
        )
        if a.probe_limit and have_robots and not robots_unreadable
        else {}
    )
    probe_set = set(probe_targets)
    for g in g_rows:
        pr = live.get(g["url"])
        g["live_status"] = "" if not pr else str(pr["status"])
        g["live_location"] = "" if not pr else (pr.get("location") or "")
        if pr:
            g["crawl_state"] = f"not-crawled/{status_label(dict(pr, url=g['url']), classify)}"
        elif g["url"] in probe_set:
            g["crawl_state"] = "not-crawled/not-probed"
    stale_tracking = sum(
        1
        for g in g_rows
        if g["crawl_state"] == "not-crawled"
        and g["exposed_by"] == "not-observed"
        and g["coverage_state"] == "URL is unknown to Google"
    )

    # ---- write outputs
    def wcsv(name, header, rows):
        with open(os.path.join(out_dir, name), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)

    wcsv(
        "link-patterns.csv",
        [
            "source_section",
            "module_xpath",
            "target_pattern",
            "edges",
            "source_pages",
            "distinct_targets",
            "target_reasons",
            "top_anchors",
            "candidate_action",
            "example_source",
            "example_target",
            "follow_states",
        ],
        sorted(
            (
                [
                    k[0],
                    k[1],
                    k[2],
                    g["edges"],
                    len(g["sources"]),
                    len(g["targets"]),
                    "; ".join(f"{r}:{n}" for r, n in g["reasons"].most_common()),
                    " | ".join(a for a, _ in g["anchors"].most_common(3)),
                    suggest(g, k[2]),
                    g["example"][0],
                    g["example"][1],
                    "; ".join(f"{r}:{n}" for r, n in g["follow"].most_common()),
                ]
                for k, g in pat.items()
            ),
            key=lambda r: -r[3],
        ),
    )
    for mech in ("link", "link-nofollow", "link-unknown", "canonical", "hreflang", "redirect", "sitemap"):
        rows = mech_rows.get(mech, [])
        wcsv(
            f"{mech}-to-nonindexable.csv",
            ["source", "target", "target_reason", "detail"],
            [(s, t, r, json.dumps(e) if e else "") for s, t, r, e in rows],
        )
    wcsv(
        "indexable-only-via-nonindexable.csv",
        ["url", "inlinking_pages", "in_sitemap", "example_source"],
        only_via_nonidx,
    )
    wcsv("urls-outside-href.csv", ["url", "crawl_state", "pages_containing", "where", "example_page"], leak_rows)
    if g_rows:
        wcsv("google-join.csv", list(g_rows[0].keys()), [list(g.values()) for g in g_rows])

    # surface metrics
    surface = set().union(*exposed.values()) if exposed else set()
    surface_states = collections.Counter((states.get(u) or classify(u))[1] for u in surface)
    nonidx_surface = {u for u in surface if (states.get(u) or classify(u))[0] is False}
    by_mech_nonidx = {m: len({t for _, t, _, _ in mech_rows.get(m, [])}) for m in exposed}
    summary = {
        "origin": origin,
        "crawl_artifact": os.path.abspath(a.crawl),
        "crawl_run_id": (summary_rec or {}).get("run_id"),
        "crawl_status": (summary_rec or {}).get("crawl_run_status"),
        "crawl_artifact_schema": schema,
        "crawl_artifact_schema_known": schema in KNOWN_SCHEMAS,
        "pages_fetched": len(pages),
        "html_pages": n_html,
        "page_states": dict(collections.Counter(s[1] for s in states.values())),
        "discovery_surface_urls": len(surface),
        "discovery_surface_states": dict(surface_states),
        "nonindexable_share_of_surface": round(len(nonidx_surface) / len(surface), 4) if surface else None,
        "exposed_urls_by_mechanism": {m: len(s) for m, s in exposed.items()},
        "nonindexable_urls_by_mechanism": by_mech_nonidx,
        "unique_followed_link_pairs": len(link_pairs),
        "unique_followed_link_pairs_to_nonindexable": len(bad_link_pairs),
        "unique_unknown_follow_link_pairs": len(unknown_pairs),
        "link_patterns": len(pat),
        "indexable_only_linked_from_nonindexable": len(only_via_nonidx),
        "indexable_only_linked_from_nonindexable_not_in_sitemap": sum(1 for r in only_via_nonidx if not r[2]),
        "indexable_inlinks_undetermined_by_unknown_follow_state": undetermined,
        "urls_outside_href_nonindexable_or_unlinked": len(leak_rows),
        "sitemap_entries": len(sitemap_urls),
        "noindex_pages_with_self_canonical": len(self_canon_noindex),
        "external_targets_excluded": dict(external_targets),
        "robots_crawl_vs_snapshot_disagreements": robots_disagree,
        "inputs": {
            "pages_without_scoped_robots_evidence": unscoped_robots,
            "pages_with_ambiguous_robots_directives": ambiguous_robots,
            "robots_snapshot": have_robots,
            "robots_status": robots_status,
            "sitemap_snapshot": os.path.exists(sm_path),
            "index_monitor": bool(im),
            "leak_scan": not a.no_leak_scan,
            "index_monitor_rows_excluded_other_host": im_foreign,
            "probe_targets": len(probe_targets),
            "probed": len(live),
        },
        "google": {
            "tracked_urls": len(im),
            "coverage": dict(cov.most_common()),
            "not_indexed_rows": len(google_problem),
            "known_to_google_not_crawled_probed": len(live),
            "tracked_unknown_to_google_and_not_exposed": stale_tracking,
        }
        if im
        else None,
    }
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)

    # Google: not-indexed URLs grouped by coverage and by how the crawl exposes them
    g_matrix = collections.Counter((g["coverage_state"], g["exposed_by"], g["crawl_state"]) for g in google_problem)
    g_ref_mech = collections.Counter()
    for g in google_problem:
        for ref in g["google_referring_urls"].split():
            rs = norm(ref)
            g_ref_mech["internal" if rs and host_of(rs) in site_hosts else "external"] += 1

    write_report(
        out_dir, summary, pat, suggest, mech_rows, leak_rows, g_matrix, google_problem, g_ref_mech, sitemap_urls, a.top
    )
    print(json.dumps(summary, indent=1))
    print(f"\nreport: {os.path.join(out_dir, 'report.md')}")


def write_report(
    out_dir, s, pat, suggest, mech_rows, leak_rows, g_matrix, google_problem, g_ref_mech, sitemap_urls, top
):
    L = []
    p = L.append
    p(f"# URL discovery controls: {s['origin']}\n")
    p(
        f"Crawl `{s['crawl_run_id']}` ({s['crawl_status']}), {s['pages_fetched']} URLs fetched, "
        f"{s['html_pages']} HTML pages. Raw HTML only unless the crawl used `--js`.\n"
    )
    i = s["inputs"]
    p(
        f"Inputs: robots.txt snapshot {'yes' if i['robots_snapshot'] else 'NO'}, sitemap snapshot "
        f"{'yes' if i['sitemap_snapshot'] else 'NO'}, Index Monitor {'yes' if i['index_monitor'] else 'NO'}, "
        f"outside-href scan {'yes' if i['leak_scan'] else 'no'}; status probe {i['probed']} of {i['probe_targets']} "
        f"Google-known uncrawled URLs. Crawl/robots.txt disagreements: {s['robots_crawl_vs_snapshot_disagreements']}. "
        f"External canonical/hreflang/sitemap targets excluded: {s['external_targets_excluded'] or 'none'}.\n"
    )
    if i["index_monitor"]:
        p(f"Index Monitor rows excluded as not on this site: {i['index_monitor_rows_excluded_other_host']}.\n")
    if i["pages_without_scoped_robots_evidence"]:
        p(
            f"**{i['pages_without_scoped_robots_evidence']} HTML pages have no per-bot robots evidence in the artifact.** "
            "Their noindex and nofollow come from the flattened fields, which include other bots' directives.\n"
        )
    if i["pages_with_ambiguous_robots_directives"]:
        p(
            f"**{i['pages_with_ambiguous_robots_directives']} HTML pages have an ambiguous X-Robots-Tag.** A comma-joined "
            "value names another bot, so a later noindex or nofollow may or may not apply to Google. Such a noindex "
            "shows as `noindex-unknown` (not counted either way) and such a nofollow makes links unknown.\n"
        )
    if not s["crawl_artifact_schema_known"]:
        p(f"**Unknown crawl artifact schema `{s['crawl_artifact_schema']}`: check these results.**\n")
    if s["crawl_status"] != "complete":
        p("**The crawl did not complete cleanly: every absence below is weaker evidence.**\n")
    p("## Discovery surface\n")
    p(
        f"Distinct same-site URLs the site exposes to crawlers through any mechanism: **{s['discovery_surface_urls']}**. "
        f"Non-indexable share: **{(s['nonindexable_share_of_surface'] or 0) * 100:.1f}%**.\n"
    )
    p("| Mechanism | URLs exposed | of which non-indexable |\n|---|---:|---:|")
    for m, n in sorted(s["exposed_urls_by_mechanism"].items(), key=lambda x: -x[1]):
        p(f"| {m} | {n} | {s['nonindexable_urls_by_mechanism'].get(m, 0)} |")
    p("")
    p(
        "Surface by state: "
        + ", ".join(f"{k} {v}" for k, v in sorted(s["discovery_surface_states"].items(), key=lambda x: -x[1]))
        + "\n"
    )
    p(
        f"Followed internal link pairs: {s['unique_followed_link_pairs']}, of which to non-indexable URLs: "
        f"**{s['unique_followed_link_pairs_to_nonindexable']}**.\n"
    )

    unknown = s["unique_unknown_follow_link_pairs"]
    if unknown:
        p(
            f"**Follow state is unknown for {unknown} link pairs** (the saved HTML or robots header cannot settle them). They are not "
            "counted as followed; see `link-unknown-to-nonindexable.csv`. "
            f"{s['indexable_inlinks_undetermined_by_unknown_follow_state']} indexable pages cannot be judged in the "
            "next paragraph because of them.\n"
        )
    else:
        p("Follow state was determined for every link pair, from the saved HTML and page-level robots directives.\n")
    p(
        f"Indexable pages whose only followed inlinks come from non-indexable pages: "
        f"**{s['indexable_only_linked_from_nonindexable']}** ({s['indexable_only_linked_from_nonindexable_not_in_sitemap']} "
        "of them not in the sitemap either). These lose every observed followed inlink if links on non-indexable pages are removed or masked "
        "(the sitemap column shows which keep a sitemap path; a partial crawl can under-count inlinks); "
        "see `indexable-only-via-nonindexable.csv`.\n"
    )
    p("## Internal link patterns feeding non-indexable URLs\n")
    p(
        "Each row is one template module (source section + de-indexed XPath) linking to one target pattern. "
        "Candidate actions follow the remove / replace / mask order; check click data before removing anything.\n"
    )
    rows = sorted(pat.items(), key=lambda kv: -kv[1]["edges"])[:top]
    if rows:
        p(
            "| Source section | Module (XPath) | Target pattern | Edges | Targets | Reasons | Candidate action |\n|---|---|---|---:|---:|---|---|"
        )
        for (sec, mod, tp), g in rows:
            mod_short = mod if len(mod) < 70 else "…" + mod[-68:]
            p(
                f"| `{sec}` | `{mod_short}` | `{tp}` | {g['edges']} | {len(g['targets'])} | "
                f"{', '.join(f'{r} {n}' for r, n in g['reasons'].most_common(3))} | {suggest(g, tp)} |"
            )
    else:
        p("None found.")
    p("")

    for mech, title in (
        ("sitemap", "XML sitemap entries that are not indexable"),
        ("canonical", "Canonical tags pointing at non-indexable URLs"),
        ("hreflang", "hreflang annotations pointing at non-indexable URLs"),
        ("redirect", "Redirects landing on non-indexable URLs"),
        ("link-nofollow", "nofollow links to non-indexable URLs (still a discovery hint)"),
        ("link-unknown", "Links of unknown follow state to non-indexable URLs"),
    ):
        rows = mech_rows.get(mech, [])
        p(f"## {title}: {len(rows)}\n")
        reasons = collections.Counter(r for _, _, r, _ in rows)
        if rows:
            p("By reason: " + ", ".join(f"{k} {v}" for k, v in reasons.most_common()) + "\n")
            for s_, t, r, _ in rows[:10]:
                p(f"- `{t}` ({r}) ← {s_}")
            p("")
    p(f"## URLs left in the HTML outside href: {len(leak_rows)}\n")
    p(
        "Non-indexable (or otherwise unlinked) same-site URLs found in `data-*` attributes, inline handlers, form "
        "values or inline scripts. Moving a URL out of `href` does not hide it; Google has been seen discovering such "
        "URLs. Proper masking removes the URL from raw and rendered HTML.\n"
    )
    for u, reason, n, where, ex in leak_rows[:15]:
        p(f"- `{u}` ({reason}) on {n} pages via {where}")
    p("")
    if s.get("google"):
        gg = s["google"]
        p("## What Google reports (Index Monitor URL Inspection)\n")
        p(f"Tracked URLs: {gg['tracked_urls']}. This is the tracked set, not the full GSC Page Indexing report.\n")
        p("| Coverage state | URLs |\n|---|---:|")
        for k, v in gg["coverage"].items():
            p(f"| {k} | {v} |")
        p("")
        p("Not-indexed URLs by how the current crawl still exposes them:\n")
        p("| Coverage state | Exposed by (this crawl) | State today | URLs |\n|---|---|---|---:|")
        for (c, e, st), n in g_matrix.most_common(30):
            p(f"| {c} | {e} | {st} | {n} |")
        p("")
        p(
            "`not-observed` means no edge to the URL was seen in the inputs supplied (this crawl, the sitemap snapshot). "
            "If those inputs are complete, Google knows it from history, external links or an old sitemap, and once "
            "the probe has verified its current status it may want a status decision (301 to an indexable "
            "equivalent, or 410) rather than link work. It is absence of evidence, not "
            "proof: check the inputs line at the top before retiring anything. `State today` shows a direct status probe (no redirects followed) "
            "where one ran; `not-probed`, `200-unverified` and `error:` rows have no verified status and get no disposition until checked.\n"
        )
        if gg.get("tracked_unknown_to_google_and_not_exposed"):
            p(
                f"{gg['tracked_unknown_to_google_and_not_exposed']} tracked URLs are unknown to Google and not observed in "
                "this crawl or sitemap: Google never discovered them, so there is nothing to clean up on Google's side; consider "
                "suppressing them in Index Monitor.\n"
            )
        if g_ref_mech:
            p("Google's referring URLs for those rows: " + ", ".join(f"{k} {v}" for k, v in g_ref_mech.items()) + "\n")
    with open(os.path.join(out_dir, "report.md"), "w") as f:
        f.write("\n".join(L) + "\n")


# ---------------------------------------------------------------- cli
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("snapshot", help="fetch robots.txt and sitemaps into the run folder")
    p.add_argument("--origin", required=True)
    p.add_argument("--run-dir", required=True)
    p.set_defaults(fn=cmd_snapshot)
    p = sp.add_parser("im-pull", help="fetch Index Monitor URL Inspection records")
    p.add_argument("--property-id", type=int, required=True)
    p.add_argument("--run-dir", required=True)
    p.set_defaults(fn=cmd_im_pull)
    p = sp.add_parser("analyse", help="build the discovery-controls report")
    p.add_argument("--origin", required=True)
    p.add_argument("--run-dir", required=True)
    p.add_argument("--crawl", required=True, help="crawler_cli --save-to NDJSON artifact")
    p.add_argument("--site-hosts", help="extra hostnames that count as same-site, comma-separated")
    p.add_argument("--out", help="output folder (default <run-dir>/discovery-controls)")
    p.add_argument("--top", type=int, default=40, help="link patterns shown in report.md")
    p.add_argument("--no-leak-scan", action="store_true", help="skip the URLs-outside-href scan of raw HTML")
    p.add_argument(
        "--probe-limit",
        type=int,
        default=1000,
        help="max Google-known, uncrawled URLs to status-probe (0 disables); cached in the run dir",
    )
    p.add_argument("--probe-rate", type=float, default=2.0, help="probe requests per second")
    p.set_defaults(fn=cmd_analyse)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
