## Context

`burn_first` tells the balancer an account's quota is expendable and should be spent before `normal` accounts. The health tier ladder (`HEALTHY` -> `DRAINING` -> `PROBING`) is evaluated before that preference. Usage alone moves an account to `DRAINING` at 85% primary or 90% secondary, so `burn_first` stops working at exactly the point where the operator wants the remainder spent.

Example (Plus accounts, weekly windows): account B is `burn_first` at 89% weekly and account A is `normal` at 2% weekly. B serves fresh traffic. At 90% B enters `DRAINING`, `_best_health_tier_states` returns `[A]`, and every new conversation goes to A until B's weekly window resets with about 10% unspent. With this change, B keeps receiving fresh traffic until it reaches 100%; a rejection near the limit fails over to A.

The maintainer decision (#578, 2026-08-06) and review of #1603 fix the shape:

1. Fallback-required: admit the usage-draining `burn_first` account only when a separately selectable healthy fallback exists.
2. No-fallback path equals today's behavior. Failing the fallback proof must not remove candidates from the pool.
3. Gate the fallback probe on a qualifying candidate existing.
4. Fresh soft-sticky keys pinning to a nearly exhausted `burn_first` account are accepted as inherent to `burn_first` given the fallback guarantee.

## Goals / Non-Goals

**Goals:**

- Spend the remaining quota of a usage-only draining `burn_first` account on owner-free fresh requests while a healthy fallback exists.
- Keep error-induced draining, recovery-probe precedence, sticky ownership, hard continuity, and explicit drain strategies unchanged.
- Keep one authoritative weighted draw and its logs describing the returned account.

**Non-Goals:**

- Changing drain thresholds or the health state machine.
- Reallocating existing soft-sticky mappings or hard-continuity owners.
- The per-window threshold questions in #578 (Q1/Q3 are already addressed on `main`).
- New settings, API fields, migrations, or dashboard changes.

## Decisions

### Opt-in flag on the shared budget-safe selector

`_select_account_preferring_budget_safe` is shared by unbound, fresh sticky, and owner paths. Add a default-off `allow_usage_draining_burn_first` parameter. `run_unbound_selection_path` enables it when there is no required account and no unresolved ownership requirement; `_select_with_stickiness` enables it only when no mapping exists and no unresolved ownership requirement is present. Every other caller keeps the default.

Alternative: change `evaluate_health_tier` for `burn_first` accounts. Rejected: it would also affect sticky and continuity paths and could drain the last usable account with no fallback.

### Placement

Evaluate the exception after recovery-probe admission (so probing accounts are not starved) and before best-health-tier narrowing. Classify the candidates before the recovery-probe pass, because that pass clears an account's error count once its error backoff (30 s at three errors) expires, while the health tier counts those errors as drain evidence for 60 s. Skip it for `sequential_drain`, `reset_drain`, and `single_account`, which bypass health-tier pool ordering by design.

### Usage-only classification reuses `evaluate_health_tier`

A candidate qualifies when it is `ACTIVE`, `burn_first`, currently `DRAINING`, below 100% in both windows, and `evaluate_health_tier` reports `DRAINING` for a copy with error evidence cleared and `HEALTHY` for a copy with usage cleared. No threshold constants are duplicated.

Alternative: treat `error_count == 0` as usage-only. Rejected: it diverges from the error-window logic in the health evaluator.

### Fallback proof without a discarded draw

Only when a qualifying candidate exists, run a deterministic `single_account` selection over cloned `HEALTHY` states with backoff fallback disabled and the request's eligibility context, to prove a fallback is selectable. Then perform one authoritative selection over cloned healthy states plus the qualifying candidates (normalized to `HEALTHY` only for tier comparison), and return the original state for the winner. The `burn_first` preference inside `select_account` decides between them as it does for healthy accounts.

If the proof fails, skip the exception and continue with the original pool unchanged.

## Risks / Trade-offs

- A request on a nearly exhausted account can hit `usage_limit_reached` mid-turn -> the fallback requirement keeps ordinary failover available.
- Shared-selector change could leak into sticky/continuity paths -> default-off flag, enabled only by the two fresh call sites, with regression coverage on the owner paths.
- The fallback proof costs one extra selection pass -> only when a qualifying candidate exists.

## Migration Plan

None. Rollback restores the previous ordering; no persisted state changes.

## Open Questions

None.
