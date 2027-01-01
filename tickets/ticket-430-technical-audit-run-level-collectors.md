# Ticket 430: technical-audit leaves four run-level checks unavailable on every run

## Problem

On a normal, complete open crawl (`uisge-audit-20261120c`, 4,490 URLs),
`technical-audit` reports these contract checks as `unavailable` with
"The deterministic collector for this control did not run":

- `audit-run-integrity` (needs only crawl/job metadata, which `run_context`
  already holds: run ID, status, timestamps, scope, frontier counts)
- `url-host-and-variants` (legacy `url-variants-and-soft-404`)
- `robots-controls`
- `sitemap-integrity` (legacy `current-robots-and-sitemaps`)

None of them is in `_IMPLEMENTED_CHECK_REPORTS`, so `_complete_contract_checks`
always fills them with `_unavailable_contract_check`. Before PR #118 (ticket
409), `technical-audit` had opt-in `--fetch-current-robots-sitemaps` (ticket
192) and `--probe-url-variants` (ticket 193) collectors that fed the legacy
IDs. PR #118 dropped both flags and `url_variant_audit.py`.
`current_site_files.py` is still there and is used only by `reconcile-sources
--fetch-current-sitemaps`. The `_collect_run_current_site_files` docstring
still names the removed flag.

The question runner answers the related questions (Q1–Q4, Q26, Q70, Q93, Q96…)
from observation bundles, but the `technical-audit` JSON and workbook show
these controls as never collected.

## Tasks

- [x] Decide the intended home for each check.
- [x] Implement `audit-run-integrity` from `technical_audit_context()`.
- [x] Re-attach current robots and sitemap collection behind
      `--fetch-current-robots-sitemaps`.
- [x] URL-variant/soft-404 probes: not collected by `technical-audit`; the
      check points to `technical-audit-observations` and the question runner
      (the probe itself is separate work).
- [x] Tests on fixtures with no network.

## Outcome (done, merged in [PR #139](https://github.com/user256/crawler_cli/pull/139))

- Final independent QA: Codex, 8 rounds, PASS.

- Builder: Claude (Sonnet). Branch `feature/ticket-430-run-level-collectors`.
- `audit-run-integrity` is `pass` only for a finished, unresumed, uncapped run
  with no recorded errors; anything missing is `partial`. Open and list runs
  write an end-of-crawl record in `crawl_metadata` (page limit, resume, error
  counts, robots-blocked URLs). Runs crawled before this change lack some
  fields and so report `partial`.
- QA (Codex, on e150cff) failed the first head with eight findings; round two
  confirmed those fixes and raised four more. Those are fixed on the branch and
  were re-reviewed; round three raised four more, also fixed and awaiting
  re-review. Round four passed run integrity and raised three
  robots/sitemap points, also fixed: robots.txt is capped after decoding on
  every path (at least 500 KiB), a 304 is untested, and a sniffed binary is
  marked truncated. Sitemap and robots fetches declare their purpose and are
  read up to the full response limit whatever their name or label. A live run and round five then found: a sitemap
  reached by several redirecting paths was counted once per path (now read once,
  keyed by final URL, with the other routes listed as aliases); truncation was
  judged before challenge escalation; a configured size cut was labelled a
  sniff; `Charset=` crashed decoding; and 408 could become a finding. All fixed,
  awaiting re-review. Round six
  (after the live run passed on 4,061 URLs): the candidate queue is bounded; a
  guessed path's identical copy is set aside and shown, while declared or listed
  files are never merged; a guessed path serving HTML means no sitemap there;
  repeats report both kinds; an untested first response is not judged. Fresh open and list crawls of a local fixture site (redirect,
  HTML and plain-text 404s, PDF, robots-blocked URL) pass run integrity in CI.
- Round seven: only URLs admitted to a queue are remembered (the rest are
  counted as omitted references) and indexes drop their child lists; sitemap and
  page identity uses a digest of the full URL, so query variants stay distinct
  while displayed redacted; `lastmod` is checked on every occurrence.
- `technical_audit_context()` again returns `seed_origins`,
  `authorization_scope_active`, `authorization_scope_digest` and
  `portal_connection_policy_active`. PR #118 had dropped them, which broke
  `reconcile-sources --fetch-current-sitemaps` and left its scope guards dead.
- Not covered: sitemap discovery truncation during the crawl itself
  (`sitemap_max_urls`, `sitemap_max_depth`) is not recorded by the engine.
  Checks computed from saved reports still take a capped or resumed run with
  status `complete` as complete; Q26 no longer reads Healthy for one.

## Related: orphan-candidates on the same run

The audit at `runs/uisge-20261120/technical-audit.json` lists all 3,695
sitemap URLs (homepage included) as orphan candidates. That audit was produced
by the stale `feature/technical-audit-183` checkout that the main `.venv`
runs. That checkout is 136 commits behind `origin/master`, and its
`orphan_pages` is `frontier.parent_id IS NULL`, so every sitemap-seeded URL is
an orphan. Master's graph-based `orphan_pages` returns **0** candidates for
the same run. No code change is needed. Rerun the audit from master.
