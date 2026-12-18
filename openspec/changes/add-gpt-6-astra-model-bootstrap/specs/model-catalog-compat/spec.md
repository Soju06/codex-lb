## MODIFIED Requirements

### Requirement: Bootstrap model catalog is available before refresh

Before the first successful upstream model-registry refresh, the system MUST
serve a conservative static catalog of known Codex model slugs from both
`GET /v1/models` and `GET /backend-api/codex/models`. This static catalog is a
bundled fallback for startup/offline paths; refreshed upstream model-registry
data remains the authoritative source once available. A replica that starts
while a fresh persisted registry snapshot exists SHALL serve the persisted
catalog (not the bootstrap catalog) before its first scheduler tick; the
bootstrap catalog remains the floor only when no persisted or refreshed
snapshot is available. The bootstrap catalog MUST include `gpt-6-astra`,
`gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.5`, `gpt-5.4`,
`gpt-5.4-mini`, `gpt-5.3-codex`, `gpt-5.3-codex-spark`, `gpt-5.2`, and
`codex-auto-review`, and MUST NOT invent unverified variant slugs such as
`gpt-5.5-pro`, a bare `gpt-5.6`, or a bare `gpt-6`. `gpt-5.3-codex` and
`gpt-5.3-codex-spark` were dropped from upstream's bundled catalog at codex
rust-v0.144.x but remain retained for older pinned clients because the upstream
backend still serves them.

#### Scenario: OpenAI-compatible models endpoint serves bootstrap slugs

- **GIVEN** the model registry has no refreshed upstream snapshot
- **AND** no persisted registry snapshot is available
- **WHEN** a client calls `GET /v1/models`
- **THEN** the response contains exactly the bootstrap model slugs
- **AND** the response includes `gpt-6-astra`, `gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna`
- **AND** the response does not include `gpt-5.5-pro`, bare `gpt-5.6`, or bare `gpt-6`

#### Scenario: Codex-native models endpoint serves GPT-5.6 bootstrap metadata

- **GIVEN** the model registry has no refreshed upstream snapshot
- **WHEN** a client calls `GET /backend-api/codex/models`
- **THEN** the `gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna` entries include representative upstream metadata including context-window, visibility, speed-tier, and reasoning fields
- **AND** Sol and Terra advertise `low`, `medium`, `high`, `xhigh`, `max`, and `ultra`
- **AND** Luna advertises `low`, `medium`, `high`, `xhigh`, and `max`

#### Scenario: Replica startup with a fresh persisted snapshot serves the persisted catalog

- **GIVEN** a fresh persisted registry snapshot exists whose catalog differs from the bootstrap catalog
- **WHEN** a replica starts and a client calls `GET /v1/models` before the first refresh tick
- **THEN** the response reflects the persisted catalog, not the bootstrap catalog

## ADDED Requirements

### Requirement: GPT-6 Astra bootstrap metadata matches the captured upstream catalog

Before account catalogs are authoritative, the `gpt-6-astra` bootstrap entry
MUST match the metadata served by codex-lb from the catalog bundled in OpenAI
Codex `rust-v0.158.0`, including the reasoning levels and every available plan.

#### Scenario: GPT-6 Astra appears in bootstrap catalog before refresh

- **GIVEN** the model registry has no refreshed upstream snapshot
- **AND** no persisted snapshot is loaded
- **WHEN** a client calls `GET /backend-api/codex/models`
- **THEN** the response contains `gpt-6-astra`
- **AND** that entry reports `context_window=272000` and `max_context_window=872000`
- **AND** that entry reports `minimal_client_version="0.153.0"`
- **AND** it reports `priority=1`, `visibility="list"`, and `prefer_websockets=true`
- **AND** it reports `tool_mode="code_mode_only"`, `multi_agent_version="v2"`, and `use_responses_lite=true`
- **AND** it reports `apply_patch_tool_type="freeform"`, `web_search_tool_type="text_and_image"`, and `supports_image_detail_original=true`
- **AND** `model_messages` equals the complete `model_messages` object from the `gpt-6-astra` entry in OpenAI Codex commit `064c6b8c737f5b41d171fdda80bd9ef10ad06eb3`, `codex-rs/models-manager/models.json`
- **AND** `base_instructions` equals `model_messages.instructions_template` for legacy clients
- **AND** `GET /v1/models` returns the same fields in the Codex catalog shape when `client_version` is non-empty
- **AND** `GET /v1/models` retains the OpenAI-compatible list shape when `client_version` is omitted or empty

#### Scenario: GPT-6 Astra exposes upstream reasoning and service-tier metadata

- **GIVEN** the model registry has no refreshed upstream snapshot
- **AND** no persisted snapshot is loaded
- **WHEN** a client calls `GET /backend-api/codex/models`
- **THEN** `gpt-6-astra` advertises `low`, `medium`, `high`, `xhigh`, `max`, and `ultra`
- **AND** its default reasoning level is `low`
- **AND** its default service tier is null
- **AND** its shell type is `shell_command`
- **AND** reasoning-effort updates are supported and experimental context is disabled
- **AND** it advertises every plan in the captured entry, including `free`, `free_workspace`, `plus`, `pro`, `promax`, `ent26`, `team`, `business`, and `enterprise`
- **AND** its `priority` service tier is named `Fast` with description `2x speed, increased usage`
- **AND** its additional speed tiers contain `fast`

#### Scenario: GPT-6 Astra bootstrap websocket preference is honored

- **GIVEN** the model registry has no refreshed upstream snapshot
- **WHEN** websocket preference is checked for `gpt-6-astra` or a `gpt-6-*` model slug
- **THEN** the lookup returns true
