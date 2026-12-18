## Design

### Replacing Busy Codex Bridges on Unanchored Full-History Steer

1. In `_stream_via_http_bridge`, pass `replace_busy_codex_session=True` via `_call_with_supported_optional_kwargs` to `_get_or_create_http_bridge_session` whenever the inbound request has `previous_response_id is None`, `effective_payload.previous_response_id is None`, no `conversation`, and `_http_bridge_payload_looks_like_full_resend(payload)` is true. Using `_call_with_supported_optional_kwargs` keeps existing test stubs that monkeypatch `_get_or_create_http_bridge_session` working without signature changes.
2. Inside `_get_or_create_http_bridge_session`, right before checking `if reusable:`, if `reusable and replace_busy_codex_session` and the existing `codex_session` is open with `pending_requests` or `queued_request_count > 0` and `previous_response_id is None`:
   - Set `reusable = False` and `replaced_busy_codex_session = True`.
   - Set `reconnect_requested = True` and `retire_after_drain = True` on `existing.upstream_control`, and pin `preferred_account_id = existing.account.id` if unset so the replacement opens on the same account without disturbing the in-flight request's stream delivery or durable detach semantics.
   - Set `created_session.skip_durable_anchor_rehydration_once = True` on the newly created replacement session.
3. Immediately after acquiring the session in `_stream_via_http_bridge`:
   - If `skip_durable_anchor_rehydration_once` is set on the session, consume it and clear `durable_full_resend_anchor_count` and `durable_full_resend_anchor_fingerprint` so the steer dispatches its full history unanchored on the replacement socket.

### Preventing Lagging Durable Lookup Rollback on Live Reused Sessions

When a live reused session already holds `session.last_completed_response_id` and a lagging `durable_lookup` on the same `durable_session_id` (or when `session.durable_session_id is None`) reports a different `latest_response_id`, clear `durable_full_resend_anchor_count` and `durable_full_resend_anchor_fingerprint` so durable rehydration does not overwrite the live session's newer in-memory anchor.
