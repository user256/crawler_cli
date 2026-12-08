"""Regression tests for crawler-zero extraction fixes."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from crawler_cli.extract import _positive_int, extract_image_references


@pytest.mark.parametrize(
    "raw,expected",
    [("1125", 1125), ("1125.0", 1125), (" 640 ", 640), ("100px", 100), ("0", None), ("", None), ("auto", None), (None, None)],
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
