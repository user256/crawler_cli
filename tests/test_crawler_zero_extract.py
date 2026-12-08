"""Regression tests for crawler-zero extraction fixes."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from crawler_cli.extract import _positive_int, extract_image_references


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1125", 1125),
        ("1125.0", 1125),
        (" 640 ", 640),
        ("100px", 100),
        ("0", None),
        ("", None),
        ("auto", None),
        (None, None),
    ],
)
def test_dimensions_parse_like_browsers(raw, expected):
    """B1: width="1125.0" is 1125 to a browser, not a missing dimension."""
    assert _positive_int(raw) == expected


def test_decimal_dimension_is_kept_and_flagged_invalid():
    soup = BeautifulSoup('<img src="/a.jpg" alt="A" width="1125.0" height="1125">', "html.parser")
    [image] = extract_image_references(soup, "https://e.test/")
    assert (image.width, image.height) == (1125, 1125)
    assert image.dimension_invalid is True


def test_whole_number_dimensions_are_valid():
    soup = BeautifulSoup('<img src="/a.jpg" alt="A" width="10" height="20">', "html.parser")
    [image] = extract_image_references(soup, "https://e.test/")
    assert image.dimension_invalid is False


def test_missing_dimensions_are_not_invalid():
    soup = BeautifulSoup('<img src="/a.jpg" alt="A">', "html.parser")
    [image] = extract_image_references(soup, "https://e.test/")
    assert (image.width, image.height, image.dimension_invalid) == (None, None, False)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://e.test", "https://e.test/"),
        ("https://e.test?x=1", "https://e.test/?x=1"),
        ("https://e.test/", "https://e.test/"),
        ("https://e.test/a", "https://e.test/a"),
        ("mailto:a@e.test", "mailto:a@e.test"),
    ],
)
def test_empty_path_becomes_root(raw, expected):
    """B3: ``https://host`` and ``https://host/`` are one page."""
    from crawler_cli.extract import normalize_empty_path

    assert normalize_empty_path(raw) == expected


def test_links_to_bare_host_are_stored_with_root_path():
    from crawler_cli.extract import extract_links

    html = '<a href="https://e.test">Home</a><a href="/">Home again</a>'
    links = extract_links(html, "https://e.test/page")
    assert [link.href for link in links] == ["https://e.test/"]


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://e.test/cdn/shop/files/a.JPG?width=1000", True),
        ("https://e.test/x.woff2", True),
        ("https://e.test/guide.pdf", False),
        ("https://e.test/products/jpg-lovers", False),
        ("https://e.test/", False),
    ],
)
def test_static_asset_urls(url, expected):
    """B5: asset links are not pages."""
    from crawler_cli.config import is_static_asset_url

    assert is_static_asset_url(url) is expected


def test_follow_asset_links_flag_maps_into_config():
    from crawler_cli.__main__ import _build_config, _build_parser

    args = _build_parser().parse_args(["crawl", "https://e.test/", "--follow-asset-links"])
    assert _build_config(args).follow_asset_links is True
    args = _build_parser().parse_args(["crawl", "https://e.test/"])
    assert _build_config(args).follow_asset_links is False


def test_links_inside_template_are_not_links():
    """B6: <template> content is inert, so its anchors are neither links nor empty anchors."""
    from crawler_cli.extract import extract_links
    from crawler_cli.reports import _empty_anchor_page_row

    html = (
        "<a href='/real'>Real</a>"
        "<div><template><a href='/hidden'></a><a href='https://giftnote.com/x'></a></template></div>"
    )
    links = extract_links(html, "https://e.test/", same_host_only=False)
    assert [link.href for link in links] == ["https://e.test/real"]
    row = _empty_anchor_page_row("https://e.test/", html)
    assert row["empty_anchors"] == []
