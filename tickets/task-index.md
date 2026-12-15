# Unfinished task index

| Task | Status | PR | Remediation | Builder | QA |
| --- | --- | --- | --- | --- | --- |
| Robots origin isolation and truncated responses | In progress; master port | Pending | None | Codex/GPT-6 | Port held #129/#130 safety fixes independently of /10; Claude static review found no blockers and did not run tests; focused tests and isolated Portal-policy probe pass; full suite pending. No producer release. |
| Reject sitemap DTDs to reduce XML parser exposure (Portal 4114) | Merged (`f4d3b95`) | [#122](https://github.com/user256/crawler_cli/pull/122) | — | Codex/GPT-6 | Claude Sonnet (version unknown), `f50f41a`: no defects found; 130 tests passed, 4 skipped. Plain and compressed DTD rejection and ordinary sitemap cases checked. Did not review release integration or every XML entry point. |
| [431](ticket-431-crawler-zero-milroys.md) crawler_cli zero: fix Milroy's report false positives B1–B12 | Merged (`683df9c`); keep row until hub-pages follow-up is ticketed | [#124](https://github.com/user256/crawler_cli/pull/124) | Hub-pages definition deferred (reviewer accepted) | Claude Opus 5.5 | Codex/GPT-6.1-terra, 4 rounds: FAIL → FAIL → PASS WITH NITS (`f1b51e2`) → PASS WITH NITS (`d384599`); all findings fixed. Builder ran full suite + Postgres: 2,342 passed, 4 skipped; reviewer sandbox could not bind localhost/Postgres. |
