## ADDED Requirements

### Requirement: Cursor GPT-6 Astra model aliases normalize to canonical slug

For Responses requests, the proxy MUST normalize Cursor-style `gpt-6-astra`
aliases and put reasoning and speed labels in request fields. Allowed suffix
tokens are `minimal`, `low`, `medium`, `high`, `xhigh`, `extra`, `fast`,
`priority`, `reasoning`, and `thinking`. Unknown tokens, including `ultra` and
`max`, MUST leave the model name unchanged.

#### Scenario: GPT-6 Astra alias normalizes reasoning and service tier

- **WHEN** a client sends a Responses request with `model: "gpt-6-astra-extra-high-fast"`
- **THEN** the forwarded upstream request uses `model: "gpt-6-astra"`
- **AND** the forwarded upstream request uses `reasoning.effort: "high"`
- **AND** the forwarded upstream request uses `service_tier: "priority"`

#### Scenario: GPT-6 Astra ultra-suffixed label is not rewritten

- **WHEN** a client sends a Responses request with `model: "gpt-6-astra-ultra"`
- **THEN** the forwarded upstream request keeps `model: "gpt-6-astra-ultra"`
