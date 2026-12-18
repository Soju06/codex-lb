## 1. Implementation

- [x] 1.1 Update `DurableBridgeRepository.rebind_session_account` and `_clear_aliases_for_session` to preserve proxy-synthesized `turn_state` aliases on same-account `clear_continuity=True` while still wiping `previous_response_id`, non-`turn_state`, upstream `turn_state`, and cross-account aliases.
- [x] 1.2 Update `DurableBridgeRepository.find_session_by_latest_turn_state` to fall back to non-detached, non-abandoned `CLOSED` rows ranked below `ACTIVE` and `DRAINING`.
- [x] 1.3 Add unit tests in `tests/unit/test_durable_bridge_sessions.py` and HTTP bridge integration tests in `tests/integration/test_http_responses_bridge.py` covering positive and negative controls.
