## Proposed scope

Prune expired records before admission and preserve active poison. Keep rejected
evidence in a bounded reserve keyed by the complete existing bridge session key.
Give a reserved record the rejected arm's original deadline, subject to an
approved fixed maximum. Neither a repeat for that key nor activity on other
keys refreshes it. Purging the record leaves no process-wide poison flag. Reuse
the same scoped predicate in durable re-arm, submission and streaming.

A reserve has finite capacity. Once it fills, a lossy exact-key registry cannot
preserve every additional fact. Report capacity exhaustion to the operation that
attempted the rejected arm and keep known poison for tracked keys. Where a
durable record exists, consult it through the existing bounded load before
authorizing continuation. Capacity refusal must not masquerade as a known-dead
anchor. Leave closure of excess keys without durable evidence undecided.

## Owner decisions

- What entry cap, reserve cap and maximum lifetime should take effect?
- Where persistent state cannot be read or does not exist, should the affected
  operation return a retryable capacity refusal or use the current poison-
  preserving soft cap? The first cannot guarantee detection in a future request
  unless some scoped state survives. The second cannot guarantee a hard bound.
- What action should callers take when the reserve arm fails, and what retry
  policy belongs at that operation's boundary?

Keep existing metrics free of raw keys. The draft needs a current-main runtime
implementation and controlled tests before it is ready.
