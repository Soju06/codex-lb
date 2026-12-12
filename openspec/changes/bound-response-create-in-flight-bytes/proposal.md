# Bound In-Flight response.create Bytes

## Why

One client's large `response.create` requests can OOM-kill the whole proxy
(issue #2688): on a 1 GiB container the proxy died twice in 15 minutes
(exit 137) while requests grew 60 → 102 MB. The per-request cap
(`UPSTREAM_RESPONSE_CREATE_MAX_BYTES`, 15 MiB) bounds a single request, but
with backpressure off the proxy admits any number of them, and each request
is copied several times while being prepared (`json.dumps` + `.encode()`,
plus a retry re-preparing from scratch), so memory grows as request size x
concurrent requests x retries. The count-based response-create gate (256)
does not bound bytes: 256 x 15 MiB far exceeds a 1 GiB container.

## What Changes

- A process-wide in-flight byte budget for serialized `response.create`
  payloads on the upstream websocket path (`app/core/clients/proxy.py`):
  `RESPONSE_CREATE_IN_FLIGHT_MAX_BYTES` = 4 x the per-request cap (60 MiB).
- `_stream_responses_via_websocket` estimates the serialized size without
  building the string, acquires that many bytes before the payload copies
  are made, adjusts the reservation to the exact size measured by
  `_prepare_websocket_response_create_payload`, and releases it when the
  stream ends (connect failure, stream failure, or generator close).
- Over budget, the request is rejected locally before any copy with a 429
  `response_create_bytes_budget_exceeded` OpenAI-style envelope
  (`rate_limit_error`), `Retry-After: 5`, `failure_phase="validation"` and
  `local_pre_dispatch_refusal=True`, so the API boundary attaches the
  Retry-After header and the native Codex lifecycle keeps the terminal event.
- The new error code joins `LOCAL_OVERLOAD_CODES` in
  `app/core/resilience/overload.py`.
- `_prepare_websocket_response_create_payload` now also returns the exact
  serialized size so callers do not re-serialize to account its bytes.
- No new setting: the budget is a fixed multiple of the existing per-request
  cap, and `backpressure_max_concurrent_requests` keeps its default of 0
  (unlimited) — unchanged by this change.

## Capabilities

- `proxy-admission-control` gains the in-flight byte budget requirement.
