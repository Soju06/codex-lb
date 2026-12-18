## Why

Codex CLI (`codex-rs`) supports the `persistent` reasoning effort in model catalogs (`supported_reasoning_levels`, `default_reasoning_level`) and local configuration, while transmitting `disabled` on the Responses API wire. `codex-lb` previously filtered `persistent` out of catalog responses, rejected it in API-key and automation schemas and dashboard UI, and did not map wire `disabled` against `persistent` allowlist policies.

## What Changes

- Preserve `persistent` in `/backend-api/codex/models` and `/api/models` when advertised by upstream or source model metadata.
- Add `persistent` to API-key `enforcedReasoningEffort` and `allowedReasoningEfforts`, automation `reasoningEffort`, telemetry effort buckets, dashboard forms, and `en`/`ja`/`ko`/`zh-CN` translations.
- Alias client-plane `persistent` to wire `disabled` on outbound Responses (including `configuration_update` input items on an outbound copy), compact, automation, and chat-completions payloads while keeping wire `disabled` verbatim, without altering `none` or treating inactive string `thinking: "disabled"` toggles as `persistent`.
- Map wire `disabled` to client-plane `persistent` in API-key `allowedReasoningEfforts` and `enforcedReasoningEffort` `configuration_update` validation.
- Materialize `reasoning_effort: "disabled"` (and drop inactive string `thinking`) when translating source-routed chat `thinking: "persistent"`.

## Capabilities

### Modified Capabilities

- `api-keys`: Accept, order, persist, and display `persistent` in enforced and selectable reasoning-effort policies.
- `model-catalog-compat`: Preserve advertised `persistent` reasoning effort in Codex and dashboard model catalogs.
- `responses-api-compat`: Map `persistent` to `disabled` on the outbound wire and evaluate wire `disabled` against `persistent` API-key policies while keeping `none` distinct.
- `chat-completions-compat`: Accept `persistent`/`disabled` through Chat Completions reasoning controls and materialize `reasoning_effort: "disabled"` when translating string `thinking: "persistent"`.
- `automations`: Accept `persistent` in automation job schemas/UI and dispatch `disabled` on the upstream compact wire while preserving `persistent` in job config and run history.

## Impact

Backend schemas, request policy, proxy/dashboard/automation services, telemetry snapshot, dashboard frontend/locales, OpenSpec specs, and unit/integration tests. No database migration required.
