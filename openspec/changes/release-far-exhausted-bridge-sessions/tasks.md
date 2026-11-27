## 1. OpenSpec

- [x] 1.1 Change folder `release-far-exhausted-bridge-sessions` (proposal, delta spec on `account-routing`, this task list) created before code.

## 2. Routing availability derivation

- [x] 2.1 `app/modules/proxy/account_cache.py`: snapshot carries `(status, reset_at)` per account; `refresh_from_db` selects `Account.id, Account.status, Account.reset_at`.
- [x] 2.2 New rule: committed `RATE_LIMITED` / `QUOTA_EXCEEDED` is routing-unavailable when `reset_at` is unknown or more than `_EXHAUSTED_FAR_RESET_SECONDS` (600 s) away; a nearer reset stays reusable.
- [x] 2.3 Local-mark retention drops a mark only when the committed row is routable again (recovery self-heals); marks set during an in-flight refresh still survive.
- [x] 2.4 `clear_unavailable` writes an `ACTIVE` row; class docstring records the cooldown-vs-window rationale.

## 3. Tests

- [x] 3.1 Unit: far exhaustion (rate-limited and quota-exceeded, known and unknown `reset_at`) is unavailable; near exhaustion stays reusable; active/paused/deactivated/reauth behaviour unchanged; unseeded snapshot keeps mark-only semantics.
- [x] 3.2 Unit: snapshot rebuild drops the mark on recovery and keeps it while far-exhausted.
- [x] 3.3 Regression at the failing surface: `_http_bridge_session_account_active` is False for a far-exhausted owner and True for a near-cooldown owner.
- [x] 3.4 Existing suites still green (`test_proxy_load_balancer_refresh`, `test_proxy_account_eligibility`, `test_cache_invalidation_bus`, sticky selection, load balancer).

## 4. Verify + deploy

- [x] 4.1 `ruff` clean on changed files.
- [x] 4.2 Deploy: backup `.local-deploy/far-exhausted-release-20261127/` → drain gates → `Stop-ScheduledTask` → `Start-ScheduledTask` → health/drain/DB read-only checks → one real request. (PID 9160 for the cache rule, PID 15308 after adding the propagation; both accepted.)
- [ ] 4.3 Live confirmation: the session stranded on the far-exhausted account falls over to a fresh account on its next turn. The restart itself cleared the session stranded on 59cd81b7; the recurrence-prevention is covered by the unit + bridge-surface regression tests and will be observable on the next natural exhaustion (or the user's next stranded turn).
- [x] 4.4 Commit on `deploy/dispatch-recovery-20261124` (no push): `6f6daef1` (cache rule) + `915f8499` (exhaustion/recovery propagation).

## 5. Follow-up found while verifying

- [x] 5.1 The snapshot is bump-driven with no periodic backstop: the exhaustion marking (`_handle_stream_error`) and the usage refresher's recovery write both now `await propagate_account_routing_change()`; unit tests cover both directions (exhaustion bumps, transient error does not).
- [x] 5.2 Pre-existing failures in the working tree (`test_stream_unkeyed_owner_rewrite_records_health_before_terminal_delivery` ×3, `test_chat_startup_probe_consumes_repeated_capacity_markers_before_first_event`) reproduce with this change stashed — they belong to the concurrent `recover-streaming-chat-http-bridge` work in flight, not to this change.

