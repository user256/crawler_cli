# Ticket 432: URL discovery controls skill

## Problem

The user asked for a skill that applies Eoghan Henn's "URL discovery controls"
method (rebelytics, November 2026) using crawler_cli crawl data and Index
Monitor URL Inspection data, and for it to be run on uisgebeatha.co.uk.

The method: control which URLs a site feeds to crawlers (internal links,
canonical tags, hreflang, redirects, XML sitemaps, IndexNow) before relying on
robots.txt, noindex and canonicals. Links to non-indexable URLs are removed,
replaced with indexable targets, or masked so the URL leaves the raw and
rendered HTML entirely (a `data-*` or `onclick` URL is not masked).

## Delivered

- `skills/url-discovery-controls/SKILL.md`: method, run steps, how to read the
  outputs, remove/replace/mask workflow, masking rules, migrations.
- `skills/url-discovery-controls/scripts/discovery_controls.py` (stdlib only):
  - `snapshot`: robots.txt and recursive sitemap snapshot into the run folder;
  - `im-pull`: Index Monitor `/urls` export keeping `inspection_diagnostics`
    (referring URLs, sitemaps, Google canonical);
  - `analyse`: joins a `crawl-artifact/9` NDJSON crawl (`/8` also read), the snapshot and the
    Index Monitor export; writes `report.md`, `summary.json`,
    `link-patterns.csv`, per-mechanism CSVs, `urls-outside-href.csv`,
    `google-join.csv`; status-probes (no redirect following, cached) the URLs
    Google knows that the crawl never reached.

## Acceptance criteria

- [x] Runs end to end on uisgebeatha.co.uk from a fresh `--max-pages 0` crawl,
      the live sitemap and Index Monitor property 482.
- [x] Self-links, self-canonicals and self-hreflang are not counted as
      discovery edges; noindex + self-canonical is reported separately.
- [x] Internal-link findings are grouped by source section, template module
      and target pattern, each with a candidate action; pagination gets its
      own advice.
- [x] URLs left in HTML outside `href` are listed (data-*, handlers, form
      action/value, inline scripts), excluding assets, templates and
      speculation rules.
- [x] The Index Monitor token is never printed or written to the run folder.
- [x] Independent review by a model family other than the builder's: Codex (GPT), three rounds.
      Round 1 on `1f85bba`: 12 findings (10 major). Round 2 on `1f2b8c4`: 5 resolved, 7 partial, 5 new.
      Round 3 on `582a280`: no blocker or major regressions; 5 minor items left, fixed in the
      following commit (robots.txt 5xx/unreachable treated as disallow-all and no probing, probe limited
      to the origin's scheme and host, 200 without a content type marked unverified, report and SKILL
      wording). That last commit was checked by the builder (uisge rerun, synthetic edge-case run), not
      re-reviewed.
- [ ] Round 4, Codex (GPT), on `7d4f698`: FAIL. Nofollow links were never detected (the artifact has no
      `rel`), the Index Monitor property ID was hard-coded and rows were not checked against the site, and the
      documented artifact version was stale. Fixed by Claude Sonnet 5.6, with offline tests in
      `tests/test_url_discovery_controls.py`; awaiting re-review. Offline rerun on the saved uisge run
      (`--probe-limit 0`) left the discovery-surface figures unchanged.
- [ ] Round 5, Codex (GPT): FAIL on two points. Saved HTML without the literal `nofollow` marked every
      link followed (missing JavaScript-added and entity-encoded cases), and other bots' directives decided
      indexability. Fixed by Claude Sonnet 5.6, with the same two patterns in the live probe, the crawl's
      robots block and the inline-script scan; tests added. Offline rerun on the saved uisge run: 0 unknown
      links, discovery-surface and outside-href figures unchanged (status probes not rerun). Awaiting
      re-review.
- [ ] Round 6, Codex (GPT), on `7194be8`: confirmed round 5; two findings. Bots missing from a fixed list
      (e.g. applebot) leaked `X-Robots-Tag` directives into the generic scope, and a `nofollow` in pre-render
      HTML decided follow state on a rendered page. Fixed by Claude Sonnet 5.6: agents are recognised by
      syntax (comma-joined values that cannot be settled are reported unknown; the package parser is ticket
      433), and pre-render `nofollow` on an HTTP crawl's rendered page is unknown. Tests added. Offline rerun
      on the saved uisge run: no figure changed. Awaiting re-review.
- [x] Round 7, Codex (GPT): PASS WITH NITS. The nit was fixed before merge.
- [x] Merged in [PR #121](https://github.com/user256/crawler_cli/pull/121), and linked with `link-skill` from the master checkout.

## Run on uisgebeatha.co.uk

`runs/uisge-discovery-20261130/` (gitignored): `findings.md` and `discovery-controls/`.

## Builder

Claude Opus 5.5, 2026-11-30. Round 4 to 6 fixes: Claude Sonnet 5.6, 2027-01-01.

Renumbered from 429 to 432 on 2027-01-01: 429 was also taken on master by the
`--js` robots ticket. Earlier commit messages on this branch still say 429.
