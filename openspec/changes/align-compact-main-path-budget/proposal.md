# Change Proposal: Align the compact main-path budget with Responses streams

## Why

`/responses/compact` speaks the same long-running upstream Responses protocol
as an ordinary Responses stream, but its default 180-second request budget
leaves only a 150-second upstream window once the settlement reserve
(`min(30, max(1, 0.2 * remaining), 0.5 * remaining)`) is taken. Slow but
valid compact turns therefore fail locally with `upstream_request_timeout`
before their upstream result arrives.

## What Changes

- raise the default `compact_request_budget_seconds` from 180 to 900 seconds,
  giving compaction an ~870-second upstream window (5.8x the former 150 s)
  while staying within the existing default `proxy_account_lease_ttl_seconds`
  (900 s) so the `account-lease-ttl-covers-compact-budget` invariant holds
  unchanged;
- make the core compact client apply the configured
  `compact_request_budget_seconds` as its total timeout when no per-request
  remaining-budget override is present, and the smaller of the two when both
  are; there is still no second compact timeout setting;
- keep the compact SSE idle deadline independent of the total budget: the
  per-request override when present, otherwise `stream_idle_timeout_seconds`.

The stale-lease reclaim TTL (`proxy_account_lease_ttl_seconds`,
`DEFAULT_LEASE_TTL_SECONDS`) is deliberately **not** changed. For compact
`response_create` leases, reclaim also waits until the already-established
request deadline; the normal TTL remains a lower bound. Ordinary noncompact
leases keep the existing TTL behavior, and stream leases are unchanged.

## Impact

- Compaction: a valid long compaction gets up to ~870 s upstream instead of
  150 s. Explicit smaller dashboard/environment budgets and cancellation keep
  their current behaviour; the remaining-budget override can still shorten the
  upstream call.
- Automations (coupled consequence, acknowledged here): the scheduler's run
  reclaim window is `max(30, max(pinned, current budget) + 30)`
  (`automations` spec, "Scheduler is safe in multi-replica deployments"), and
  each account dispatch claim records its own acquisition time. Its account
  attempts share one deadline anchored to that time. Predispatch and retry
  delays consume this budget, and an expiry before dispatch fails the run
  without logging an upstream ping. Settlement remains outside the compact
  timeout. With the new default a claim killed without an orderly
  release (SIGKILL, OOM, rolling restart) becomes reclaimable after 930 s
  instead of 210 s. The reclaim formula is unchanged: the current-budget
  extension can shrink, but the pin still protects a pin-aware owner. Drain
  active pre-pin claims before changing the budget during a rollout from those
  versions.
- Admission control: ordinary noncompact `response_create` leases become
  reclaimable once the 900 s lease TTL elapses, with no stream grace; the next
  selection or acquisition reclaims them. The +60 s stream grace applies to
  stream leases only. Compact response-create leases also keep their
  established request deadline as a floor, so they are reclaimed no earlier
  than that deadline.
