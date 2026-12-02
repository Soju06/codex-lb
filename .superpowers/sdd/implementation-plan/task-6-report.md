# Task 6 report

## Result

Completed zero-event retry final-outcome observability without rewriting the existing typed decision logger. The real-loopback integration test now validates the retry and final rows, including request id, attempt, failure kind, close origin/code, application-event and downstream-yield flags, outcome, and stop reason.

The missing behavior was a concrete final stop reason for a dispatched replacement that terminates without `response.completed`. `streaming.py` now records `outcome=exhausted stop_reason=replacement_failed` for that case, and clears the stop reason when the replacement completes successfully (`outcome=succeeded`). Existing request-log settlement remains the single logical-row writer.

## Verification

- `pytest tests/integration/test_chat_zero_event_retry.py -q`: **27 passed**, one unrelated Starlette/AnyIO deprecation warning.
- `ruff check app/modules/proxy/_service/http_bridge/streaming.py tests/integration/test_chat_zero_event_retry.py`: **All checks passed**.
- `git diff --check`: passed.
- Integration assertions confirm one final RequestLog row per request: success produces one success row and zero error rows; exhausted replacement produces one error row.
- The failed replacement final row has `outcome=exhausted` and `stop_reason=replacement_failed`; success has `outcome=succeeded` and `stop_reason=None`.
- No prompt/body/header/credential/token values were added to logs; no migration or deployment performed.

## Scope

Task-owned files: `app/modules/proxy/_service/http_bridge/streaming.py`, `tests/integration/test_chat_zero_event_retry.py`, and this report.
