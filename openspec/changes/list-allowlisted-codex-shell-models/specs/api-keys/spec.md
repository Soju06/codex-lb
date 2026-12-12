## MODIFIED Requirements

### Requirement: Public OpenAI-compatible model list filtering

OpenAI-compatible model list endpoints SHALL filter models using a single predicate:
1. If `allowed_models` is not configured, the model is listed only when `model.supported_in_api` is true
2. If `allowed_models` is configured, the model MUST be in the allowed set, and it is listed when `model.supported_in_api` is true or the model is a Codex shell-command model (`shell_type="shell_command"`)

This predicate SHALL be applied consistently across `/v1/models` and the OpenAI-style `data` alias in `/backend-api/codex/models`. The Codex-native `models` catalog in `/backend-api/codex/models` SHALL also expose unsupported upstream models only when the model is a Codex shell-command model; unsupported non-shell models SHALL remain hidden.

The dashboard `/api/models` endpoint SHALL list every model that the predicate admits for an allowlist naming it. It SHALL mark a model with `supported_in_api=false` with `apiUnsupported: true` and every other model with `apiUnsupported: false`.

#### Scenario: Unsupported model excluded from /v1/models

- **WHEN** a model snapshot contains a model with `supported_in_api=false`
- **AND** the API key does not name the model in `allowed_models`
- **THEN** that model is not included in the `/v1/models` response

#### Scenario: Unsupported non-shell model excluded from /backend-api/codex/models

- **WHEN** a model snapshot contains a model with `supported_in_api=false`
- **AND** the model is not a Codex shell-command model
- **THEN** that model is not included in the `/backend-api/codex/models` response

#### Scenario: Unsupported Codex shell model included only in Codex-native catalog

- **WHEN** a model snapshot contains a model with `supported_in_api=false`
- **AND** the model has `shell_type="shell_command"`
- **AND** the API key has no `allowed_models`
- **THEN** that model is included in `/backend-api/codex/models.models`
- **AND** that model is not included in `/backend-api/codex/models.data` or `/v1/models`

#### Scenario: Allowlisted unsupported Codex shell model listed

- **WHEN** a model has `supported_in_api=false` and `shell_type="shell_command"`
- **AND** the API key names the model in `allowed_models`
- **THEN** that model is included in `/v1/models` for that key
- **AND** that model is included in `/backend-api/codex/models.models` and `/backend-api/codex/models.data` for that key

#### Scenario: Allowed but unsupported model excluded

- **WHEN** a model is in the `allowed_models` set but has `supported_in_api=false`
- **AND** the model is not a Codex shell-command model
- **THEN** that model is not exposed in any model list endpoint

#### Scenario: Dashboard picker flags unsupported Codex shell models

- **WHEN** a model has `supported_in_api=false` and `shell_type="shell_command"`
- **THEN** `/api/models` includes that model with `apiUnsupported: true`
- **AND** `/api/models` excludes unsupported non-shell models

#### Scenario: gpt-5.3-codex aliases share availability gate consistently

- **WHEN** `gpt-5.3-codex` has `supported_in_api=false`
- **AND** `gpt-5.3-codex-spark` has `supported_in_api=true`
- **AND** the API key has no `allowed_models`
- **THEN** `/v1/models` and `/backend-api/codex/models.data`
      expose `gpt-5.3-codex-spark` but do not expose `gpt-5.3-codex`
- **AND** `/api/models` lists `gpt-5.3-codex-spark` with `apiUnsupported: false`
      and does not list `gpt-5.3-codex` with `apiUnsupported: false`

#### Scenario: Consistent model set across endpoints

- **GIVEN** any model registry state where no source model shares a slug with a registry model
- **THEN** for the same API key, `/v1/models` and `/backend-api/codex/models.data` expose the same OpenAI-compatible set of models whose Codex catalog visibility is `list`
- **AND** for an API key with no `allowed_models`, no `enforced_model` and no assigned sources, `/v1/models` equals the `/api/models` entries with `apiUnsupported: false`

`/v1/models` does not filter on visibility, so a model with Codex catalog visibility `hide` can appear there without appearing in `/backend-api/codex/models.data`. This applies to supported models as well.

`/api/models` is not scoped to a key, so it does not reflect a key's `enforced_model` or source assignments.

When a source model shares a slug with a registry model that the predicate does not admit, `/v1/models` lists the source model, while `/backend-api/codex/models` and `/api/models` keep the registry entry for that slug. This predates this change.
