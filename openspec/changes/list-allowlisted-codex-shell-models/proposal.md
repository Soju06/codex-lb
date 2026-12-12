# List allowlisted Codex shell models in OpenAI-compatible catalogs

## Why

Upstream can flag a Codex shell-command model such as `gpt-5.3-codex-spark`
with `supported_in_api=false` while the backend still serves it. Requests to
the slug succeed, but `/v1/models` omits it. Clients that discover models from
`/v1/models` cannot select the model. The dashboard picker also omits it, so an
operator cannot opt in (#1467).

## What changes

- An API key whose allowlist names a Codex shell-command model lists that model
  in `/v1/models` and in `/backend-api/codex/models.data`, even when upstream
  flags it API-unsupported.
- A key without an allowlist ("All models") still follows upstream's flag.
  Unsupported non-shell models stay hidden in every case. This keeps dead-model
  cleanup intact.
- `/api/models` offers such models to the picker with `apiUnsupported: true`,
  so an operator can add them to a key's allowlist. The API-key picker labels
  them as not included in "All models". The automations picker does not change.

## Impact

- Capability: `api-keys` (public model list filtering).
- Code: `is_public_model()`, the dashboard `/api/models` route, the
  Codex-native `data` alias and the API-key model picker.
- No new setting, migration or setup step.
