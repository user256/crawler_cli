from __future__ import annotations

import os
from typing import Iterable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from .models import DiscoveredLink, ExtractedContent, HreflangLink, RobotsDirectives
from .schema import _PARSER, extract_schema_data


def parse_html(html: str) -> BeautifulSoup:
    """Parse *html* with the fastest available parser (lxml if installed).

    Call once per page and pass the result to ``extract_page_data`` and
    ``extract_links`` via their ``soup=`` parameter to avoid duplicate parses
    (ticket-060).
    """
    return BeautifulSoup(html, _PARSER)


def _header_map(headers: dict[str, str]) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


def _parse_directives(raw_values: Iterable[str]) -> RobotsDirectives:
    directives: list[str] = []
    for value in raw_values:
        if not value:
            continue
        for token in value.split(","):
            normalized = token.strip().lower()
            if normalized:
                directives.append(normalized)
    return RobotsDirectives(
        noindex="noindex" in directives,
        nofollow="nofollow" in directives,
        raw=directives,
    )


def _rel_tokens(value: object) -> list[str]:
    if isinstance(value, str):
        return [token.strip().lower() for token in value.split() if token.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(token).strip().lower() for token in value if str(token).strip()]
    return []


def _extract_header_hreflang(headers: dict[str, str], base_url: str) -> list[HreflangLink]:
    link_header = _header_map(headers).get("link")
    if not link_header:
        return []

    hreflangs: list[HreflangLink] = []
    for chunk in link_header.split(","):
        parts = [part.strip() for part in chunk.split(";") if part.strip()]
        if not parts or not parts[0].startswith("<") or not parts[0].endswith(">"):
            continue
        href = parts[0][1:-1]
        attrs: dict[str, str] = {}
        for part in parts[1:]:
            if "=" in part:
                key, value = part.split("=", 1)
                attrs[key.strip().lower()] = value.strip().strip('"')
        if attrs.get("rel", "").lower() != "alternate":
            continue
        hreflang = attrs.get("hreflang")
        if hreflang:
            hreflangs.append(
                HreflangLink(
                    hreflang=hreflang.lower(),
                    href=urljoin(base_url, href),
                    source="http_header",
                )
            )
    return hreflangs


def extract_page_data(
    html: str,
    base_url: str,
    headers: dict[str, str],
    *,
    soup: BeautifulSoup | None = None,
) -> ExtractedContent:
    """Extract SEO metadata from *html*.

    Pass a pre-parsed *soup* to avoid a redundant parse (ticket-060).
    """
    if soup is None:
        soup = BeautifulSoup(html, _PARSER)
    header_values = _header_map(headers)

    title = soup.title.string.strip() if soup.title and soup.title.string else None
    meta_description = None
    meta_description_tag = soup.find("meta", attrs={"name": lambda value: value and value.lower() == "description"})
    if meta_description_tag and meta_description_tag.get("content"):
        meta_description = meta_description_tag["content"].strip() or None

    meta_robots_values = [
        tag.get("content", "")
        for tag in soup.find_all(
            "meta",
            attrs={"name": lambda value: value and value.lower() in {"robots", "googlebot", "bingbot"}},
        )
    ]
    meta_robots = _parse_directives(meta_robots_values)
    x_robots_tag = _parse_directives([header_values.get("x-robots-tag", "")])

    canonical = None
    canonical_tag = soup.find("link", attrs={"rel": lambda value: "canonical" in _rel_tokens(value)})
    if canonical_tag and canonical_tag.get("href"):
        canonical = urljoin(base_url, canonical_tag["href"].strip())

    x_canonical = header_values.get("x-canonical")
    if x_canonical:
        x_canonical = urljoin(base_url, x_canonical.strip())

    # AMP variant edge (ticket 103): mirror the canonical extraction for
    # <link rel="amphtml" href=...>.  This is the authoritative page->AMP
    # pairing signal and was previously dropped at extraction time.
    amphtml = None
    amphtml_tag = soup.find("link", attrs={"rel": lambda value: "amphtml" in _rel_tokens(value)})
    if amphtml_tag and amphtml_tag.get("href"):
        amphtml = urljoin(base_url, amphtml_tag["href"].strip())

    hreflang_links = _extract_header_hreflang(headers, base_url)
    for link in soup.find_all("link", href=True):
        rel = _rel_tokens(link.get("rel"))
        if "alternate" not in rel:
            continue
        hreflang = link.get("hreflang")
        if hreflang:
            hreflang_links.append(
                HreflangLink(
                    hreflang=hreflang.lower(),
                    href=urljoin(base_url, link["href"].strip()),
                    source="html_head",
                )
            )

    headings = {
        "h1": [node.get_text(" ", strip=True) for node in soup.find_all("h1") if node.get_text(" ", strip=True)],
        "h2": [node.get_text(" ", strip=True) for node in soup.find_all("h2") if node.get_text(" ", strip=True)],
    }
    text = soup.get_text(" ", strip=True)
    words = [token for token in text.split() if token]

    return ExtractedContent(
        title=title,
        meta_description=meta_description,
        meta_robots=meta_robots,
        x_robots_tag=x_robots_tag,
        canonical=canonical,
        x_canonical=x_canonical,
        amphtml=amphtml,
        hreflang_links=hreflang_links,
        html_lang=soup.html.get("lang") if soup.html else None,
        headings=headings,
        text=text,
        word_count=len(words),
        metadata={
            "meta_names": sorted(
                {tag.get("name", "").strip().lower() for tag in soup.find_all("meta") if tag.get("name")}
            ),
        },
        schema_data=extract_schema_data(html, base_url, soup=soup),
    )


