# Streaming Chat HTTP Bridge Recovery Implementation Plan

> Execute test-first in the isolated checkout. This OpenSpec checklist is the implementation plan; do not edit the live checkout or deployment.

**Goal:** Recover an original streaming Chat turn across safe quota switches and unsent socket replacement.

**Architecture:** Keep one request-local recovery object under the Chat HTTP bridge. The reader hands back only an explicitly rejected, unaccepted send; the requesting coroutine alone opens and submits replacement attempts. Existing app selector, send fence, and reservation finalizer remain authoritative.

**Tech stack:** Python, FastAPI, asyncio, uv, pytest, OpenSpec.

**Spec:** [Chat recovery delta](specs/chat-completions-compat/spec.md)

## Global constraints

Only local streaming Chat/Chat Lite. Three bounded pre-send reconnects (100/200/400 ms); quota walk bounded by 64 distinct rejections, set growth, and original deadline. No change to dispatch v1, keys, schema, settings, other ingress routes or ownership. Use simulated upstream and disposable data. No deployment or push.

## Steps

- [x] Establish an isolated baseline and reproduce missing recovery through actual streaming Chat and Chat Lite routes backed by simulated WebSocket peers.
- [x] Implement Chat-only quota provenance, ownership and portability gates, monotone exclusion, selection proof, revalidated Lite representation and distinct stops; preserve settlement and health ordering.
- [x] Implement separately counted, deadline- and cancellation-bounded unsent dial/expiry recovery; preserve post-send, partial output and v1 dispatch evidence behavior.
- [x] Verify three/four-account success, all-quota and non-quota terminals, scope/model/policy filters, pins, successive dial failures, expiry races, budget, cancellation, leases/reservations and unchanged excluded surfaces.
- [x] Run spec validation, relevant tests and lint; prepare local patch and rollout and rollback steps. Deployment is out of scope.

### Verification order

1. Run the route tests in `tests/integration/test_chat_bridge_request_recovery.py` alongside `tests/integration/test_chat_lite_bridge.py`; require a baseline failure on the new behavior. Observed: 7 new failures, 18 existing passes.
2. Use `streaming.py`, `request_submit.py`, `upstream_events.py` and `mixin.py` for local provenance/handoff. Carry request-local quota evidence only to the existing selector and keep it separate from runtime health.
3. Rerun the route tests for green, then the affected bridge and balancer suites. Confirm V1 probe states, bounded sends, key reservations and actual selector behavior. Run Ruff and OpenSpec validation, and review the final diff against the isolated baseline.
