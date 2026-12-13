## Context

Provider usage snapshots aggregate overlapping clients. A change between two samples cannot be attributed reliably to a key.

## Goals / Non-Goals

Give one key a percentage of operator-calibrated capacity. Keep its routing unchanged. Do not infer subscription entitlements, change role grants or pool counters across independent keys.

## Decisions

Use the existing limit as a fixed safety ceiling. Store the optional policy together as nullable JSON text. Compute one plan histogram per affected admission from eligible accounts within assignment scope. Keep temporary exhaustion in the denominator to avoid double-counting consumption. Apply the lower ceiling inside the conditional reservation update. Use existing window boundaries and settlement.

## Risks / Trade-offs

Token mix and pricing can change. Actual settlement can exceed a reservation. Unknown plans contribute zero. During a mixed-version deployment old workers enforce only fixed ceilings. Upgrade all workers before enabling shares and disable shares before downgrade.
