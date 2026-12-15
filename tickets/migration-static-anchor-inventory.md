# Static anchor inventory for Migration Manager

Status: in progress; independent review and integration remain. Builder: Codex/GPT.

Export an explicitly versioned, bounded per-page static HTTP(S) anchor inventory, including off-host links, without changing crawl frontier policy. Distinguish complete empty documents from partial or unavailable extraction, including truncated bodies and browser baselines. Independent review pending.

Based on v0.3.0; upgrading to current master and deploying a crawler release need separate integration. Per-page evidence is not a run-wide coverage guarantee. Focused engine, contract and policy tests passed.

The follow-up `frontier-coverage/1` summary reports the terminal frontier,
observed admission-limit omissions and scope/operational signals. It always
leaves source scope coverage unknown: sitemap discovery, off-host filtering,
resume history and unobserved pages prevent a full census. Review pending.

The producer must leave the static inventory unavailable when challenge
detection is disabled: an HTTP 200 interstitial is not proof of a source page.
This does not guarantee detection of every possible challenge; review and
end-to-end evidence remain required.

Kimi reviews found false-complete cases involving incomplete pages, failed
admission, resumed runs, sitemap omissions and invalid documents, plus
unrecognised backends and malformed anchors. Remediations through producer code
revision `ad92e6f` fail closed and have focused regression coverage. A later
robots declaration now takes precedence over an earlier guessed sitemap URL.
Kimi's later review hit its usage limit before completion; no exact-head
independent approval is claimed. The `/3` artifact is incompatible with the
currently pinned `/2` Portal worker until explicitly adapted and released.
Trusted run provenance, current-master integration, worker compatibility and
end-to-end acceptance remain outstanding.

2026-12-10: Claude found that URL resolution can erase a bare empty query that
Portal identity treats as distinct. The draft marks ambiguous anchors, document
URLs and base URLs partial, including control-character variants, instead of
claiming a complete inventory. Claude static re-review passed after fixes. A
local real-CLI crawl produced an actual /3 artifact that the staged Portal
translator kept partial; the existing /2 worker rejected that same artifact,
and the crawler exited nonzero. This cross-repository test is opt-in via
MM_PORTAL_WORKTREE; it is not a released producer, worker integration, trusted
seal or readiness-signing test. Main-branch reconciliation and final QA remain.

- 2026-12-15 — Forward-porting the prototype from v0.3.0 to current master. Current master already uses artifact /9, so the combined contract uses /10. Portal support, exact release provenance and Claude QA remain outstanding. Earlier ticket number 431 collided with an unrelated merged ticket; this file is now unnumbered pending a project ticket claim.

- 2026-12-15 — Claude reviewed forward port `1696fbd` and found compatibility regressions: migration evidence downgraded normal exit statuses, and malformed sitemap entries discarded valid siblings. Remediation is in progress; coverage signals remain conservative and consumers must inspect them, regardless of generic crawl status. No QA pass claimed.

- 2026-12-15 — Claude re-review of `72ee3af` requested further changes: credential-bearing anchors, resume flag semantics, enqueue-failure accounting and budget exit handling. Remediated in the next revision; guessed sitemap failures remain conservatively unverified, and static-anchor evidence is scoped strictly to raw HTML anchors. Final Claude review, Portal integration and acceptance remain.

- 2026-12-15 — Claude reviewed `3ba0132`: prior four defects resolved; review identified lost historical resume status, robots sitemap-discovery uncertainty and budget documentation, plus browser/backslash URL ambiguity. Scope remains unknown on resumed runs, robots proof is required and ambiguity remediation is in progress. Final approval not claimed. Full suite at `3ba0132`: 2305 passed, 76 skipped.

- 2026-12-15 — Claude re-reviewed backslash guard at dd09379: safe for reviewed cases; requested document-URL ambiguity protection and noted query-string sensitivity. Follow-up adds conservative guards and documents query retention. Final acceptance, robots discovery provenance, resumed history and review remain open.

- 2026-12-15 — Added explicit unknown robots sitemap and prior-session evidence states and mark known unreachable robots sitemap sources failed. This does not certify robots response completeness or recover prior sessions. Downstream must reject unknown. Focused regression, sitemap and artifact suites passed (39 tests). Claude QA pending.

- 2026-12-15 — Claude reviewed 2ee4dbe: no defect in that delta, but a false sitemap failure flag could be read as success when robots discovery is unknown. Corrected by reporting null for unverified sitemap failure state and unknown on resumed runs; 16 focused tests pass. Downstream must reject unknown; no final acceptance claimed.
