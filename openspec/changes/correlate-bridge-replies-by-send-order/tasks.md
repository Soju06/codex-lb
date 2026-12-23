# Tasks

## 1. Reply ownership

- [x] 1.1 Add a per-socket reply ledger to `_HTTPBridgeSession`, renewed when the connection is replaced.
- [x] 1.2 Refuse sends in `_send_http_bridge_request_text_with_archive_id` while another request is unnamed or the socket is fenced; recheck after admission for submits and prewarms.
- [x] 1.3 Assign `response.created` and output without a response id from the ledger; stop the reader on a response nobody waits for.
- [x] 1.4 Keep terminals of already created responses away from requests still waiting for theirs.

## 2. Verification

- [x] 2.1 `tests/unit/test_http_bridge_reply_correlation.py` covers each scenario.
- [x] 2.2 Existing bridge unit and integration tests pass.
