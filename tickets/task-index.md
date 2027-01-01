# Unfinished task index

Authoritative detail lives in each ticket and in [ticket-queue.md](./ticket-queue.md).
This index tracks unfinished work, its builder and its independent QA.

| Task | Status | PR | Remediation | Builder | QA |
| --- | --- | --- | --- | --- | --- |
| Robots origin isolation and truncated responses | Merged in #132; no release | [#132](https://github.com/user256/crawler_cli/pull/132) | None | Codex/GPT-6 | Port held #129/#130 safety fixes independently of /10; Claude static review found no blockers and did not run tests; full suite passed (2,283 passed, 75 skipped), and isolated Portal-policy probe passed; four new regression cases fail on old master. No producer release. |
| Reject sitemap DTDs to reduce XML parser exposure (Portal 4114) | Merged (`f4d3b95`) | [#122](https://github.com/user256/crawler_cli/pull/122) | — | Codex/GPT-6 | Claude Sonnet (version unknown), `f50f41a`: no defects found; 130 tests passed, 4 skipped. Plain and compressed DTD rejection and ordinary sitemap cases checked. Did not review release integration or every XML entry point. |
| [431](ticket-431-crawler-zero-milroys.md) crawler_cli zero: fix Milroy's report false positives B1–B12 | Merged (`683df9c`); keep row until hub-pages follow-up is ticketed | [#124](https://github.com/user256/crawler_cli/pull/124) | Hub-pages definition deferred (reviewer accepted) | Claude Opus 5.5 | Codex/GPT-6.1-terra, 4 rounds: FAIL → FAIL → PASS WITH NITS (`f1b51e2`) → PASS WITH NITS (`d384599`); all findings fixed. Builder ran full suite + Postgres: 2,342 passed, 4 skipped; reviewer sandbox could not bind localhost/Postgres. |
| [432 URL discovery controls skill](./ticket-432-url-discovery-controls-skill.md) | Merged; no release | [#121](https://github.com/user256/crawler_cli/pull/121) | — | Claude Opus 5.5; Claude Sonnet 5.6 | Codex (GPT): 3 rounds fixed, rounds 4 to 6 found defects, all since fixed. Round 7: PASS WITH NITS; the nit was fixed before merge. |
| [430 run-level collectors](./ticket-430-technical-audit-run-level-collectors.md) | Merged; no release | [#139](https://github.com/user256/crawler_cli/pull/139) | — | Claude | Codex, 8 rounds: PASS |
| Blank User-Agent under `--impersonate`, false robots directive conflicts (184) and header/cookie scoping | Merged; no release | [#140](https://github.com/user256/crawler_cli/pull/140) | [436](./ticket-436-request-identity-gaps.md), [435](./ticket-435-destination-guard-gaps.md) | Claude | Codex, 10 rounds: PASS WITH NITS |
| [433 repeated response headers](./ticket-433-repeated-response-headers.md) | Merged; no release | [#141](https://github.com/user256/crawler_cli/pull/141) | — | Claude | Codex, 6 rounds: PASS after one finding was withdrawn as pre-existing |
| [409 audit probe producers](./ticket-409-new-audit-replaces-old.md) | Merged; no release | [#138](https://github.com/user256/crawler_cli/pull/138) | [435](./ticket-435-destination-guard-gaps.md) | Claude | Codex, 6 rounds: PASS |
| Release 0.4.0 preparation (version, changelog, ticket records) | In QA; not tagged or published | [#142](https://github.com/user256/crawler_cli/pull/142) | — | Claude Sonnet 5.6 | Codex, round 1: FAIL (five wording findings); fixed, awaiting re-review |
| [434 Link header canonical ignored](./ticket-434-link-header-canonical-ignored.md) | Proposed | — | — | — | — |
| [435 redirect-time checks](./ticket-435-destination-guard-gaps.md) | Proposed | — | — | — | — |
| [436 request-identity gaps](./ticket-436-request-identity-gaps.md) | Proposed | — | — | — | — |
| [437 robots.txt carries credentials](./ticket-437-robots-requests-carry-credentials.md) | Proposed | — | — | — | — |
