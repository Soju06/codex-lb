## Why

Clients such as Visual Studio Copilot validate custom OpenAI-compatible models via `GET /v1/models/{model_id}` before accepting them, even when `GET /v1/models` already lists the model.

## What Changes

- Register `GET /v1/models/{model_id:path}` on `v1_router` to return a single OpenAI-compatible model object from the same API-key-filtered catalog as `GET /v1/models`.
- Return HTTP 404 with `openai_error("model_not_found", ..., error_type="invalid_request_error")` when the requested model does not exist or is not visible to the API key.
- Keep `GET /v1/models/{model_id:path}` returning the OpenAI `model` object even when `client_version` is present.

## Capabilities

### Modified Capabilities

- `model-catalog-compat`: Add `GET /v1/models/{model_id}` OpenAI-compatible single-model retrieval semantics and visibility rules.

## Impact

Proxy model catalog API (`app/modules/proxy/api.py`) and integration tests (`tests/integration/test_v1_models.py`).
