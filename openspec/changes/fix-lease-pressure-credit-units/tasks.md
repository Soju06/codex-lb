## Tasks

- [x] Fix leased-token pressure in `_state_from_account` to scale in percentage points by `max_lease_estimate` (`10,240` tokens) instead of dividing tokens by plan credits.
- [x] Keep runtime pressure from pushing below-100% persisted usage to `100%` in `_state_from_account`.
- [x] Update `_select_relative_availability` fallback to rank by persisted usage before recency, account ID, or selection seed when all scores are zero.
- [x] Add unit and integration regressions covering Plus `95%` vs `38%` with open stream leases, pressure capping, and zero-score fallback.
- [x] Run lint, typecheck, simplicity/contributor checks, OpenSpec validation, and unit/integration test slices.
