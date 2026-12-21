## MODIFIED Requirements

### Requirement: Dashboard model metadata exposes supported reasoning efforts

When serving `GET /api/models` and `GET /backend-api/codex/models`, the system
MUST expose supported reasoning efforts advertised by each public model catalog
entry, including extended efforts such as `max`, `ultra`, and `persistent`,
instead of filtering them out.

#### Scenario: Dashboard model list exposes GPT-5.6 reasoning efforts

- **WHEN** the model catalog contains `gpt-5.6-sol` with supported efforts `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, and `persistent`
- **WHEN** a client calls `GET /api/models`
- **THEN** the `gpt-5.6-sol` entry's `supportedReasoningEfforts` includes `max`, `ultra`, and `persistent`
- **AND** `defaultReasoningEffort` reflects the catalog default

#### Scenario: Codex model catalog preserves persistent reasoning effort

- **WHEN** a model entry advertises `persistent` in `supported_reasoning_levels` and `default_reasoning_level`
- **AND** a client calls `GET /backend-api/codex/models`
- **THEN** the entry preserves `persistent` in `supported_reasoning_levels` and `default_reasoning_level`
- **AND** unknown efforts outside the wire allowlist remain filtered out
