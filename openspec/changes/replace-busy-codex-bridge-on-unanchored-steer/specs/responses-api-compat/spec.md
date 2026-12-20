## ADDED Requirements

### Requirement: Unanchored full-history Codex steers replace busy pending bridge sessions without durable rollback

An unanchored full-history `codex_session` steer (`previous_response_id=None`, `payload_looks_like_full_resend`) arriving while the reusable bridge has `pending > 0` MUST retire that busy session on detach (`retire_after_drain=True`), open a same-account replacement without stale durable anchor rehydration, and dispatch full history unanchored. A lagging `durable_lookup` MUST NOT roll back a live session's newer `last_completed_response_id`.

#### Scenario: Unanchored full-history steer replaces busy Codex session on Attempt 1

- **WHEN** a live `codex_session` has `pending > 0` and the client sends an unanchored full-history steer (`previous_response_id=None`, full-resend payload) carrying `x-codex-turn-state`
- **THEN** the proxy marks the busy session `retire_after_drain=True` and detaches it, opens a replacement session on the same account with `skip_durable_anchor_rehydration_once`, and dispatches the steer unanchored with `200 OK` on the first attempt

#### Scenario: Anchored or delta requests still reuse a busy Codex session

- **WHEN** `replace_busy_codex_session=False` (single-item delta or explicit `previous_response_id`) arrives on a busy `codex_session`
- **THEN** acquisition reuses the existing session without setting `retire_after_drain=True`

#### Scenario: Lagging durable lookup does not overwrite a newer in-memory anchor

- **WHEN** a live reused session already holds `last_completed_response_id = resp_new` while `durable_lookup` on the same `durable_session_id` still reports an older `latest_response_id = resp_old`
- **THEN** durable anchor rehydration is suppressed so the next unanchored turn keeps `resp_new` instead of rolling back to `resp_old`
