## Context

The production log at lines 193083–193099 records an idle expiration, reuse of the same prompt-cache bridge two seconds later, and an image send failing on that socket with the correct ambiguous-replay warning. Lines 188597–188604 record the same upstream terminal correctly reaching a matched request. The defect is the generation remaining reusable, not the terminal's HTTP error mapping.

## Goals / Non-Goals

- Mark only the generation that receives the exact structured upstream code; keep account selection and continuity rules as-is.
- Preserve normal matched-terminal settlement. Retire through the existing ownership-aware lifecycle; settle remaining pending work rather than entering a close-driven retry.
- No timers, configuration, generic-close reclassification, or changes to image replay eligibility.

## Decisions

- Fence synchronously before event matching can suspend. The existing drain flag excludes ordinary reuse but allows a reserved unanchored handoff and does not guard the final physical send after durability awaits. Keep an expiration marker and check it at dispatch, before counting a send attempt.
- Do not use a premature generic closed flag as the only fence: registry pruning and close paths can otherwise cancel the reader that owns the terminal. Let the reader finish the terminal and retire using the shared close/settlement path.
- Recreate through ordinary routing. Generation-scoped alias cleanup and durable owner epochs remain authoritative, including for a late predecessor close.
