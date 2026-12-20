# Account Routing Context

## Reset drain timing

Reset drain uses whole-hour buckets relative to selection time so that quota
resetting in 2 hours is consumed before quota resetting in 20 hours. Resets
5 and 30 minutes away share a bucket and retain remaining-quota preference;
3599 and 3600 seconds fall in different buckets. Exact timestamp ordering would
remove that same-bucket preference, while a configurable bucket size would add
unnecessary setup. Existing eligibility gates, secondary-to-primary reset
fallback, and unknown-reset handling still apply. The separate earlier-reset
preference retains day buckets for the secondary window (the primary window
uses remaining seconds). See the
[reset drain requirement](spec.md#requirement-reset-drain-routing).

## Purpose

The normative routing contract is in [spec.md](spec.md). This context explains
why transient health is replica-local and how drained accounts return to normal
routing without becoming permanently invisible behind healthier accounts.

## Account usage limits

Account usage limits reserve part of an account's standard quota for direct use. They are optional hard policies, separate from advisory routing preferences and from upstream rate-limit status. One evaluator in `app/core/usage/account_limits.py` serves routing, account summaries, and warmups, so they agree on window shapes, freshness, and thresholds. See the usage-limit requirements in [spec.md](spec.md) for the contract and the [change record](../../changes/archive/2026-10-02-add-account-usage-limits/context.md) for the editor mapping and migration history.

The stored policy is a default maximum-used percentage with optional 5-hour and weekly overrides. For example, a 10% default leaves roughly 90% reserved: once a current observation reaches 10% used, new work is not dispatched to the account. With 54% used and an 80% cap, the provider reports 46% remaining, of which 20% is reserved and 26% is usable. The editor asks for reserves and stores maximum-used percentages.

Decisions and constraints:

- The limit is observation-bound. Delayed observations and work already sent upstream can overshoot it; nothing predicts a request's cost.
- Missing or stale data blocks an enabled policy, because a reset deadline alone does not prove the window is empty. Unavailable placeholders are current-state evidence but never numeric history. They are written only while a policy is enabled (re-read when a poll returns, so an enable during the fetch still fails closed); a disabled account keeps its last measurements, as before this feature.
- Toggles send only the enabled flag, so a stale tab cannot restore an older percentage. Enabling a policy that another client removed fails instead of restoring cached values.
- Selection caches stay fast: capped observations invalidate selection immediately, and uncapped ones keep the throttled refresh. Final owner authorization reads committed policy, status, and telemetry in one database snapshot and never trusts the cache. Peer replicas rely on the existing invalidation and TTL fallback.
- Shared transports authorize each new turn after their last wait, outside the bridge pending-response lock, with a bounded read. A denial affects only the unsent turn; dispatched work keeps its owner and settlement. A failed read returns HTTP 503 and keeps the transport.
- Warmup authorization works on transient copies of the account, so its settlement commits cannot write an older policy over a newer operator edit.
- Selection checks the invalidation generation after every await that precedes returning an account (affinity persistence, recovery-probe commitment, process-seed persistence). After affinity persistence or probe commitment it releases provisional admission and retries against fresh inputs on a bounded budget, so ambient cache invalidation does not fail requests; after process-seed persistence it fails closed with `selection_state_changed`. Committed affinity and seeds are kept, because a sibling request may already rely on them.

Rejected websocket requests retain one settlement-only retry in their registered
finalization task. Provisional gate and admission ownership are released first;
the scope keeps its bounded wait if settlement stalls, so other pending requests
and the connection lease can still be cleaned up. Bridge rejection defers
cancellation through request cleanup and required retirement. Repeated settlement
failures retain the existing warning and stale-reservation recovery behavior.

Reserve presentation follows the evaluator's weekly/monthly precedence. Fresh
weekly usage can supersede an old monthly row in both the summary and editor.
When a weekly reserve constrains the primary donut, its reduction remains reserved,
not consumed: an unused Plus account with capacities 225/7560 and a 1% weekly
maximum shows 75.6 usable, 149.4 reserved, and zero consumed primary credits.

Failure example: a bridge turn passes queue admission while its account is at 5% against a 10% limit, then waits for serialized dispatch. A refresh records 10% during the wait. The final check rejects the unsent turn with `account_usage_limit_reached` and releases its queue and lease accounting, while earlier turns on the bridge finish normally.
## Reauthentication warning state

`reauth_required` means refresh-token exchange needs operator repair; it does not
prove that the stored access token is unusable. Such accounts remain eligible
for ordinary requests and retain sticky, bridge, file, response, and realtime
ownership while the access token remains unexpired. Proactive refresh is skipped.
At known access-token expiry, selection and bridge reuse reject the account
locally: movable soft affinity may fail over, while hard account-owned continuity
remains fail-closed. Before expiry, an upstream rejection plus permanent forced-
refresh failure excludes the account only from that request's remaining movable
retries. Paused, deactivated, deleted, and security-ineligible accounts retain
their hard exclusions.

## Replica-local soft health

Error counts, backoff, health tiers, and probe streaks are advisory signals.
They deliberately stay in memory: a different replica may have observed a
different network path, and persisted `status`, `reset_at`, and `blocked_at`
remain the authoritative cross-replica gates.

An account moves from draining to probing only after the fixed quiet period.
Probing is validation, not a permanent low-priority state. Health-tier-aware
selection therefore gives the oldest due probing account one bounded admission
opportunity when healthy accounts would otherwise mask it. The existing
selection timestamp supplies the cadence and fair ordering. Unbound and fallback
sticky selection reversibly reserve that timestamp under the runtime lock before
sticky database work, preventing concurrent requests from consuming the same
interval. The reservation carries both that timestamp token and the runtime
version it observed. Both must still match before the final lease and after
selection-state persistence; otherwise the request releases the reservation and
retries from the newer health state. Sticky selection returns one provisional
desired-state mutation instead of writing during selection. The caller applies
it only after cap classification, lease admission, state persistence, and the
probe CAS; a stale probing snapshot or fail-closed cap result therefore cannot
delete or replace the current owner. A successful rebind collapses the former
delete-plus-upsert sequence into one atomic upsert. Reserve/release remains separate from the
health-observation version used by Force Probe settlement. Recovery therefore
needs no scheduler, random sampling, or operator setting.

## Relative first-token latency weighting

The weighted strategies discount an account whose recent first-token latency
on small, low-effort, unqueued, single-attempt `normal` turns sits above the
fleet by more than a deadband (retried or capacity-waited WebSocket/bridge rows
are skipped because their latency would charge a failed attempt, and possibly
another account's, to the destination). The signal is fleet-relative rather than an absolute threshold so
that an upstream-wide slowdown stays neutral and no operator has to know what
"slow" means for a given model or hour. It is a soft weight floored at 0.5,
never an exclusion: a slow account keeps at least half of its share so the
window keeps sampling it and the discount lifts within the hour once it
recovers. There is no setting because the weight is self-calibrating and
bounded; the alternative available today, `routing_policy=preserve` on the
slow accounts, is a hard exclusion that idles their capacity and goes stale as
cohort membership drifts. The per-account estimate trims the slowest decile
before averaging: the slow cohort is bimodal (a large share of its turns reason
before the first token), so a median would sit on the fast mode and miss the
share, while a plain mean would follow a single stall. Established sticky and
continuity owners never move because of the weight; only fresh weighted draws
and the destinations of reroutes that already exist are affected.

Example: eleven accounts answer in about 1.7 s and nine in about 2.0 s with a
40% share of 6 s reasoning turns. The fleet reference is 1.7 s, the slow
cohort's trimmed mean is about 3.3 s, so each slow account is drawn with half
of its credit weight while conversations already bound to it stay put.

## Relative per-model output-throughput weighting

First-token latency misses the dominant per-account speed difference observed
in production (2026-09-09, 24 h of Codex traffic, rows with more than 200
output tokens): on `gpt-5.6-sol` nine accounts streamed at a p50 of 39-40
tok/s while ten streamed at 66-75 tok/s (one at 108), with the same first-token
latency (7-8 s at 60k+ cached input); on `gpt-6-astra` the same accounts were
uniform at 44-56 tok/s. Throughput is therefore a property of the (account,
model) pair. The second signal samples, per account **and per model**, the
total output tokens over the generation span (`latency_ms -
latency_first_token_ms`) of successful, unqueued, single-attempt `normal` turns
with at least 200 output tokens, on any input size and reasoning effort, and
compares each account's estimate with the fleet median **for the model being
selected**. Evidence on one model never contributes to another, so an account
slow on sol keeps its full astra weight, and a build without a requested model
(quota planner) leaves the signal neutral.

Why total output tokens: the upstream reports `output_tokens` including
reasoning tokens. With reasoning summaries requested the first summary delta
is the first token, so the reasoning runs inside the span and the total is
what the span produced; without summaries the whole reasoning prefix sits
inside the first-token latency and the sample overstates the span's
throughput by `total / visible` -- several-fold on a turn that reasons for
longer than it answers. No numerator is exact for both kinds of turn (visible
tokens alone would under-read every summary-streaming turn by the same
factor). The total is kept because the comparison is fleet-relative: fresh
draws spread clients across accounts, so the summary/no-summary mix is shared
and the per-account medians move together; a median only shifts when more
than half of an account's samples are inflated, and the fleet reference only
when more than half of the accounts' medians are. Inflation reads fast, so it
never discounts the account it lands on.

Why a median: unlike first-token latency, throughput is not bimodal -- it is
the serving path's speed, largely independent of the prompt -- so a median
neither hides a mode share (the reason the TTFT estimator trims instead) nor
follows a single stalled stream (network pause, slow client) or a short burst.
The 200-token floor keeps the quantization of `tokens / duration` small.

Why the minimum, not the product: both signals measure the same defect -- a
slower serving path -- from two angles. An account slow on both would be
punished twice for one cause and drop below the 0.5 floor either signal
promises. The combined multiplier is the smaller of the two; the transition log
names which signal set it (`signal=ttft|tps|both|none`), the model and which
signal moved (`changed=`). Each signal is gated at its own scope: first-token
per account (one TTFT transition is one line however many models are
requested), throughput per (account, model) so alternating sol and astra
requests do not flap it. Only non-neutral throughput weights are retained, so
the per-model bookkeeping is bounded by the models an account is discounted on,
not by the model strings clients send.

Example: on the sol fleet above the reference is the median of the nineteen
per-account medians, 66 tok/s. Each 40 tok/s account is drawn at `40 / 66 =
0.6` of its credit weight for sol requests; its astra draws are unchanged
because the astra fleet is uniform. If one of those accounts also had a slow
first token (multiplier 0.5), its sol weight would be 0.5, not 0.3.

## Constraints and failure modes

- Eligibility, quota, cooldown, model, security, and local concurrency-cap
  checks still precede health-tier choice.
- A selectable sticky owner is retained; probing recovery uses unbound or
  fallback selection rather than moving an established owner.
- Hard-sticky fail-closed ownership does not let saturated fallback accounts
  bypass local concurrency caps. Saturated otherwise-available fallbacks return
  the stable local cap reason even when another under-cap fallback is unusable.
  Availability is compared over complete pre-cap and post-cap pools because
  opportunistic eligibility depends on what other foreground capacity exists;
  once a local cap reason is established, opportunistic error translation does
  not replace it. Nor can the post-cap selector revive an under-cap account that
  remains only a transient-backoff fallback.
- A lease race, stale persistence snapshot, or other local selection failure
  releases the provisional timestamp. After selection successfully returns a
  probe, a later caller cancellation may still postpone the next attempt by one
  quiet interval; that conservative bound cannot starve the account permanently.
- An ordinary sticky mutation runs after admission commits. If that database write
  fails, the request releases its local lease but retains the committed selection
  timestamp; attempting to decrement the shared runtime version would make
  concurrent health settlement ambiguous.
- A recovery probe can write provisional affinity before its reservation
  commits. It compares the observed owner and timestamp at the write. A refresh
  advances the timestamp even when both writes share a clock tick. Cancellation
  waits for the write result before cleanup considers restoring the prior row.
  Restoration also checks that the provisional owner and timestamp are current
  and that the row still represents live continuity.
- A first thread that needs a process seed defers a discretionary probe while a
  healthy account can serve the request. The ordinary write binds the thread
  and inserts the seed together.
- Rate-limit grace can keep an under-cap soft owner just before its reset. At
  capacity, a spillable request can use a sibling while retaining its affinity.
- A failed real request can drain the account again through the ordinary error
  path. Recovery never permits replay after downstream output is visible.
- Restarting a replica clears advisory health as before; persisted account
  status is unchanged.

## Example

Accounts A and B are healthy while C is probing after an upstream incident.
C's last selection is older than the quiet interval, so the next unbound
health-tier-aware selection admits C once. Existing sessions on A and B stay in
place. Budget and account routing-policy preferences cannot mask this bounded
recovery pass. A successful request advances C's local probe streak; C is not due for
another bounded admission until the interval elapses. Three successful
observations restore healthy routing, while an intervening failure restarts
recovery.

## Operational notes

The dashboard Force Probe action can accelerate validation on the replica that
handles the operator request. Only an accepted 2xx probe contributes to local
recovery; operators should inspect `probe_status_code` when an account remains
unused. Non-2xx results, persistent quota exhaustion, and high usage correctly
keep the account out of healthy routing. Successful settlement reloads standard
usage and applies the same weekly/monthly and zero-primary-capacity normalization
as ordinary selection, so plan-specific windows cannot be omitted, mistaken for
short windows, or evaluated for a quota the plan does not have.
Settlement is discarded if newer replica-local runtime activity arrives while
that snapshot is loading, preventing an older probe success from clearing a
later failure.

## Pausing an already open direct WebSocket

Selection-time eligibility does not protect later turns on an existing socket.
The sender checks the shared routing-availability cache after admission waits,
without a database query for each frame. A newly connected socket can look up
a missing account once to cover imports that have not reached the local
snapshot. The existing invalidation bus governs cross-replica convergence.

For example, after account A completes response R, pausing A rejects a new
`response.create` that references R, while an already dispatched response can
finish. Reactivating A lets the client retry the same delta and parent on the
same socket. The rejection releases only that request's reservations; it does
not move the conversation to another account or add an account-health penalty.
