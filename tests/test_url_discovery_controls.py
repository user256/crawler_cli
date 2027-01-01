"""Offline tests for the url-discovery-controls skill script (synthetic example.test data)."""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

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


def test_link_absent_from_saved_html_is_unknown_without_any_nofollow(tmp_path):
    """A link added by JavaScript is not in the saved HTML, so nothing shows it is followed."""
    source = _page("/", links=["/static", "/scripted"], html='<a href="/static">a</a>')
    pages = [source, _page("/static", meta=["noindex"]), _page("/scripted", meta=["noindex"])]
    summary, out = _analyse(tmp_path, pages)
    assert _targets(out, "link") == {"/static"}
    assert _targets(out, "link-unknown") == {"/scripted"}
    assert summary["unique_followed_link_pairs"] == 1


def test_entity_encoded_rel_is_decoded(tmp_path):
    source = _page("/", links=["/a"], html='<a href="/a" rel="no&#102;ollow">a</a>')
    _, out = _analyse(tmp_path, [source, _page("/a", meta=["noindex"])])
    assert _targets(out, "link-nofollow") == {"/a"}


@pytest.mark.parametrize(
    ("declared", "state"),
    [
        ([("bingbot", "noindex")], "indexable"),
        ([("*", "index"), ("googlebot", "noindex")], "noindex"),
        ([("*", "noindex"), ("googlebot", "index")], "noindex"),
    ],
)
def test_only_generic_and_googlebot_directives_decide_indexability(tmp_path, declared, state):
    page = _page("/", meta=[value for _, value in declared])
    page["extracted"]["robots_directive_evidence"] = [{"user_agent": a, "raw_value": v} for a, v in declared]
    summary, out = _analyse(tmp_path, [page])
    assert summary["page_states"] == {state: 1}
    assert summary["inputs"]["pages_without_scoped_robots_evidence"] == 0
    assert "no per-bot robots evidence" not in (out / "report.md").read_text()


def test_artifact_without_evidence_falls_back_and_says_so(tmp_path):
    summary, out = _analyse(tmp_path, [_page("/", meta=["noindex"])])
    assert summary["page_states"] == {"noindex": 1}
    assert "1 HTML pages have no per-bot robots evidence" in (out / "report.md").read_text()


@pytest.mark.parametrize(("group", "state"), [("Allow: /", "not-crawled"), ("Disallow: /x", "blocked-robots")])
def test_snapshot_googlebot_rules_replace_the_crawlers_robots_block(tmp_path, group, state):
    (tmp_path / "robots.txt").write_text(f"User-agent: Googlebot\n{group}\n\nUser-agent: *\nDisallow: /x\n")
    blocked = _page("/x", status=None, allowed_by_robots=False, content_type=None, extracted=None)
    summary, _ = _analyse(tmp_path, [_page("/", links=["/x"], html='<a href="/x">x</a>'), blocked])
    assert summary["discovery_surface_states"] == {state: 1}


@pytest.mark.parametrize(
    ("headers", "body", "noindex"),
    [
        (["bingbot: noindex, nofollow"], "", False),
        (["bingbot: index", "noindex"], "", True),
        (["bingbot: noindex, googlebot: noindex"], "", True),
        ([], '<head><meta name="robots" content="no&#105;ndex"></head>', True),
        ([], '<head><!-- <meta name="robots" content="noindex"> --></head>', False),
    ],
)
def test_probe_reads_decoded_google_directives(tmp_path, monkeypatch, headers, body, noindex):
    message = Message()
    message["Content-Type"] = "text/html"
    for value in headers:
        message["X-Robots-Tag"] = value

    class Response(io.BytesIO):
        status = 200
        headers = message

    monkeypatch.setattr(
        dc.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=lambda *a, **k: Response(body.encode()))
    )
    result = dc.probe_status(str(tmp_path), [ORIGIN + "/p"], 1, 1000.0, lambda url: True)
    assert result[ORIGIN + "/p"]["noindex"] is noindex


def test_leak_scan_reads_inline_script_with_a_data_src_attribute():
    raw = '<script data-src="lazy">go("/hidden")</script><script src="/app.js">go("/external")</script>'
    found = dc.leaked_urls(raw, ORIGIN + "/", {"example.test"})
    assert [url for url, where in found if where.startswith("script:")] == [ORIGIN + "/hidden"]


