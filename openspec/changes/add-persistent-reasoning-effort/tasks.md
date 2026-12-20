## 1. Implementation

- [x] 1.1 Preserve `persistent` in `/backend-api/codex/models` (`_CODEX_WIRE_REASONING_EFFORTS`), `/api/models`, and telemetry reasoning buckets.
- [x] 1.2 Add `persistent` -> `disabled` wire aliasing (including `configuration_update` input items on outbound copies) and `disabled` -> `persistent` API-key policy mapping in `request_policy.py`, `requests.py`, `request_submit.py`, and `api.py`, plus string `thinking` alias support in `requests.py`, including materializing `reasoning_effort: "disabled"` for source-routed chat `thinking: "persistent"`.
- [x] 1.3 Add `persistent` to API-key and automation schemas, ordering, dashboard UI pickers, mock handlers, and `en`/`ja`/`ko`/`zh-CN` locale strings.

## 2. Verification

- [x] 2.1 Add unit and integration regressions across request policy, OpenAI request aliases, API keys, automations, model catalogs, proxy responses, model source routing, and frontend schemas/components.
- [x] 2.2 Run `make lint`, `make typecheck`, simplicity budgets, backend pytest suites, frontend lint/typecheck/build/vitest, and strict OpenSpec validation.
