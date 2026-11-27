## Why

`RoutingAvailabilityCache` is the only freshness signal behind the HTTP-bridge
session reuse check (`_http_bridge_session_account_active`). It maps
`RATE_LIMITED` / `QUOTA_EXCEEDED` to *routable* so a short burst cooldown keeps
its warm bridge session — but the same rule strands a session on an account
whose 5-hour window is exhausted for the whole window (natural recovery is
hours away), turning every later turn of a working conversation into a
`usage_limit_reached` 429 while fresh accounts sit idle. The two cases need
different answers: a cooldown measured in seconds is worth waiting out on the
warm socket; a window reset hours away is not.

## What Changes

- Extend the routing-unavailable derivation: an account whose committed status
  is `RATE_LIMITED` / `QUOTA_EXCEEDED` is routing-unavailable for bridge-session
  reuse when its reset horizon is far — `reset_at` is unknown, or more than
  `_EXHAUSTED_FAR_RESET_SECONDS` (600 s, the same line
  `sticky_selection.rate_limit_far_away` already draws) away.
- A near reset (≤ 600 s) keeps the account reusable, preserving the
  cooldown-state reuse the current design intends.
- The snapshot carries `(status, reset_at)`; local-mark retention now drops a
  mark only once the committed row is routable again (recovery is
  self-healing — no manual clear).
- Selection is untouched: the selector never consults this signal, so account
  eligibility, drain order and budget gates behave exactly as before.

## Impact

- `app/modules/proxy/account_cache.py` only. `helpers.py` needs no change: the
  reuse check already calls `is_account_routing_unavailable`, and the new rule
  flows through it. No migration, no settings, no client-visible contract.
- Behaviour: a bridge session whose account is far-exhausted stops being
  reused on the next request; the request re-enters selection and lands on the
  next eligible account (under `sequential_drain`, the next account in drain
  order — verified live). When the window resets and the usage refresher
  commits `ACTIVE`, the snapshot says routable again and a surviving session
  can be reused, restoring warmth.
- Cross-replica: the snapshot is rebuilt on every `account_routing` bump
  (poller interval 0.5 s), so the release converges within the existing
  cache-invalidation bus bound. Marks set while a refresh is in flight still
  survive that refresh.
- Out of scope: hard-anchored requests (previous-response, file, durable
  operation, routing policy owners) still never cross accounts; that ownership
  invariant is unchanged.