def generate_xpath(element: Tag) -> str:
    path: list[str] = []
    current: Tag | None = element
    while current and current.name:
        tag = current.name
        if current.parent:
            siblings = [s for s in current.parent.find_all(tag, recursive=False) if s.name == tag]
            if len(siblings) > 1:
                tag = f"{tag}[{siblings.index(current) + 1}]"
        path.insert(0, tag)
        current = current.parent if isinstance(current.parent, Tag) else None
    return "/" + "/".join(path) if path else ""


def _anchor_text_for_link(anchor: Tag, href: str) -> str | None:
    anchor_text = anchor.get_text(strip=True)
    if not anchor_text:
        img = anchor.find("img")
        if img:
            alt_text = img.get("alt", "").strip()
            if alt_text:
                anchor_text = f"[IMG: {alt_text}]"
            else:
                src = img.get("src", "")
                if src:
                    filename = os.path.basename(src)
                    if filename:
                        anchor_text = f"[IMG: {filename}]"
    if not anchor_text and anchor.get("title"):
        anchor_text = f"[TITLE: {anchor.get('title', '').strip()}]"
    if not anchor_text and anchor.get("aria-label"):
        anchor_text = f"[ARIA: {anchor.get('aria-label', '').strip()}]"
    if not anchor_text and href.startswith("#"):
        anchor_text = f"[ANCHOR: {href[1:]}]"
    return anchor_text or None


