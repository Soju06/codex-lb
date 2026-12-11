## Implemented scope

Admission prunes expired records and can evict weaker primary entries. It
retains active primary poison and allows up to 128 reserve entries beyond the
1,024 primary entries. A reserve record uses the full existing session key. Its
deadline is the first arm's deadline, capped at 1,200 seconds, the existing
maximum cooldown plus half-open lease. A repeat for that key and activity on
other keys leave that deadline fixed.

When the reserve is full, admission reports failure and logs a hashed key and
reason. It allocates no additional quarantine entry. If the retry circuit owns
poison evidence for that exact key, planning and submission continue honoring
that evidence through the existing circuit state. The durable load consults the
actual registry entry when deciding whether to arm, so the same row can install
a fence after a slot opens. Planning rechecks a known durable episode if the
reserve record expires while its cache is fresh. Capacity alone cannot drop a continuity anchor.

## Owner decisions

- What entry cap, reserve cap and maximum lifetime should take effect?
- Where persistent state cannot be read or does not exist, should the affected
  operation return a retryable capacity refusal or use the current poison-
  preserving soft cap? The first cannot guarantee detection in a future request
  unless some scoped state survives. The second cannot guarantee a hard bound.
- What action should callers take when the reserve arm fails, and what retry
  policy belongs at that operation's boundary?

The unresolved case is an exhausted reserve with no recoverable evidence for
the affected key. This candidate logs the failed admission and retains the
existing boundary for subsequent requests. Keep the follow-up decision open.
