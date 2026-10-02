## 1. Regression coverage (product path)

- [ ] 1.1 Integration test through the proxy route: two accounts, `burn_first` at secondary 92% (usage-only `DRAINING`) and `normal` healthy; a fresh request is routed to the `burn_first` account.
- [ ] 1.2 Same setup with recent error evidence on the `burn_first` account: routed to the healthy account.
- [ ] 1.3 `burn_first` at 100%: not admitted.
- [ ] 1.4 No healthy fallback (only the draining `burn_first` account, or fallback filtered by model/status/quota): routing matches `main` (last-resort behavior preserved).
- [ ] 1.5 Existing soft-sticky owner and hard-continuity owner are not rebound.
- [ ] 1.6 Unresolved owner-bearing request does not enable the exception.
- [ ] 1.7 Due recovery probe keeps precedence.
- [ ] 1.8 Weighted strategy: one winner log line, returned account matches it.
- [ ] 1.9 `sequential_drain`, `reset_drain`, `single_account` unchanged.

## 2. Implementation

- [ ] 2.1 Usage-only drain classifier built on `evaluate_health_tier`.
- [ ] 2.2 Default-off `allow_usage_draining_burn_first` on `_select_account_preferring_budget_safe`, evaluated after recovery-probe admission and before best-health-tier narrowing; fallback probe gated on a qualifying candidate.
- [ ] 2.3 Enable it from `run_unbound_selection_path` (no required account, no unresolved ownership) and from `_select_with_stickiness` (no existing mapping, no unresolved ownership).
- [ ] 2.4 Single authoritative selection; return the original state for the winner.

## 3. Verification

- [ ] 3.1 Targeted pytest for selection, sticky, continuity, and the new integration tests; full suite before PR.
- [ ] 3.2 `ruff check`, `ruff format --check`, `ty check`, `openspec validate allow-fresh-burn-first-usage-drain --strict`, `openspec validate --specs --strict`.
- [ ] 3.3 Dogfood on the fork deployment with one `burn_first` account past a drain threshold; record selection log lines and `usage_history` showing the account spent past 90% weekly with no `usage_limit_reached` surfaced to clients (also the #578 Q4 evidence).
