## Why

The dashboard "活跃对话" (active conversations) statistic counts `COUNT(DISTINCT request_logs.conversation_id)`, but `conversation_id` is only detected from client headers for two user-agent families (`codex` → `thread-id`, `opencode` → four session headers). On this deployment the dominant traffic is DeepSeek Harness (`deepseek-harness` user-agent, ~97% of requests), which sends none of those headers, so every row persists `conversation_id = NULL` and the statistic is permanently 0 while thousands of requests flow through the proxy. Verified read-only against the live store: 8,552 requests in the last 7 days and 28,136 all-time rows, with zero non-null `conversation_id` values (UA mix: `deepseek-harness` 8,347, `ai-sdk` 126, `codex_cli_rs` 65, `Python-urllib` 14 — none sends a recognized conversation header).

The request payload already carries a conversation-stable identity that the proxy derives for soft connection locality: `inferred_http_bridge_key()` hashes `(model, instructions, initial context up to and including the first user message)` into `http-history:<sha256>`. Measured on the same live store, the derived key clusters exactly like conversations: 8,373 DSH requests over 7 days share only 387 distinct sticky keys, and the largest key covers 295 requests across ~2 hours on a single model.

## What Changes

- Extend the request-log client-metadata helper `_request_log_client_fields()` with an optional `payload` parameter. When no user-agent header rule yields a conversation ID and a typed Responses payload is supplied, fall back to `inferred_http_bridge_key(payload)` instead of returning `None`.
- Thread the payload into the helper at the three call sites that carry proxied Responses traffic: the HTTP streaming path (`_stream_with_retry`), the HTTP-bridge preparation path (`_prepare_http_bridge_request`), and the bridge preflight-error path.
- Header-based detection keeps priority: a client-supplied `thread-id` / session header always wins over the derived key, and the derived keys are namespace-prefixed (`http-history:` / `http-conversation:`) so they can never collide with a client-supplied value.
- No routing, continuity, account-selection, or upstream behavior changes: the fallback only affects the observability column. No new settings, no schema change, no migration, and no historical backfill — existing NULL rows stay NULL and the statistic counts forward from deploy.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `proxy-runtime-observability`: the conversation-metadata requirement gains a payload-derived fallback for requests whose user-agent matches no header rule; the "unsupported harnesses produce null metadata" scenario is narrowed to "no usable header and no derivable payload key".

## Impact

- Affected code: `app/modules/proxy/_service/support.py` (helper signature plus fallback), `app/modules/proxy/_service/streaming/retry.py`, `app/modules/proxy/_service/http_bridge/request_submit.py`, `app/modules/proxy/_service/http_bridge/streaming.py` (pass the payload at three call sites).
- Affected tests: `tests/unit/test_proxy_utils.py` — new cases for the payload fallback (header precedence, `http-history:` shape, `http-conversation:` shape, unanchorable payload, `payload=None` unchanged, stability across appended turns). The existing unsupported-user-agent null test keeps its payload-free control path and stays valid unchanged.
- No API request/response schema change, no frontend change, no new settings or `CODEX_LB_*` env vars, no migration. Paths without a typed Responses payload (control, transcription, file ops, warmup, realtime, thread-goal, model-source logging) keep header-only detection and may still persist NULL.
- Non-goals: historical backfill of existing NULL rows; deriving keys on the compact path (`ResponsesCompactRequest` is a different type); replacing or rewriting client-supplied IDs.
