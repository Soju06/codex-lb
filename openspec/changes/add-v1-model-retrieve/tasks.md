## 1. Implementation

- [x] 1.1 Register `GET /v1/models/{model_id:path}` on `v1_router` reusing the `/v1/models` catalog filtering and reservation lifecycle.
- [x] 1.2 Return OpenAI `model_not_found` 404 for unknown, hidden, allowlist-excluded, or unassigned-source models.

## 2. Validation

- [x] 2.1 Add regression tests in `tests/integration/test_v1_models.py` covering known models, unknown models, allowlists, source assignments, slash-containing slugs, and `client_version` invariance.
- [x] 2.2 Run lint, typecheck, targeted pytest suites, and strict OpenSpec validation.
