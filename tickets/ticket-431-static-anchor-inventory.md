# Static anchor inventory for Migration Manager

Status: ready for independent QA (revision is the commit containing this file). Builder: Codex/GPT.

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

Kimi's independent review of `4801ed0` found incomplete pages and failed
frontier admission could still report a complete run, and off-host exclusions
were absent from omission signals. It also found unrecognised browser backends
could certify rendered output. Remediation is in progress; exact-head review
and release/Portal integration remain outstanding.
