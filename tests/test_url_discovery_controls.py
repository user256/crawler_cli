"""Offline tests for the url-discovery-controls skill script (synthetic example.test data)."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "skills/url-discovery-controls/scripts/discovery_controls.py"
_spec = importlib.util.spec_from_file_location("discovery_controls", _SCRIPT)
assert _spec and _spec.loader
dc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dc)

ORIGIN = "https://example.test"


def _page(path, *, links=(), html="", meta=(), x_robots=(), **extra):
    url = ORIGIN + path
    return {
        "requested_url": url,
        "final_url": url,
        "status": 200,
        "content_type": "text/html",
        "raw_html": html,
        "allowed_by_robots": True,
        "discovered_links": [{"href": ORIGIN + t, "xpath": "/html/body/a"} for t in links],
        "extracted": {"meta_robots": list(meta), "x_robots_tag": list(x_robots)},
        **extra,
    }


def _analyse(tmp_path, pages, *, inspected=None, schema="crawler-cli/crawl-artifact/9"):
    crawl = tmp_path / "crawl.ndjson"
    records = [*pages, {"__type": "summary", "schema_version": schema, "crawl_run_status": "complete"}]
    crawl.write_text("".join(json.dumps(r) + "\n" for r in records))
    if inspected is not None:
        (tmp_path / "im-urls.jsonl").write_text("".join(json.dumps({"url": u}) + "\n" for u in inspected))
    dc.cmd_analyse(
        argparse.Namespace(
            run_dir=str(tmp_path),
            out=None,
            origin=ORIGIN,
            site_hosts=None,
            crawl=str(crawl),
            top=40,
            no_leak_scan=True,
            probe_limit=0,
            probe_rate=2.0,
        )
    )
    out = tmp_path / "discovery-controls"
    return json.loads((out / "summary.json").read_text()), out


def _targets(out, mechanism):
    rows = (out / f"{mechanism}-to-nonindexable.csv").read_text().splitlines()[1:]
    return {row.split(",")[1].removeprefix(ORIGIN) for row in rows}


def test_follow_state_comes_from_saved_html(tmp_path):
    html = (
        '<a href="/nf" rel="sponsored NOFOLLOW">a</a>'
        '<a href="/both" rel="nofollow">b</a><a href="/both#x">c</a>'
        '<a href="/plain">d</a><template><a href="/nf">t</a></template>'
    )
    pages = [_page("/", links=["/nf", "/both", "/plain"], html=html)]
    pages += [_page(p, meta=["noindex"]) for p in ("/nf", "/both", "/plain")]
    summary, out = _analyse(tmp_path, pages)
    assert _targets(out, "link-nofollow") == {"/nf"}
    assert _targets(out, "link") == {"/both", "/plain"}
    assert summary["unique_unknown_follow_link_pairs"] == 0


@pytest.mark.parametrize("channel", ["meta", "x_robots"])
def test_page_level_nofollow_applies_to_every_link(tmp_path, channel):
    source = _page("/", links=["/a"], html='<a href="/a">a</a>', **{channel: ["nofollow"]})
    summary, out = _analyse(tmp_path, [source, _page("/a", meta=["noindex"])])
    assert _targets(out, "link-nofollow") == {"/a"}
    assert summary["unique_followed_link_pairs"] == 0


def test_other_bots_nofollow_does_not_apply(tmp_path):
    source = _page("/", links=["/a"], html='<a href="/a">a</a>')
    source["extracted"]["robots_directive_evidence"] = [{"user_agent": "bingbot", "raw_value": "nofollow"}]
    summary, _ = _analyse(tmp_path, [source, _page("/a")])
    assert summary["unique_followed_link_pairs"] == 1


def test_missing_html_is_unknown_not_followed(tmp_path):
    pages = [
        _page("/", links=["/hidden", "/only"], html="", meta=["noindex"]),
        _page("/hidden", meta=["noindex"]),
        _page("/only"),
    ]
    summary, out = _analyse(tmp_path, pages)
    assert _targets(out, "link-unknown") == {"/hidden"}
    assert summary["unique_followed_link_pairs"] == 0
    assert summary["unique_unknown_follow_link_pairs"] == 2
    assert summary["indexable_only_linked_from_nonindexable"] == 0
    assert summary["indexable_inlinks_undetermined_by_unknown_follow_state"] == 1
    assert "Follow state is unknown for 2 link pairs" in (out / "report.md").read_text()


def test_max_image_preview_none_is_not_a_robots_none():
    assert not dc.is_noindex(["max-image-preview:none"])
    assert dc.is_noindex(["googlebot: noindex"])
    assert dc.is_noindex(["none"])


def test_inspection_rows_from_other_hosts_are_excluded_and_counted(tmp_path):
    summary, out = _analyse(tmp_path, [_page("/")], inspected=[ORIGIN + "/", "https://other.example.test/x"])
    assert summary["google"]["tracked_urls"] == 1
    assert summary["inputs"]["index_monitor_rows_excluded_other_host"] == 1
    assert "excluded as not on this site: 1." in (out / "report.md").read_text()
    assert "other.example.test" not in (out / "google-join.csv").read_text()


def test_no_matching_inspection_rows_fails(tmp_path):
    with pytest.raises(SystemExit, match="none of the 1 inspection rows"):
        _analyse(tmp_path, [_page("/")], inspected=["https://other.example.test/x"])


def test_unknown_artifact_schema_warns(tmp_path, capsys):
    summary, _ = _analyse(tmp_path, [_page("/")], schema="crawler-cli/crawl-artifact/99")
    assert summary["crawl_artifact_schema_known"] is False
    assert "unknown crawl artifact schema" in capsys.readouterr().err
