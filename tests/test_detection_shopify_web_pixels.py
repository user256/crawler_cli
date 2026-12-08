"""B11: tags Shopify loads through the Web Pixels config are detected."""

from __future__ import annotations

import json

from crawler_cli.detection.analytics import AnalyticsDetector
from crawler_cli.models import FetchResponse


def _shopify_page() -> str:
    google_config = json.dumps(
        {
            "google_tag_ids": ["G-N261T2XC56", "AW-11046985750", "GT-MKRVJ7G8"],
            "target_country": "GB",
            "gtag_events": [{"type": "begin_checkout", "action_label": ["G-N261T2XC56", "AW-11046985750/abc"]}],
        }
    )
    pixels = [
        {"id": "1", "configuration": json.dumps({"shopId": "milroys"}), "type": "APP"},
        {"id": "2", "configuration": json.dumps({"config": google_config}), "type": "APP"},
        {
            "id": "3",
            "configuration": json.dumps({"pixel_id": "818602572836747", "pixel_type": "facebook_pixel"}),
            "type": "APP",
        },
        {"id": "shopify-custom-pixel", "type": "CUSTOM"},
    ]
    return (
        "<html><head><script>"
        'var s = "https:\\/\\/static.klaviyo.com\\/onsite\\/js\\/klaviyo.js?company_id=QZiVvZ\\u0026shop=x";'
        'initWebPixelsManager({surface: "storefront-renderer",webPixelsConfigList: '
        + json.dumps(pixels)
        + ',isMerchantRequest: false});</script></head><body>shop</body></html>'
    )


def _detect(text: str):
    response = FetchResponse(
        url="https://shop.example/", requested_url="https://shop.example/", status=200, headers={}, body=b"", text=text
    )
    return {(hit.vendor, hit.identifier, hit.evidence_type) for hit in AnalyticsDetector().detect(response).hits}


def test_google_tag_ids_in_web_pixels_config_are_detected():
    hits = _detect(_shopify_page())
    assert ("ga4", "G-N261T2XC56", "web_pixel_config") in hits
    assert ("google-ads", "AW-11046985750", "web_pixel_config") in hits
    assert ("google-tag", "GT-MKRVJ7G8", "web_pixel_config") in hits


def test_meta_pixel_and_klaviyo_detected_on_shopify():
    hits = _detect(_shopify_page())
    assert ("meta-pixel", "818602572836747", "web_pixel_config") in hits
    assert ("klaviyo", "QZiVvZ", "script_src") in hits


def test_action_labels_are_not_reported_as_tag_ids():
    identifiers = {identifier for _, identifier, _ in _detect(_shopify_page())}
    assert "AW-11046985750/abc" not in identifiers


def test_malformed_web_pixels_config_is_ignored():
    assert _detect("<script>webPixelsConfigList: [{broken</script>") == set()
    assert _detect('<script>webPixelsConfigList: [{"configuration": "{not json"}]</script>') == set()
