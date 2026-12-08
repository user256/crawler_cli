from __future__ import annotations

import hashlib
import re
from collections import Counter

from bs4 import BeautifulSoup


def normalize_html_for_hashing(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    # Remove common dynamic attributes so hashes stay stable across runs.
    for node in soup.find_all(True):
        for attr in list(node.attrs):
            if attr.lower().startswith(("data-", "nonce")):
                del node.attrs[attr]

    return " ".join(soup.get_text(" ", strip=True).split())


def sha256_hash(html: str) -> str:
    return sha256_of_normalized(normalize_html_for_hashing(html))


def sha256_of_normalized(normalized: str) -> str:
    """sha256 of text that is already normalized (e.g. after remapping).

    Split out from :func:`sha256_hash` so the compare tooling can re-hash
    remapped text without re-running the (expensive) HTML normalization, and
    without double-normalizing (ticket 122)."""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def simhash64(html: str) -> int:
    return simhash64_of_normalized(normalize_html_for_hashing(html))


def simhash64_of_normalized(normalized: str) -> int:
    """Simhash of already-normalized text; see :func:`sha256_of_normalized`."""
    tokens = re.findall(r"\w+", normalized.lower())
    if not tokens:
        return 0
    counts = Counter(tokens)
    vector = [0] * 64
    for token, weight in counts.items():
        digest = hashlib.md5(token.encode("utf-8")).digest()[:8]
        bits = int.from_bytes(digest, byteorder="big", signed=False)
        for i in range(64):
            vector[i] += weight if (bits >> i) & 1 else -weight

    fingerprint = 0
    for i, score in enumerate(vector):
        if score >= 0:
            fingerprint |= 1 << i
    return fingerprint


_UINT64 = 1 << 64
_INT63 = 1 << 63


def simhash_to_signed(value: int | None) -> int | None:
    """Map an unsigned 64-bit simhash into the signed range a PostgreSQL BIGINT
    can hold. Without this, fingerprints with the high bit set overflow int64."""
    if value is None:
        return None
    return value - _UINT64 if value >= _INT63 else value


def simhash_to_unsigned(value: int | None) -> int | None:
    """Inverse of :func:`simhash_to_signed`; recover the unsigned fingerprint so
    Hamming-distance comparisons stay consistent with :func:`simhash64`."""
    if value is None:
        return None
    return value + _UINT64 if value < 0 else value


def hamming64(a: int, b: int) -> int:
    """Bit distance between two 64-bit simhash fingerprints (ticket 122).

    Accepts values in either representation — the unsigned fingerprints that
    :func:`simhash64` returns, or the signed BIGINTs a PostgreSQL column hands
    back — by normalizing both through :func:`simhash_to_unsigned` first. This
    keeps distances consistent regardless of which side a fingerprint was loaded
    from, including the high-bit/sign-mapping edge (see the ticket-081 history).
    """
    # Inlined rather than routed through simhash_to_unsigned(), whose None-taking
    # signature previously forced an `assert` here — stripped under `python -O`
    # (ticket 123).
    ua = a + _UINT64 if a < 0 else a
    ub = b + _UINT64 if b < 0 else b
    return (ua ^ ub).bit_count()


# Near-duplicate detection (B12): hashing the whole page lets the shared
# template (header, mega-menu, footer, cookie banner) outweigh the content, so
# two different products on one theme hash to the same fingerprint. The main
# content fingerprint hashes only the page's primary content region, as word
# shingles so shared vocabulary alone does not make pages "near".
_MAIN_CONTENT_SELECTORS = ("main", "[role=main]", "article", "#MainContent", "#main-content", "#content")
_BOILERPLATE_TAGS = ("script", "style", "noscript", "template", "svg", "header", "nav", "footer", "aside", "form")
MAIN_CONTENT_SHINGLE_SIZE = 3


def main_content_text(html: str) -> str:
    """Normalised text of the page's primary content region.

    Picks the first of ``<main>``, ``[role=main]``, ``<article>`` or a common
    main-content id; falls back to ``<body>``. Header, navigation, footer,
    asides, forms and non-rendered content are removed either way.
    """
    soup = BeautifulSoup(html, "html.parser")
    region = None
    for selector in _MAIN_CONTENT_SELECTORS:
        region = soup.select_one(selector)
        if region is not None:
            break
    if region is None:
        region = soup.body or soup
    for tag in region.find_all(_BOILERPLATE_TAGS):
        tag.decompose()
    return " ".join(region.get_text(" ", strip=True).split())


def simhash64_shingles(normalized: str, size: int = MAIN_CONTENT_SHINGLE_SIZE) -> int:
    """Simhash over overlapping word shingles of already-normalised text."""
    words = re.findall(r"\w+", normalized.lower())
    if len(words) < size:
        return simhash64_of_normalized(normalized)
    shingles = [" ".join(words[i : i + size]) for i in range(len(words) - size + 1)]
    return simhash64_of_normalized_tokens(shingles)


def simhash64_of_normalized_tokens(tokens: list[str]) -> int:
    if not tokens:
        return 0
    counts = Counter(tokens)
    vector = [0] * 64
    for token, weight in counts.items():
        bits = int.from_bytes(hashlib.md5(token.encode("utf-8")).digest()[:8], byteorder="big", signed=False)
        for i in range(64):
            vector[i] += weight if (bits >> i) & 1 else -weight
    fingerprint = 0
    for i, score in enumerate(vector):
        if score >= 0:
            fingerprint |= 1 << i
    return fingerprint


def main_content_fingerprint(html: str) -> tuple[int, int]:
    """Return ``(simhash64, word_count)`` of the page's main content."""
    text = main_content_text(html)
    return simhash64_shingles(text), len(re.findall(r"\w+", text))
