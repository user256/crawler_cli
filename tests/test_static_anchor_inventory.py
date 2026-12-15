from crawler_cli.extract import extract_static_anchor_inventory


def test_base_off_host_and_empty_are_distinct():
    item = extract_static_anchor_inventory(
        '<base href="https://other.example/dir/"><a href="next#section">x</a><a href="https://external.example/a">y</a><a href="mailto:x@y">z</a>',
        "https://example.test/page",
    )
    assert item["state"] == "complete"
    assert item["destinations"] == ["https://other.example/dir/next", "https://external.example/a"]
    assert extract_static_anchor_inventory("<p>empty</p>", "https://example.test/")["state"] == "complete"


def test_limits_and_bad_base_are_partial():
    html = "".join(f'<a href="/{i}">x</a>' for i in range(5001))
    item = extract_static_anchor_inventory(html, "https://example.test/")
    assert item["state"] == "partial" and item["reason"] == "destination_cap"
    assert len(item["destinations"]) == 5000
    item = extract_static_anchor_inventory('<a href="/' + "x" * 2049 + '">x</a>', "https://example.test/")
    assert item["state"] == "partial" and item["reason"] == "destination_too_long"
    assert (
        extract_static_anchor_inventory('<base href="mailto:x@y"><a href="/x">x</a>', "https://example.test/")["state"]
        == "partial"
    )


def test_invalid_ports_never_certify_complete_extraction():
    for href in ("https://other.example:bad/x", "https://other.example:99999/x"):
        result = extract_static_anchor_inventory(f'<a href="{href}">x</a>', "https://example.test/")
        assert result["state"] == "partial" and result["reason"] == "invalid_destination"
    result = extract_static_anchor_inventory(
        '<base href="https://other.example:bad/dir/"><a href="next">x</a>', "https://example.test/"
    )
    assert result["state"] == "partial" and result["reason"] == "invalid_base"


def test_http_destination_without_host_is_partial():
    result = extract_static_anchor_inventory('<a href="http:///broken">x</a>', "https://example.test/")
    assert result["state"] == "partial" and result["reason"] == "invalid_destination"


def test_empty_query_is_never_treated_as_a_complete_different_url():
    for href in ("/retired?", "/retired?#top", "?", "?#top", "https://other.example/p?"):
        result = extract_static_anchor_inventory(f'<a href="{href}">x</a>', "https://example.test/page")
        assert result["state"] == "partial" and result["reason"] == "ambiguous_empty_query"
        assert result["truncated"] is True
    for document, html in (
        ("https://example.test/page?", '<a href="#x">x</a>'),
        ("https://example.test/", '<base href="/page?"><a href="next">x</a>'),
    ):
        result = extract_static_anchor_inventory(html, document)
        assert result["state"] == "partial" and result["reason"] == "ambiguous_empty_query"
    result = extract_static_anchor_inventory('<a href="/retired?x=1#top">x</a>', "https://example.test/")
    assert result["state"] == "complete" and result["destinations"] == ["https://example.test/retired?x=1"]


def test_empty_query_controls_and_non_http_anchors():
    for href in ("/p?\t#x", "/p?\n", "?\t#x"):
        result = extract_static_anchor_inventory(
            f'<a href="{href}">x</a><a href="/safe">safe</a>', "https://example.test/"
        )
        assert result["state"] == "partial" and result["reason"] == "ambiguous_empty_query"
        assert result["destinations"] == ["https://example.test/safe"]
    for document, html in (
        ("https://example.test/p?\t#x", '<a href="https://safe.test/">x</a>'),
        ("https://example.test/", '<base href="/p?\t#x"><a href="https://safe.test/">x</a>'),
    ):
        result = extract_static_anchor_inventory(html, document)
        assert result["state"] == "partial" and result["reason"] == "ambiguous_empty_query"
    result = extract_static_anchor_inventory(
        '<a href="mailto:a@b.test?">x</a><a href="javascript:void(0)?">y</a>', "https://example.test/"
    )
    assert result["state"] == "complete" and result["destinations"] == []


def test_empty_query_trailing_c0_is_incomplete_even_with_absolute_anchors():
    for href in ("/p?\x01", "/p?\x1f"):
        result = extract_static_anchor_inventory(f'<a href="{href}">x</a>', "https://example.test/")
        assert result["state"] == "partial" and result["reason"] == "ambiguous_empty_query"
    for document, html in (
        ("https://example.test/p?\x01", '<a href="https://other.test/">x</a>'),
        ("https://example.test/", '<base href="/p?\x01"><a href="https://other.test/">x</a>'),
    ):
        result = extract_static_anchor_inventory(html, document)
        assert result["state"] == "partial" and result["reason"] == "ambiguous_empty_query"


def test_userinfo_is_never_saved_in_inventory():
    result = extract_static_anchor_inventory(
        '<a href="https://user:secret@example.com/private">x</a>', "https://example.com/"
    )
    assert result["state"] == "partial"
    assert result["destinations"] == []
    assert "secret" not in str(result)


def test_browser_ambiguous_backslash_is_partial():
    result = extract_static_anchor_inventory('<a href="/\\evil.example/x">x</a>', "https://example.com/")
    assert result["state"] == "partial"
    assert result["reason"] == "ambiguous_backslash"
    assert result["destinations"] == []


def test_ambiguous_document_base_and_special_scheme_stay_partial():
    for html, document in [
        ('<a href="/x">x</a>', "https://example.com/\\x"),
        ('<base href="/\\evil.test/"><a href="/x">x</a>', "https://example.com/"),
        ('<a href="http:evil.test/x">x</a>', "https://example.com/"),
    ]:
        assert extract_static_anchor_inventory(html, document)["state"] == "partial"
