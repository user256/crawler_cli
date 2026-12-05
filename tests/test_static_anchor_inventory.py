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
