## 1. Pre-implementation evidence

- [x] 1.1 Live-store read-only probe: 8,552 requests / last 7 days and 28,136 all-time rows, `conversation_id` non-null count = 0; UA mix `deepseek-harness` 8,347, `ai-sdk` 126, `codex_cli_rs` 65, `Python-urllib` 14 (none send a recognized conversation header).
- [x] 1.2 Confirm `request_logs.session_id` is unusable as the fallback: generated per request as `http_turn_{uuid4().hex}` (`app/modules/proxy/affinity.py:688`); 8,164 sessions in 7 days each hold exactly 1 request, so the card would degenerate into a request count.
- [x] 1.3 Confirm the payload-derived key is conversation-shaped: 8,373 DSH requests / 7 days share 387 distinct `sticky_key_hash` values; the largest covers 295 requests across ~2 h on one model.
- [x] 1.4 Confirm `inferred_http_bridge_key` is pure (no anchor-index mutation, no TTL, no api-key input), unlike the stateful `_derive_prompt_cache_anchor` (`v2t-…` minted keys, thread-anchor index).

## 2. Spec

- [x] 2.1 Author the change folder with the MODIFIED `proxy-runtime-observability` requirement delta.
- [ ] 2.2 Strict OpenSpec validation. The `openspec` CLI is not installed in this environment (`which openspec` finds nothing); the delta was authored against the repo's existing change-folder convention (proposal / tasks / specs/<capability>/spec.md with `## MODIFIED Requirements`). Run `openspec validate` where the CLI is available before archiving.

## 3. Implementation

- [x] 3.1 `_request_log_client_fields` gains an optional `payload` parameter and falls back to `inferred_http_bridge_key(payload)` when no header rule matches; header detection keeps priority and blank headers still fall through.
- [x] 3.2 Pass the payload at `_stream_with_retry` (`streaming/retry.py`), `_prepare_http_bridge_request` (`http_bridge/request_submit.py`), and the bridge preflight-error path (`http_bridge/streaming.py`).
- [x] 3.3 No other call site changes: payload-free paths (control, transcription, file ops, warmup, realtime, thread-goal, model-source logging) keep header-only detection.

## 4. Tests

- [x] 4.1 Unit: header rules keep priority over the derived key (codex `thread-id`, opencode ordered fallback, blank-header fall-through, case/whitespace).
- [x] 4.2 Unit: derived shapes — `http-history:<sha256>` for a transcript with history, `http-conversation:<sha256>` when `payload.conversation` is set, `None` for a single-turn payload with no history signal, `None` when `payload is None`.
- [x] 4.3 Unit: derived key is stable across appended turns of the same conversation and differs across conversations.
- [x] 4.4 Existing `test_conversation_id_is_null_for_unsupported_useragent_request_path` stays valid (payload-free control path) — green.
- [ ] 4.5 Dashboard overview suite: 4 failures (`unable to open database file`) reproduce identically on the clean tree (verified via `git stash`) — a pre-existing environment limitation of this sandbox, not caused by this change. Re-run in an environment where the integration DB can be created.

## 5. Verification and deploy

- [x] 5.1 `pytest tests/unit/test_proxy_utils.py -k client_fields` → 19 passed (12 pre-existing parametrized cases + 7 new). Full file: 1,424 passed; the 4 failures (`chat_startup_probe…`, `stream_unkeyed_owner_rewrite…`) reproduce on the clean tree.
- [x] 5.2 `ruff check` clean on all touched files. `ruff format --check` still flags `request_submit.py` and `test_proxy_utils.py` regions this change never touches (pre-existing drift, reproduced on the clean tree) — intentionally not reformatted to keep the diff one-concern.
- [x] 5.3 Byte-hash backup of the five touched files under `CLB/patches/conversation-id-payload-fallback-20261128/`; scheduled task `codex-lb (local test)` (pythonw `.local-deploy/launch_hidden.pyw`, State Running) recorded before restart.
- [x] 5.4 Deployed: `POST /internal/drain/start` → in_flight 1→0, restart_blocking true→false → `Stop-ScheduledTask` → port free → `Start-ScheduledTask` → `/health/ready` 200 with `draining:false`. PID 21600 → 20972. Live traffic accepted (spawned clb-provider session, two turns, all rows `status=success`).
- [x] 5.5 Dashboard acceptance via `GET /api/dashboard/overview?timeframe=7d`: `summary.metrics.conversations = 3` and `conversationRequests = 7` (≈2.3 requests per conversation) — the card is no longer structurally zero. Live DB: 7 of 9 post-restart rows carry `http-history:<sha256>`, and one key repeats across four requests of the same conversation, proving per-conversation stability in production.
