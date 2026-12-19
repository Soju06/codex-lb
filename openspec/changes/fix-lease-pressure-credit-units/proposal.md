## Why

`_state_from_account` in `app/modules/proxy/load_balancer.py` previously computed leased-token pressure by dividing the leased token estimate (up to 10,240 tokens) by the plan's credit capacity (e.g., 7,560 credits for Plus) and multiplying by 100. Because tokens and credits have different units, a single open stream lease added 135 percentage points and saturated the account to 100% effective usage. Once every candidate was clamped to 100%, `relative_availability` scored all candidates at zero and fell back to recency/ID/seed ordering over effective usage, and the sticky secondary-budget gate could not move threads off near-exhausted accounts.

## What Changes

- Express leased-token pressure in percentage points as `lease_token_weight * leased_tokens / max_lease_estimate`, where `max_lease_estimate` is the bounded single-request lease estimate (`8,192 + 2,048 = 10,240` tokens), so one full-size lease adds `lease_token_weight` percentage points regardless of plan.
- Cap runtime-pressure inflation strictly below `100%` (`99.9%`, preserving higher below-100% persisted values) whenever persisted usage is below `100%`, so runtime pressure alone cannot mark an unexhausted account `100%` used.
- When every candidate in `relative_availability` has a zero score (or zero effective draw weight), rank the fallback by persisted usage before `last_selected_at`, `account_id`, or `selection_seed`.
- Add unit and integration regression coverage for the two-Plus-account `95%` vs `38%` scenario with open stream leases.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `account-routing`: align leased-token routing pressure units, prevent runtime pressure from clamping below-100% usage to 100%, and order zero-score `relative_availability` fallback by persisted usage.

## Impact

- Affects `app/modules/proxy/load_balancer.py` (`_state_from_account`) and `app/core/balancer/logic.py` (`_select_relative_availability`).
- No database schema, migration, settings surface, or API contract changes.
