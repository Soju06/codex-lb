## 1. Implementation

- [x] 1.1 Change reset drain to whole-hour buckets while preserving other routing strategies.
- [x] 1.2 Cover same-day reset ordering, hour boundaries, and retained same-hour quota preference.
- [x] 1.3 Sync the account-routing requirement and context.

## 2. Verification

- [x] 2.1 Run relevant selector and load-balancer tests and Python lint checks.
- [x] 2.2 Run strict change and canonical OpenSpec validation.

Verification: 510 passed, 3 existing skips; full Ruff, architecture, and type checks passed.
OpenSpec 1.3.0 strict change and account-routing validation passed. Full spec
validation reports the same 8 unrelated failures on the untouched base and candidate.