def _header_page(path, raw_value, user_agent="*", **kwargs):
    page = _page(path, **kwargs)
    page["extracted"]["robots_directive_evidence"] = [
        {"channel": "http_header", "user_agent": user_agent, "raw_value": raw_value}
    ]
    return page


@pytest.mark.parametrize(
    ("raw_value", "agent", "state"),
    [
        ("applebot: noindex", "*", "indexable"),
        ("applebot: noindex, nofollow", "*", "indexable"),
        ("applebot: nofollow, noindex", "*", "noindex-unknown"),
        ("index, applebot: noindex", "googlebot", "indexable"),
        ("applebot: index, googlebot: noindex", "*", "noindex"),
        ("max-snippet: -1, noindex", "*", "noindex"),
        ("unavailable_after: Friday, 25-Jun-2030 15:00:00 GMT, noindex", "*", "noindex"),
    ],
)
def test_header_agents_are_scoped_by_syntax(tmp_path, raw_value, agent, state):
    summary, _ = _analyse(tmp_path, [_header_page("/", raw_value, agent)])
    assert summary["page_states"] == {state: 1}


def test_ambiguous_header_nofollow_makes_links_unknown(tmp_path):
    source = _header_page("/", "applebot: noindex, nofollow", links=["/a"], html='<a href="/a">a</a>')
    summary, out = _analyse(tmp_path, [source, _page("/a")])
    assert summary["unique_followed_link_pairs"] == 0
    assert summary["unique_unknown_follow_link_pairs"] == 1
    assert summary["inputs"]["pages_with_ambiguous_robots_directives"] == 1
    assert "1 HTML pages have an ambiguous X-Robots-Tag" in (out / "report.md").read_text()


def test_flattened_header_tokens_of_an_unlisted_bot_are_not_generic(tmp_path):
    page = _page("/", x_robots=["applebot: nofollow", "noindex"])
    summary, _ = _analyse(tmp_path, [page])
    assert summary["page_states"] == {"noindex-unknown": 1}


@pytest.mark.parametrize(
    ("backend", "rendered", "mechanism"),
    [("aiohttp", True, "link-unknown"), ("aiohttp", False, "link-nofollow"), ("playwright", True, "link-nofollow")],
)
def test_nofollow_in_pre_render_html_does_not_settle_a_rendered_page(tmp_path, backend, rendered, mechanism):
    source = _page(
        "/",
        links=["/a"],
        html='<a href="/a" rel="nofollow">a</a>',
        fetch_backend=backend,
        render_discovery_attempted=rendered,
    )
    _, out = _analyse(tmp_path, [source, _page("/a", meta=["noindex"])])
    assert _targets(out, mechanism) == {"/a"}


@pytest.mark.parametrize(
    ("headers", "noindex"),
    [
        (["applebot: noindex, nofollow"], False),
        (["applebot: noindex", "noindex"], True),
        (["otherbot: index, noindex"], False),
    ],
)
def test_probe_scopes_unlisted_agents_per_header_line(tmp_path, monkeypatch, headers, noindex):
    test_probe_reads_decoded_google_directives(tmp_path, monkeypatch, headers, "", noindex)


def test_snapshot_follows_a_sitemap_index(tmp_path, monkeypatch):
    ns = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
    bodies = {
        "/robots.txt": f"Sitemap: {ORIGIN}/index.xml\n",
        "/index.xml": f"<sitemapindex {ns}><sitemap><loc>{ORIGIN}/s.xml</loc></sitemap></sitemapindex>",
        "/s.xml": f"<urlset {ns}><url><loc>{ORIGIN}/a</loc></url></urlset>",
    }
    monkeypatch.setattr(dc, "http_get", lambda url: (200, bodies[url.removeprefix(ORIGIN)].encode(), url))
    dc.cmd_snapshot(argparse.Namespace(origin=ORIGIN, run_dir=str(tmp_path)))
    assert f"{ORIGIN}/a\t{ORIGIN}/s.xml" in (tmp_path / "sitemap-urls.tsv").read_text()
