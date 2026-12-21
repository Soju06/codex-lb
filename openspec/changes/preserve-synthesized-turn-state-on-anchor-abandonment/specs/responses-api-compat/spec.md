## ADDED Requirements

### Requirement: Same-account durable anchor abandonment preserves synthesized turn-state aliases

On same-account `clear_continuity=True`, the repository MUST keep synthesized `turn_state` aliases while clearing anchors, non-synthesized `turn_state`, and other aliases; cross-account rebinds wipe all aliases. `find_session_by_latest_turn_state` MUST also fall back to non-detached, non-abandoned `CLOSED` rows below `ACTIVE` and `DRAINING`.

#### Scenario: Non-account-neutral retry with echoed synthesized turn-state succeeds after same-account poison abandonment

- **WHEN** an HTTP bridge session on a multi-account pool undergoes same-account poison-anchor abandonment (`clear_continuity=True`) and the client retries a non-account-neutral request echoing the proxy-synthesized `x-codex-turn-state` with `previous_response_id=None`
- **THEN** durable target lookup resolves the preserved synthesized `turn_state` alias to the same owner account with `latest_response_id=None` and the retry dispatches unanchored instead of failing with `502 previous_response_owner_unavailable`

#### Scenario: Upstream turn-state aliases and cross-account rebinds still wipe turn-state continuity

- **WHEN** `rebind_session_account(..., clear_continuity=True)` runs for an upstream non-synthesized `turn_state` alias on the same account or for a synthesized `turn_state` alias on a different replacement `account_id`
- **THEN** the `turn_state` alias is deleted and no longer resolves to the session

#### Scenario: Latest-turn-state fallback resolves non-detached CLOSED rows below ACTIVE and DRAINING

- **WHEN** `find_session_by_latest_turn_state` queries a turn state present only on a `CLOSED` row with non-null `account_id` and `continuity_abandoned_at=None`
- **THEN** it returns that `CLOSED` row while still ranking `ACTIVE` and `DRAINING` rows ahead of `CLOSED` and ignoring detached (`account_id=None`) or abandoned (`continuity_abandoned_at` set) `CLOSED` rows
