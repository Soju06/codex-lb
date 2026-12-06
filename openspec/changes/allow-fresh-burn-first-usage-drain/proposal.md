## Why

Runtime health synchronization marks an account `DRAINING` once its primary usage reaches 85% or its secondary usage reaches 90% (`DRAIN_PRIMARY_THRESHOLD_PCT` / `DRAIN_SECONDARY_THRESHOLD_PCT`). Fresh selection then narrows candidates to the best health tier before applying the `burn_first` preference (`_select_account_preferring_budget_safe` via `_best_health_tier_states`). A `burn_first` account that has crossed a drain threshold is therefore never selected for fresh traffic while any healthy account exists, and the last 10-15% of the quota an operator marked as expendable goes unused.

The maintainer recorded the policy for this case in #578 on 2026-08-06: a usage-draining `burn_first` account joins fresh selection only when a separately selectable healthy fallback exists, so a mid-turn rejection near the limit always has somewhere to fail over to. Without a fallback, behavior must equal today's. #1603 by [jaekwonhong](https://github.com/jaekwonhong) implemented that decision and was closed unmerged by its author; this change ports that logic onto current `main` and carries the same decision forward. The commit that ports it lists jaekwonhong as co-author.

## What Changes

- An owner-free fresh request (unbound, or a soft-sticky key with no mapping yet) may select a `burn_first` account whose `DRAINING` tier is caused only by quota usage.
- That exception applies only when at least one other healthy account is selectable for the same request.
- Accounts draining because of recent errors, accounts at 100% in either window, existing soft-sticky owners, hard-continuity owners, unresolved owner-bearing requests, and the `sequential_drain` / `reset_drain` / `single_account` strategies are unaffected.
- When no healthy fallback is selectable, the original candidate pool goes through the existing routing path unchanged.
- The fallback check runs only when a qualifying usage-draining `burn_first` candidate exists, so deployments without one pay no extra selection pass.
- Weighted routing still performs one authoritative draw, and the account returned is that draw's winner.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `account-routing`: fresh selection may exhaust a usage-only draining `burn_first` account when a healthy fallback exists.

## Impact

- Code: `app/modules/proxy/_load_balancer/sticky_selection.py`, `app/modules/proxy/_load_balancer/unbound_selection.py`, `app/modules/proxy/load_balancer.py`.
- No API, database, configuration, or dashboard changes. No new settings; the behavior follows the existing per-account `burn_first` policy.
- Refs #578 (implements Q2; Q4 live-trace evidence is attached to the PR, not to this spec).
