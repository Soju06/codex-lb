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

## Decisions

- **Capacity and lifetime:** Keep the 1,024-entry primary registry cap, a
  128-entry key-scoped reserve for active poison admissions, and a fixed
  1,200-second maximum reserve lifetime (one maximum retry-circuit cooldown plus
  one half-open lease) locked at first reserve insertion.
- **Exhausted reserve with existing evidence:** When both the primary registry and
  reserve are full, admission fails without allocating a new entry and logs the
  rejection with a hashed key and reason (without exposing the raw key). Existing
  same-key retry-circuit poison evidence remains honored for planning and
  submission, and a subsequent durable load installs a fence once capacity frees.
- **Exhausted reserve without local or durable evidence:** When both the primary
  registry and reserve are full and a key has neither a local retry circuit nor a
  durable record, log the failed admission without exposing the raw key and allow
  requests to continue under existing evidence rules rather than returning a
  retryable refusal. This preserves hard memory bounds without blocking session
  routing or leaking key material.
