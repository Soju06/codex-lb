## Why

When a Codex client issues an unanchored full-history mid-turn steer (`previous_response_id=None`, full-resend input, carrying `x-codex-turn-state`) while an in-flight turn still has `pending > 0` on the reusable WebSocket bridge session, pipelining the steer onto that busy session causes the proxy to inject the previous turn's `previous_response_id` before the in-flight response settles. When the interrupted turn completes upstream and advances the chain, the pipelined steer fails with `previous_response_not_found`, forcing `1/20 stream_incomplete -> 2/20 404` reconnects. Separately, a lagging asynchronous SQLite durable lookup can roll a live reused session's already-updated `last_completed_response_id` backwards to an older response ID.

## What Changes

- Add `replace_busy_codex_session` to `ProxyService._get_or_create_http_bridge_session` (called via `_call_with_supported_optional_kwargs` for unanchored full-resend requests) so a busy (`pending > 0`) `codex_session` is detached and marked `retire_after_drain=True` while a fresh same-owner replacement session is created.
- Add a one-shot `skip_durable_anchor_rehydration_once` guard on `_HTTPBridgeSession` so that replacement session skips stale durable anchor rehydration and dispatches full history unanchored.
- Prevent lagging `durable_lookup` rows on the same `durable_session_id` from overwriting a live reused session's newer in-memory `last_completed_response_id` snapshot.

## Capabilities

- **responses-api-compat**: Replace busy Codex bridge sessions on unanchored full-history steers and prevent lagging durable anchor rollback on live reused sessions.

## Impact

- Modified runtime files: `app/modules/proxy/_service/support.py`, `app/modules/proxy/_service/http_bridge/mixin.py`, `app/modules/proxy/_service/http_bridge/streaming.py`.
- Spec updated: `openspec/specs/responses-api-compat/spec.md`.
- Tests added: `tests/unit/test_proxy_http_bridge.py`, `tests/integration/test_http_responses_bridge.py`.
