## Why

A zero deadline currently becomes the time of conversion. The next ordinary retry can claim a half-open probe for a cooldown that never existed, blocking a sibling. This isolates the clock conversion requested in issue #2272.

## What Changes

Preserve the no-cooldown sentinel during load, write and reconciliation. Positive deadlines retain the current admission behavior.

## Impact

HTTP bridge retry circuits on hard-affinity sessions. Existing durable rows remain readable. No schema or setting changes.
