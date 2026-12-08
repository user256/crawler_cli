# Ticket 431: crawler zero — false positives found on the Milroy's of Soho baseline

**Status:** in review · **Priority:** P1 · **Branch:** `fix/crawler-zero` · **Builder:** Claude Opus 5.5

Source: `Clients/Milroys/reports/2026-12-08-baseline/crawler-zero.md` §B (B1–B12), reproduced on
`feature/technical-audit-183` @ 047ae67. Goal: every report row on a signed Shopify crawl is a real site issue.

| # | Fix | Regression test |
|---|---|---|
| B9 | Cherry-picked 047ae67 (`--header`/`--headers-file`, `--rate-limit`, run-metadata sidecar) onto master; it had dropped crawl `--output-dir`, which the failing alias test (and the archive audit) use — restored. | `test_cli_config_numeric_validation.py::test_run_crawl_returns_2_for_disagreeing_aliases` |
| B10 | Already fixed on master: orphans/authority/link quality read run-scoped `page_run_snapshots.links_json`; the 183 branch derived orphans from `frontier.parent_id`. `internal_links`/`canonical_urls` are latest-state tables read only by the legacy projection, so no schema change. | `test_persistence_integration.py::test_second_crawl_in_same_database_reports_its_own_link_graph` |
| B11 | Analytics detector decodes Shopify `webPixelsConfigList` (`google_tag_ids` → ga4 / google-ads / google-tag; `facebook_pixel` → meta-pixel), evidence type `web_pixel_config`; Klaviyo onsite script (also JSON-escaped). | `test_detection_shopify_web_pixels.py` |
| B12 | New snapshot columns `content_main_simhash`, `content_main_word_count` (migration: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`): 3-word-shingle simhash of `<main>`/`[role=main]`/`<article>` minus header/nav/footer/aside/form. `near-duplicates` uses it and skips pages under 50 main-content words. Whole-page `content_hash_simhash` unchanged (compare keeps its semantics). | `test_crawler_zero_reports.py`, `test_audit_extension_reports.py` |
| B4 | Runs record `collected_features` in `crawl_runs.config_json` (outside the resume hash). `missing-analytics`, `missing-expected-id`, `analytics-inventory`, `cwv`, `near-duplicates` return one `{"status": "not_collected", "reason": ...}` row when the feature was off; older runs infer it from the snapshots. | `test_crawler_zero_reports.py` |
| B1 | Image width/height parsed like browsers (leading digits: `"1125.0"` → 1125); non-integer values flagged as `invalid_dimension_value` in `image-issues`. | `test_crawler_zero_extract.py` |
| B2 | aiohttp already recorded hops on master. curl_cffi never fills `history`, so it now follows redirects hop by hop (credentials dropped when a hop leaves the original origin, as curl did). | `test_crawler_zero_redirects.py`, `test_persistence_integration.py::test_redirect_snapshot_records_first_hop_status` |
| B3 | Bare-host seeds, list URLs and links get the root path (`https://h` → `https://h/`); run config hash keeps the seeds as given so resumes still match. | `test_crawler_zero_extract.py`, `test_persistence_integration.py::test_bare_host_seed_stores_homepage_once` |
| B5 | `<a href>` links to static assets (images, CSS/JS, fonts, media; not PDFs) are recorded as out of scope (`static_asset`) instead of fetched; `--follow-asset-links` opts out. `indexability` leaves out non-HTML responses. | `test_persistence_integration.py::test_asset_links_are_recorded_not_fetched` |
| B6 | Anchors inside `<template>` are not links (extraction, empty-anchor and heading-link passes); `internal-link-quality` keeps only same-host targets. | `test_crawler_zero_extract.py`, `test_persistence_integration.py::test_internal_link_quality_ignores_external_links` |
| B8 | `--csv-file` list crawls create a `mode='list'` run (honouring `--crawl-run-id`) and set its final status, so snapshots are reportable. | `test_persistence_integration.py::test_list_crawl_persists_run_scoped_snapshots` |
| B7 | New `image-issues-summary` report: one row per image and issue with `page_count` and an example page. | `test_audit_extension_reports.py` |

Contracts: no file under `tests/contract/` changed by B1–B12 (artifact `image_references` and the
whole-page hash are unchanged). B9 brings 047ae67's deliberate `compare_urls` and run-metadata contract changes.

Live proof and before/after: see `crawler-zero.md` §B.
