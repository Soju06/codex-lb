## 1. Settings and tiers

- [x] 1.1 Add `http_responses_session_bridge_complete_transcript_capture_enabled`
  (default `false`) to `Settings` with the sensitive-content justification.
- [x] 1.2 Add the T4 tier entry in `app/core/config/tiers.py`.
- [x] 1.3 Bump the settings-fields budget in
  `.github/simplicity-budgets.toml` (97 -> 98) with the why-not-a-default
  justification in the same diff.
- [x] 1.4 Add the env row to `docs/reference/settings.md`.

## 2. Pure helpers

- [x] 2.1 Add `terminal_output_is_valid` and the spool materializer
  `materialize_output_items_from_events` to `complete_transcript.py`, built on
  the merged identity/echo helpers.
- [x] 2.2 Keep the module side-effect free and unit-test the new helpers,
  including the empty-terminal-output and malformed-spool shapes.

## 3. Capture writer

- [x] 3.1 Add the relay collector `_record_http_bridge_response_output` with
  per-index added/done identity checks and fail-closed invalidation; call it
  from the relay dispatch only while the flag is enabled.
- [x] 3.2 Collect the canonical output items per request state; the collection
  is a no-op while the flag is off.
- [x] 3.3 Fence persistence on `event_spool_complete` in
  `_update_http_bridge_operation_state`; materialize the durable spool when
  the live collector is empty; drop over-bound captures without truncation.
- [x] 3.4 Extend `update_operation` in the repository and coordinator with the
  transcript fields; carry them on the owner-fence retry path.
- [x] 3.5 Add the post-append capture write on the batcher terminal path.

## 4. Verification

- [x] 4.1 Unit tests for the collector and materializer, including malformed
  frames, duplicate indexes, identity mismatches, and the flag-off no-op.
- [x] 4.2 Repository persistence test: transcript fields land only with the
  completeness marker; defaults stay conservative without them.
- [x] 4.3 Run migration topology, Ruff, architecture, cancellation, timing
  seam, and settings-tier checks.
