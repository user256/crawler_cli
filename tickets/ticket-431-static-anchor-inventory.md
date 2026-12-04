# Static anchor inventory for Migration Manager

Status: ready for independent QA (revision is the commit containing this file). Builder: Codex/GPT.

Export an explicitly versioned, bounded per-page static HTTP(S) anchor inventory, including off-host links, without changing crawl frontier policy. Distinguish complete empty documents from partial or unavailable extraction, including truncated bodies and browser baselines. Independent review pending.

Based on v0.3.0; upgrading to current master and deploying a crawler release need separate integration. Per-page evidence is not a run-wide coverage guarantee. Focused engine, contract and policy tests passed.

The follow-up `frontier-coverage/1` summary reports the terminal frontier,
observed admission-limit omissions and scope/operational signals. It always
leaves source scope coverage unknown: sitemap discovery, off-host filtering,
resume history and unobserved pages prevent a full census. Review pending.
