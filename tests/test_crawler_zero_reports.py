"""Regression tests for the crawler-zero report fixes (B4, B12)."""

from __future__ import annotations

import argparse

import pytest

from crawler_cli.__main__ import _fetch_report
from crawler_cli.engine import _collected_features
from crawler_cli.config import CrawlConfig
from crawler_cli.hashing import hamming64, main_content_fingerprint, main_content_text
from crawler_cli.reports import NEAR_DUPLICATE_MIN_WORDS, CrawlReports

TEMPLATE_HEAD = (
    "<html><body><header><nav>"
    + " ".join(f"<a href='/c/{i}'>Collection {i} whisky rum gin</a>" for i in range(150))
    + "</nav></header><main>"
)
TEMPLATE_TAIL = (
    "</main><footer>"
    + " ".join(f"<p>Footer line {i} delivery returns contact newsletter</p>" for i in range(80))
    + "</footer></body></html>"
)


def _page(body: str) -> str:
    return TEMPLATE_HEAD + body + TEMPLATE_TAIL


ABERFELDY = (
    "<h1>Aberfeldy 12 Year Old Tri Carragh</h1><p>A superb single cask Aberfeldy release from an independent "
    "bottler. Aged for twelve years in an STR hogshead, soft, fruity and relaxed with gentle spices adding "
    "texture. Strawberries, banana, mango and raspberry ripple on the nose; lychee and cardamom on the palate. "
    "Just 247 bottles released, a must for Highland single malt lovers.</p>"
)
DEANSTON = (
    "<h1>Deanston 14 Year Old Rare Find</h1><p>Bottled at cask strength from a single refill bourbon barrel "
    "filled at the Doune distillery on the banks of the river Teith. Expect honeyed cereal, waxy lemon peel and "
    "a buttery, nutty palate that turns to ginger and oak. A Highland malt made in a converted cotton mill, "
    "with organic barley and long fermentation.</p>"
)


def test_main_content_excludes_template():
    text = main_content_text(_page(ABERFELDY))
    assert "Aberfeldy" in text
    assert "Collection" not in text and "Footer" not in text


def test_template_heavy_pages_are_not_near_duplicates():
    a, a_words = main_content_fingerprint(_page(ABERFELDY))
    b, _ = main_content_fingerprint(_page(DEANSTON))
    assert a_words >= NEAR_DUPLICATE_MIN_WORDS
    assert hamming64(a, b) > 10


def test_same_main_content_under_different_template_is_duplicate():
    a, _ = main_content_fingerprint(_page(ABERFELDY))
    b, _ = main_content_fingerprint("<html><body><nav>Other menu</nav><main>" + ABERFELDY + "</main></body></html>")
    assert hamming64(a, b) == 0


def test_main_content_falls_back_to_body_without_main():
    text = main_content_text("<html><body><nav>menu</nav><p>Only content</p></body></html>")
    assert text == "Only content"


def test_collected_features_follow_config():
    config = CrawlConfig(analytics_detection=True, enable_content_hashing=False)
    assert _collected_features(config) == {
        "analytics_detection": True,
        "web_vitals": False,
        "content_hashing": False,
    }


class _Store:
    def __init__(self, config):
        self.config = config

    async def get_crawl_run(self, run_id):
        return {"run_id": run_id, "config": self.config}


class FeatureReports(CrawlReports):
    def __init__(self, config, present=False):
        self.store = _Store(config)  # type: ignore[assignment]
        self.run_id = "run-a"
        self.present = present
        self.queries: list[str] = []

    async def _run_id(self) -> str:
        return "run-a"

    async def _fetch(self, query, *args):
        self.queries.append(query)
        if "AS present" in query:
            return [{"present": self.present}]
        return [{"url": "https://e.test/"}]


def _args(**overrides):
    base = {"vendor": None, "expected_id": "G-X", "limit": 50, "simhash_threshold": 4, "similarity_limit": 5000}
    base.update(overrides)
    return argparse.Namespace(**base)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["missing-analytics", "missing-expected-id", "analytics-inventory"])
async def test_analytics_reports_marked_not_collected_when_detection_off(name):
    reports = FeatureReports({"collected_features": {"analytics_detection": False}})
    rows = await _fetch_report(reports, name, _args())
    assert rows == [
        {"status": "not_collected", "reason": "not collected: run run-a was crawled without --analytics-detection"}
    ]


@pytest.mark.asyncio
async def test_cwv_and_near_duplicates_marked_not_collected():
    reports = FeatureReports({"collected_features": {"web_vitals": False, "content_hashing": False}})
    assert (await _fetch_report(reports, "cwv", _args()))[0]["status"] == "not_collected"
    assert (await _fetch_report(reports, "near-duplicates", _args()))[0]["status"] == "not_collected"


@pytest.mark.asyncio
async def test_report_runs_when_feature_collected():
    reports = FeatureReports({"collected_features": {"analytics_detection": True}})
    assert await _fetch_report(reports, "missing-analytics", _args()) == [{"url": "https://e.test/"}]


@pytest.mark.asyncio
async def test_legacy_run_infers_feature_from_snapshots():
    absent = FeatureReports({}, present=False)
    assert (await _fetch_report(absent, "missing-analytics", _args()))[0]["status"] == "not_collected"
    present = FeatureReports({}, present=True)
    assert await _fetch_report(present, "missing-analytics", _args()) == [{"url": "https://e.test/"}]


@pytest.mark.asyncio
async def test_legacy_hashed_run_says_main_fingerprint_unavailable():
    """QA P2: a pre-change hashed run is not described as crawled without hashing."""

    class Legacy(FeatureReports):
        async def _fetch(self, query, *args):
            return [{"present": "content_hash_simhash" in query}]

    reason = await Legacy({}).feature_not_collected("content_hashing")
    assert "predates the main-content fingerprint" in reason


@pytest.mark.asyncio
async def test_legacy_inference_is_labelled_inferred():
    reason = await FeatureReports({}, present=False).feature_not_collected("analytics_detection")
    assert reason.startswith("not collected (inferred)")


def test_headers_file_with_multi_host_csv_and_no_seed_is_refused(tmp_path):
    """QA P1: credentials are never left unscoped in CSV mode."""
    from crawler_cli.__main__ import _build_auth, _build_parser

    csv_path = tmp_path / "urls.csv"
    csv_path.write_text("url\nhttps://a.test/x\nhttps://b.test/y\n", encoding="utf-8")
    args = _build_parser().parse_args(["crawl", "--csv-file", str(csv_path), "--header", "Signature: s"])
    with pytest.raises(ValueError, match="single host"):
        _build_auth(args)
    csv_path.write_text("url\nhttps://a.test/x\nhttps://a.test/y\n", encoding="utf-8")
    args = _build_parser().parse_args(["crawl", "--csv-file", str(csv_path), "--header", "Signature: s"])
    auth = _build_auth(args)
    assert auth.headers_domain == "a.test" and not auth.applies_to("https://b.test/")
