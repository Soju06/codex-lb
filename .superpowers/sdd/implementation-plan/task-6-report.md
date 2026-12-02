# Task 6 report

## Result

Completed zero-event retry final-outcome observability without rewriting the existing typed decision logger. The real-loopback integration test now validates the retry and final rows, including request id, attempt, failure kind, close origin/code, application-event and downstream-yield flags, outcome, and stop reason.

The missing behaviors were a concrete final stop reason for a dispatched replacement that terminates without `response.completed`, and a cancellation-specific stop reason. `streaming.py` records `outcome=exhausted stop_reason=replacement_failed` for an incomplete replacement, clears the reason on success, and now sets `stop_reason=cancelled` alongside `outcome=cancelled`. Existing request-log settlement remains the single logical-row writer.

## Verification

- Round 1 RED: `pytest tests/integration/test_chat_zero_event_retry.py::test_cancelled_zero_event_replacement_logs_cancelled_stop_reason -q` failed because the final row was `outcome=cancelled stop_reason=replacement_failed` (expected `stop_reason=cancelled`).
- Round 1 GREEN: the same regression passed after setting the stop reason with the cancellation outcome (**1 passed**).
- Covering suite: `pytest tests/integration/test_chat_zero_event_retry.py -q`: **28 passed**, one unrelated Starlette/AnyIO deprecation warning.
- `ruff check app/modules/proxy/_service/http_bridge/streaming.py tests/integration/test_chat_zero_event_retry.py`: **All checks passed**.
- `git diff --check`: passed.
- Integration assertions confirm one final RequestLog row per request: success produces one success row and zero error rows; exhausted replacement produces one error row.
- Failed replacement final row: `outcome=exhausted stop_reason=replacement_failed`; success: `outcome=succeeded stop_reason=None`; cancellation: `outcome=cancelled stop_reason=cancelled`.
- No prompt/body/header/credential/token values were added to logs; no migration or deployment performed.

## Scope

Task-owned files: `app/modules/proxy/_service/http_bridge/streaming.py`, `tests/integration/test_chat_zero_event_retry.py`, and this report.