def extract_static_anchor_inventory(html: str, document_url: str) -> dict[str, object]:
    """Extract bounded static HTTP(S) destinations without changing crawl scope."""
    soup = parse_html(html)
    base = document_url
    base_tag = soup.find("base", href=True)

    # urllib's URL join/parser erase a syntactically present empty query. Portal
    # identity distinguishes it, so refusing completeness avoids a false green.
    def has_empty_query(value: str) -> bool:
        clean = value.strip().strip("".join(map(chr, range(0x21)))).translate(str.maketrans("", "", "\t\r\n"))
        return clean.split("#", 1)[0].endswith("?")

    try:
        if base_tag is not None:
            base = urljoin(document_url, str(base_tag.get("href", "")))
        parsed_base = urlparse(base)
        if (
            parsed_base.scheme not in {"http", "https"}
            or not parsed_base.hostname
            or any(ch.isspace() or ord(ch) < 32 for ch in parsed_base.hostname)
        ):
            raise ValueError("unsupported base")
        # urllib parses a malformed or out-of-range port lazily.
        _ = parsed_base.port
    except ValueError:
        return {
            "version": "static-anchor-inventory/1",
            "state": "partial",
            "reason": "invalid_base",
            "destinations": [],
            "extraction_cap": 5000,
            "truncated": True,
        }
    if has_empty_query(document_url) or (base_tag is not None and has_empty_query(str(base_tag.get("href", "")))):
        return {
            "version": "static-anchor-inventory/1",
            "state": "partial",
            "reason": "ambiguous_empty_query",
            "destinations": [],
            "extraction_cap": 5000,
            "truncated": True,
        }
    destinations: list[str] = []
    seen: set[str] = set()
    reason = None
    for anchor in soup.find_all("a", href=True):
        try:
            href = str(anchor.get("href", "")).strip()
            resolved = urljoin(base, href)
            parsed = urlparse(resolved)
            if parsed.scheme not in {"http", "https"}:
                continue
            if has_empty_query(href):
                reason = "ambiguous_empty_query"
                continue
            if not parsed.netloc or not parsed.hostname or any(ch.isspace() or ord(ch) < 32 for ch in parsed.hostname):
                reason = "invalid_destination"
                continue
            _ = parsed.port
            destination = parsed._replace(fragment="").geturl()
            if len(destination.encode("utf-8")) > 2048:
                reason = "destination_too_long"
                continue
            if destination in seen:
                continue
            if len(destinations) >= 5000:
                reason = "destination_cap"
                break
            seen.add(destination)
            destinations.append(destination)
        except (ValueError, UnicodeError):
            reason = "invalid_destination"
    return {
        "version": "static-anchor-inventory/1",
        "state": "partial" if reason else "complete",
        "reason": reason,
        "destinations": destinations,
        "extraction_cap": 5000,
        "truncated": reason is not None,
    }


def extract_links(
    html: str,
    base_url: str,
    *,
    same_host_only: bool = True,
    allowed_hosts: set[str] | None = None,
    soup: BeautifulSoup | None = None,
) -> list[DiscoveredLink]:
    """Return all http(s) links found in *html*.

    Pass a pre-parsed *soup* to avoid a redundant parse when the caller has
    already parsed the document (ticket-060).  Host filtering is kept minimal
    here so the engine remains the single scope authority (ticket-058).
    """
    if soup is None:
        soup = BeautifulSoup(html, _PARSER)
    base_host = urlparse(base_url).netloc.lower()
    # Build the effective host allowlist:
    # - same_host_only=False → no host filter at all (effective_allowed=None)
    # - same_host_only=True, no allowed_hosts → only the base host
    # - same_host_only=True, allowed_hosts given → base host + the extra set
    if not same_host_only:
        effective_allowed: set[str] | None = None
    elif allowed_hosts:
        effective_allowed = {base_host} | {h.lower() for h in allowed_hosts}
    else:
        effective_allowed = {base_host}
    links: list[DiscoveredLink] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        raw_href = anchor["href"].strip()
        original_href = urljoin(base_url, raw_href)
        parsed = urlparse(original_href)
        if parsed.scheme not in {"http", "https"}:
            continue
        link_host = parsed.netloc.lower()
        if effective_allowed is not None and link_host not in effective_allowed:
            continue
        normalized = parsed._replace(fragment="").geturl()
        if normalized in seen:
            continue
        seen.add(normalized)
        anchor_text = _anchor_text_for_link(anchor, raw_href)
        links.append(
            DiscoveredLink(
                href=normalized,
                anchor_text=anchor_text,
                xpath=generate_xpath(anchor),
                is_image=bool(anchor_text and anchor_text.startswith("[IMG:")),
                fragment=parsed.fragment or None,
                url_parameters=parsed.query or None,
                original_href=original_href,
            )
        )
    return links
