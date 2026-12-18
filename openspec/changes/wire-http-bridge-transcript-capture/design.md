## Context

Transcript capture and recovery are separate stacks. The schema-only release
(`add-http-bridge-transcript-core`) expanded `http_bridge_operations` and
shipped the deterministic identity/echo/deduplication helpers, then kept both
stacks unwired. This change wires the capture writer as the first gated
follow-up; the recovery reader remains a later release.

## Decisions

- Gate the writer behind one T4 kill switch,
  `http_responses_session_bridge_complete_transcript_capture_enabled`
  (default `false`). Transcripts retain sensitive prompt/output content, so
  enabling capture cannot be a default; explicit `true` is the opt-in, and
  reverting to `false` stops all new capture writes immediately.
- Keep the bounds as module constants, not settings. The 8 MiB capture budget
  follows the never-tuned-tunables precedent: a bound that no deployment can
  legitimately tune would only cost a settings field, tier, budget, docs row,
  and a getattr default seam. The over-bound capture is dropped, never
  truncated, so a partial transcript is never marked complete.
- Collect the canonical terminal output in the relay from the durable spool's
  representation (`raw_payload`, the pre-rewrite frame the spool stores),
  reusing the merged identity/echo helpers. Every malformed lifecycle frame,
  duplicate output index, identity mismatch, or unfinished added item
  invalidates the whole collection instead of persisting a partial view.
- Fence persistence on `event_spool_complete`: the terminal spool append is
  the completeness boundary. A live collector can hold items even when a
  durable event write failed, so a persisted payload is only marked complete
  when the spool itself committed every event.
- When the live collector holds no items (the Codex shape that carries output
  only on `response.output_item.done` with an empty terminal `output`), the
  durable spool is materialized with the merged pure
  `materialize_output_items_from_events` helper instead of persisting the
  empty terminal array as authoritative.
- Persist only the output-item columns (`response_output_items_json`,
  `response_output_items_complete`, `transcript_version = 1`) through
  `update_operation`'s existing owner fence. The replay-input snapshot
  (`response_replay_input_*`) belongs to the recovery reader's release and is
  left unwired.
- The batcher terminal path gets its capture write only after the terminal
  append commits; a failed or dropped append never reaches the transcript
  columns. The non-batcher append path already settles through
  `_update_http_bridge_operation_state`, and the grouped terminal path reuses
  the same settle point.
- Capture failures never delay or fail the live terminal response: every read
  and persistence step is best-effort behind the existing try/except.

## Non-goals

- No replay-input snapshot, recovery reader, or replay dispatch changes.
- No new Alembic revision; the schema-only release's columns are reused.
- No dashboard toggle: the flag is a T4 environment kill switch like the
  bridge kill switch itself.
- No edits to archived OpenSpec records.
