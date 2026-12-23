# Change: wire HTTP bridge transcript capture

## Why

The `add-http-bridge-transcript-core` release expanded the durable schema and
shipped the deterministic transcript helpers, but deliberately left capture
unwired: on `main` nothing imports `complete_transcript` outside its unit
test, and the change's design doc reserves capture and recovery as separate
later releases, each gated behind its own flag. Without a writer, the
transcript-core columns stay permanently empty and the recovery reader has no
material to reconstruct a replay from. This change delivers that first gated
release — the capture (writer) stack — while keeping the recovery reader for
its own follow-up.

Captured transcripts retain sensitive prompt and output content, so the writer
is opt-in: the new flag defaults to `false` and the default-off release keeps
the schema-only request path untouched.

## What Changes

- Add one T4 kill switch, `http_responses_session_bridge_complete_transcript_capture_enabled`
  (default `false`), for the gated transcript-core capture writer. Bounds are
  module constants, not settings: the capture budget follows the
  constantize-never-tuned-tunables precedent and keeps the settings budget at
  one field.
- Collect the canonical terminal output per bridge request in the relay:
  `response.output_item.added`/`done` identity checks keyed by `output_index`,
  terminal `response.completed` validation, and fail-closed invalidation on
  malformed frames, duplicate indexes, or identity mismatches. Collection is a
  no-op while the flag is off.
- Persist the collected output into `response_output_items_json` /
  `response_output_items_complete` with `transcript_version = 1` when — and
  only when — the terminal spool append committed and the operation snapshot
  reports `event_spool_complete`. When the live collector holds no items, the
  durable spool is materialized with the merged pure
  `materialize_output_items_from_events` helper (the empty-terminal-output
  Codex shape). An incomplete, invalid, or over-bound collection never reaches
  the transcript columns.
- Extend `update_operation` (repository and coordinator) with the two
  transcript-write fields behind the existing owner fence; the retry path
  carries the same fields.
- Keep the replay-input snapshot (`response_replay_input_*`) unwired: it
  belongs to the recovery reader's release.

## Capabilities

### Modified Capabilities

- `responses-api-compat`

## Impact

This is a writer-only, default-off release. With the flag unset the relay,
terminal persistence, and database writes behave exactly as the schema-only
release. No endpoint, schema, migration, or recovery read path changes.
