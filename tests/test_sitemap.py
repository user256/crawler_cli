import gzip

import pytest
from defusedxml.common import DTDForbidden

from crawler_cli.sitemap import SitemapParser, discover_sitemap_paths, validate_sitemap_path


def test_validate_sitemap_path_rejects_parent_segments():
    assert validate_sitemap_path("/sitemap.xml") is True
    assert validate_sitemap_path("sitemap.xml") is False
    assert validate_sitemap_path("/nested/../sitemap.xml") is False


def test_discover_sitemap_paths_uses_default_candidates():
    paths = discover_sitemap_paths("https://example.com")
    assert paths == [
        "https://example.com/sitemap.xml",
        "https://example.com/sitemap_index.xml",
        "https://example.com/sitemap.txt",
    ]


def test_parse_xml_sitemap_with_hreflang_and_gzip():
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
            xmlns:xhtml="http://www.w3.org/1999/xhtml">
      <url>
        <loc>https://example.com/</loc>
        <lastmod>2026-05-05</lastmod>
        <xhtml:link rel="alternate" hreflang="fr-fr" href="https://example.com/fr/" />
      </url>
    </urlset>
    """
    parser = SitemapParser()
    document = parser.parse("https://example.com/sitemap.xml.gz", gzip.compress(xml), "application/x-gzip")

    assert document.kind == "sitemap"
    assert document.urls[0].loc == "https://example.com/"
    assert document.urls[0].lastmod == "2026-05-05"
    assert document.urls[0].hreflang_links[0].hreflang == "fr-fr"


def test_parse_sitemap_txt():
    parser = SitemapParser()
    document = parser.parse(
        "https://example.com/sitemap.txt",
        b"https://example.com/\nhttps://example.com/about\n",
        "text/plain",
    )

    assert document.kind == "text"
    assert [item.loc for item in document.urls] == [
        "https://example.com/",
        "https://example.com/about",
    ]


def test_compressed_sitemap_is_bounded_after_inflation():
    xml = b"<?xml version='1.0'?><urlset>" + (b" " * 1000) + b"</urlset>"
    parser = SitemapParser(max_uncompressed_bytes=100)

    with pytest.raises(ValueError, match="exceeds 100 uncompressed bytes"):
        parser.parse("https://example.com/sitemap.xml.gz", gzip.compress(xml), "application/gzip")


@pytest.mark.parametrize("compressed", [False, True])
def test_sitemap_rejects_internal_dtd_before_processing(compressed):
    xml = b"<!DOCTYPE urlset [<!ATTLIST url a CDATA #IMPLIED><!ATTLIST url a CDATA #IMPLIED>]><urlset><url/></urlset>"
    body = gzip.compress(xml) if compressed else xml
    url = "https://example.com/sitemap.xml.gz" if compressed else "https://example.com/sitemap.xml"
    with pytest.raises(DTDForbidden):
        SitemapParser().parse(url, body)


@pytest.mark.parametrize(
    "doctype", [b"<!DOCTYPE urlset>", b'<!DOCTYPE urlset SYSTEM "https://example.com/sitemap.dtd">']
)
def test_sitemap_rejects_simple_and_external_doctypes(doctype):
    with pytest.raises(DTDForbidden):
        SitemapParser().parse("https://example.com/sitemap.xml", doctype + b"<urlset/>")


@pytest.mark.parametrize(
    "body", [b"<html><body>challenge</body></html>", b"<urlset><url><loc>https://example.com/</loc></url></urlset>"]
)
def test_xml_sitemap_rejects_unrecognized_roots_and_namespaces(body):
    with pytest.raises(ValueError):
        SitemapParser().parse("https://example.com/sitemap.xml", body, "text/xml")


def test_text_sitemap_rejects_unrecognized_lines():
    doc = SitemapParser().parse(
        "https://example.com/sitemap.txt", b"<html>interstitial</html>\nhttps://example.com/good", "text/plain"
    )
    assert doc.incomplete and [item.loc for item in doc.urls] == ["https://example.com/good"]


@pytest.mark.parametrize(
    "body",
    [
        b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url/></urlset>',
        b'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap/></sitemapindex>',
        b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><unexpected/></urlset>',
    ],
)
def test_xml_sitemap_marks_entries_without_locations_incomplete(body):
    assert SitemapParser().parse("https://example.com/sitemap.xml", body, "application/xml").incomplete


def test_xml_sitemap_salvages_valid_entries_and_marks_incomplete():
    body = b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url/><url><loc>https://example.com/good</loc></url></urlset>'
    doc = SitemapParser().parse("https://example.com/sitemap.xml", body)
    assert doc.incomplete and [item.loc for item in doc.urls] == ["https://example.com/good"]
