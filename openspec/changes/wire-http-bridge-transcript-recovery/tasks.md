## 1. Settings and tiers

- [x] 1.1 Add `http_responses_session_bridge_complete_transcript_recovery_enabled`
  (default `false`) to `Settings` with the no-client-anchor justification.
- [x] 1.2 Add the T4 tier entry in `app/core/config/tiers.py`.
- [x] 1.3 Bump the settings-fields budget in
  `.github/simplicity-budgets.toml` (99 -> 100) with the why-not-a-default
  justification in the same diff.
- [x] 1.4 Regenerate `docs/reference/settings.md`.

## 2. Pure builders

- [x] 2.1 Add `build_complete_replay_payload`,
  `build_unanchored_root_replay_payload`, and
  `derive_replay_input_turn_count` to `complete_transcript.py`, built on
  the merged account-neutral replay validators.
- [x] 2.2 Keep the module side-effect free and unit-test the builders,
  including the self-contained-root, unknown-depth, and over-bound shapes.

## 3. Durable repository primitives

- [x] 3.1 Add `get_complete_transcript` (request/output chain without
  requiring SSE spool replay) with the turn/byte bounds and cycle guard.
- [x] 3.2 Add `rebind_operation_for_complete_transcript`: atomic rebind +
  spool reset (chunk and row backends) + recovery generation advance under
  the owner fence; a CAS-claimed `expected_recovery_dispatch_count` fences
  concurrent recoveries, and the rebind writes the durable `rebind_claim_id`
  claim token unique to the attempt.
- [x] 3.3 Extend `rollback_operation_before_dispatch` with the fenced
  `expected_recovery_dispatch_count` refund claim and the required
  `rebind_claim_id` token so compensation is fenced to the attempt that
  committed; extend `update_operation` and the coordinator with the
  replay-input snapshot fields.
- [x] 3.4 Add sqlite-backed CAS tests: chunk spool cleared on rebind,
  generation advance, stale-refund rejection, and a retried failed row
  advancing the generation again.

## 4. Recovery reader and trigger

- [x] 4.1 Add `_try_complete_transcript_recovery` with the flag gate,
  progress guard, hard-key retry-circuit generation capture, durable
  snapshot lookup, and bounded builder dispatch.
- [x] 4.2 Wire the single trigger site in the stale-anchor branch of the
  parsed upstream event handler; a successful recovery returns before the
  502 override and the fail-closed rewrite.
- [x] 4.3 Arm root recovery in the request-submit path for hard-continuity
  requests with a durable chain and no client anchor.
- [x] 4.4 Collect the replay-input snapshot on the terminal completion path
  while the flag is enabled, with the proven represented-turn depth and the
  positive over-bound marker for an unsnapshotted root.
- [x] 4.5 Run the pre-dispatch compensation on every recovery failure so a
  fenced rebind cannot strand the operation, presenting the attempt's
  `rebind_claim_id` token so a losing caller never refunds a concurrent
  winner's committed generation.

## 5. Verification

- [x] 5.1 Regression tests for the reader at the failing public path: flag
  off, progress guard, rebind success, turn/byte bounds, unknown root depth,
  pending-lock cancellation cleanup, dispatch-not-started rollback,
  concurrent-winner CAS loss, rebind failure, and the ambiguous-exception
  parametrization.
- [x] 5.2 Trigger-site tests: recovery-fired variant and fail-closed
  variants (flag off, reader declines) driving the real trigger path.
- [x] 5.3 Run migration topology, Ruff, architecture, cancellation, timing
  seam, and settings-tier checks.