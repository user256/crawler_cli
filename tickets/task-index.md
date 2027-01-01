# Unfinished task index

Authoritative detail lives in each ticket and in [ticket-queue.md](./ticket-queue.md).
This index tracks unfinished work, its builder and its independent QA.

| Task | Status | PR | Remediation | Builder | QA |
| --- | --- | --- | --- | --- | --- |
| Robots origin isolation and truncated responses | Merged in #132; no release | [#132](https://github.com/user256/crawler_cli/pull/132) | None | Codex/GPT-6 | Port held #129/#130 safety fixes independently of /10; Claude static review found no blockers and did not run tests; full suite passed (2,283 passed, 75 skipped), and isolated Portal-policy probe passed; four new regression cases fail on old master. No producer release. |
| Reject sitemap DTDs to reduce XML parser exposure (Portal 4114) | Merged (`f4d3b95`) | [#122](https://github.com/user256/crawler_cli/pull/122) | — | Codex/GPT-6 | Claude Sonnet (version unknown), `f50f41a`: no defects found; 130 tests passed, 4 skipped. Plain and compressed DTD rejection and ordinary sitemap cases checked. Did not review release integration or every XML entry point. |
| [431](ticket-431-crawler-zero-milroys.md) crawler_cli zero: fix Milroy's report false positives B1–B12 | Merged (`683df9c`); keep row until hub-pages follow-up is ticketed | [#124](https://github.com/user256/crawler_cli/pull/124) | Hub-pages definition deferred (reviewer accepted) | Claude Opus 5.5 | Codex/GPT-6.1-terra, 4 rounds: FAIL → FAIL → PASS WITH NITS (`f1b51e2`) → PASS WITH NITS (`d384599`); all findings fixed. Builder ran full suite + Postgres: 2,342 passed, 4 skipped; reviewer sandbox could not bind localhost/Postgres. |
| [432 URL discovery controls skill](./ticket-432-url-discovery-controls-skill.md): skill + script joining a crawl, sitemap snapshot and Index Monitor inspection data to audit what URLs the site feeds crawlers | Ready for QA | [#121](https://github.com/user256/crawler_cli/pull/121) | — | Claude Opus 5.5; Claude Sonnet 5.6 | Codex (GPT): 3 rounds fixed, 4th round FAIL on `7d4f698`; those findings fixed, awaiting re-review |
