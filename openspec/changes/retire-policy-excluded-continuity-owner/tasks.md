## 1. Implementation

- [x] 1.1 `_http_bridge_is_continuity_owner_policy_conflict(exc)` in the HTTP bridge helpers,
  matching the `continuity_owner_policy_conflict` error code.
- [x] 1.2 `retire_unavailable_continuity_owner(exc)` accepts that failure alongside
  `previous_response_owner_unavailable`; retirement also requires a verified full resend. The repository predicate is
  unchanged.

## 2. Regression coverage

- [x] 2.1 Integration: a rate-limited owner excluded by policy, with a reset horizon beyond the
  request budget, is retained on a plain follow-up. A verified full resend retires the owner
  and carries the conversation to a healthy account.
  Verified to fail with 503 `continuity_owner_policy_conflict` without the change.
- [x] 2.2 Integration: a policy conflict on an active owner is not retired and still returns 503
  `continuity_owner_policy_conflict`.

## 3. Validation

- [x] 3.1 `uv run ruff check` and `uv run ruff format --check` on the touched files.
- [x] 3.2 `uv run pytest tests/integration/test_http_responses_bridge.py`
