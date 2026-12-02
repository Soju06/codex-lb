## Scope

The original branch combined durable row merging, abandonment debt, pending
suppression, cross-replica reconciliation, settlement ordering and rollback.
Keep that proposal independent of #2345's cleanup identity and generation
fences. Preserve those fences if this work lands.

The original branch would defer durable-only poison revocation to a subsequent
request, after both settlement and fresh-anchor registration succeed. That
request would have to accept a current, zero-failure, non-tombstone row before
clearing only the durable fence. A stale or unreadable row, a live abandonment
tombstone, incomplete settlement, or a concurrent local failure cannot authorize
cleanup. Weaker fences and first strikes remain protected. This draft does not
change the production revocation timing.

## Owner decisions

- Does delaying revocation until the next durable load provide a benefit worth
  the extra read and transient refusal relative to #2345's immediate recovery?
- What revision/ownership criteria make replicated zero-failure evidence
  authoritative over a tombstone or concurrent settlement?
- What debt survives abandonment, what operation settles it, and which rollback
  state must be restored on cancellation or failed anchor registration?

No policy change should claim cross-replica safety until tested at the chosen
transaction and registration boundaries.
