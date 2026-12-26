## Why

`ModelRefreshScheduler._refresh_as_leader()` built `active_account_plans` only
from accounts in `AccountStatus.ACTIVE`. When the sole account for a plan (such
as `team`) entered `RATE_LIMITED` or `QUOTA_EXCEEDED`, the next 5-minute model
registry refresh dropped that account and its plan from `account_plans`,
`plan_models`, and `model_accounts`. Subsequent retries for threads owned by
that account flipped from `502 previous_response_owner_unavailable` to
`503 continuity_owner_policy_conflict` ("Required continuity owner is outside
the eligible account policy"), and the account stayed missing from the catalog
even after its quota reset until the next refresh cycle.

## What Changes

- Keep upstream model fetches limited to `AccountStatus.ACTIVE` accounts.
- Compute `retained_account_plans` over `ACTIVE`, `RATE_LIMITED`, and
  `QUOTA_EXCEEDED` accounts and pass it as `active_account_plans` to
  `ModelRegistry.update()` so temporarily limited accounts and sole-account
  plans retain their last-known catalog entries while `PAUSED`, `DEACTIVATED`,
  and `REAUTH_REQUIRED` accounts continue to be pruned.
- When no `ACTIVE` accounts exist but at least one `RATE_LIMITED` or
  `QUOTA_EXCEEDED` account exists, skip clearing the model registry and
  reconcile from the persisted snapshot instead.

## Impact

- Affected spec: `model-catalog-compat`
- Affected code: `app/core/openai/model_refresh_scheduler.py`
