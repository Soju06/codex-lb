## 1. Regression coverage (product path)

- [x] 1.1 Integration test through the proxy route: two accounts, `burn_first` at secondary 92% (usage-only `DRAINING`) and `normal` healthy; a fresh request is routed to the `burn_first` account.
- [x] 1.2 Same setup with recent error evidence on the `burn_first` account: routed to the healthy account.
- [x] 1.3 `burn_first` at 100%: not admitted.
- [x] 1.4 No healthy fallback (only the draining `burn_first` account, or fallback filtered by status or cooldown): routing matches `main` (last-resort behavior preserved).
- [x] 1.5 Existing soft-sticky owner and hard-continuity owner are not rebound.
- [x] 1.6 Unresolved owner-bearing request does not enable the exception.
- [x] 1.7 Due recovery probe keeps precedence.
- [x] 1.8 Weighted strategies (`relative_availability`, `capacity_weighted`) with several `burn_first` candidates: exactly one draw, returned account is the drawn one with its original health tier, and the single winner log line names it.
- [x] 1.10 Opportunistic traffic: a usage-draining `burn_first` account below the emergency floor is spent when a healthy fallback exists; without a usable fallback routing matches `main`.
- [x] 1.11 The caller's clock decides the error window (frozen `now`: error 59s old blocks, 60s old qualifies); no `now` skips the exception.
- [x] 1.12 Errors past their backoff but inside the drain window (three errors, the last 45 s old) still exclude the `burn_first` account after the recovery-probe pass runs.
- [x] 1.13 A request with `redact_sensitive_details` logs `<redacted>` in place of account ids in the outcome record.
- [x] 1.9 `sequential_drain`, `reset_drain`, `single_account` unchanged.

## 2. Implementation

- [x] 2.1 Usage-only drain classifier built on `evaluate_health_tier`.
- [x] 2.2 Default-off `allow_usage_draining_burn_first` on `_select_account_preferring_budget_safe`, candidates classified before the recovery-probe pass (which clears expired error backoff), applied after recovery-probe admission and before best-health-tier narrowing; fallback probe gated on a qualifying candidate.
- [x] 2.3 Enable it from `run_unbound_selection_path` (no required account, no unresolved ownership) and from `_select_with_stickiness` (no existing mapping, no unresolved ownership).
- [x] 2.4 Single authoritative selection; return the original state for the winner.
- [x] 2.5 Log one INFO `Usage-draining burn_first outcome=...` record per evaluation with a usage-draining candidate (none otherwise), so the exception is verifiable on live traffic; account ids are masked when the request asks for redaction.

## 3. Verification

- [x] 3.1 Targeted pytest for selection, sticky, continuity, and the new integration tests; full suite before PR.
- [x] 3.2 `ruff check`, `ruff format --check`, `ty check`, `openspec validate allow-fresh-burn-first-usage-drain --strict`, `openspec validate --specs --strict`.
- [ ] 3.3 Dogfood on the fork deployment with one `burn_first` account past a drain threshold; record selection log lines and `usage_history` showing the account spent past 90% weekly with no `usage_limit_reached` surfaced to clients (also the #578 Q4 evidence).
