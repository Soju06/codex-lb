## ADDED Requirements

### Requirement: Limit warm-up requests avoid identifying markers

Limit warm-up outbound requests MUST NOT attach a dedicated codex-lb identification header, a warm-up-specific User-Agent override, or a warm-up-specific request-ID prefix. They SHALL use the same canonical upstream client fingerprint normalization as other upstream requests and an ordinary generated request ID. Local request logs MUST still classify warm-up traffic with source `limit_warmup` and request kind `warmup`.

#### Scenario: Warm-up request carries no codex-lb marker

- **GIVEN** an eligible limit warm-up attempt
- **WHEN** the sender builds the upstream headers
- **THEN** the request carries no `x-codex-lb-limit-warmup` header and no `codex-lb-limit-warmup` User-Agent override
- **AND** the outbound request uses a standard generated request ID without a `limit-warmup-` prefix
- **AND** the canonical upstream header normalization supplies the Codex client fingerprint
- **AND** the local request log records source `limit_warmup` and request kind `warmup`

### Requirement: Limit warm-up prompt choices rotate within the existing setting

The existing `limit_warmup_prompt` setting SHALL accept multiple choices separated by `|` or newlines. The service MUST trim entries and ignore blanks. With multiple choices, each attempt MUST select one at random; a single prompt SHALL be sent unchanged, and separator-only or empty input MUST fall back to `Say OK.`. This MUST use the existing setting validation with no new setting, API field, migration, or dashboard control.

#### Scenario: Multiple configured prompts rotate per attempt

- **GIVEN** `limit_warmup_prompt` is `Say OK.|Reply OK.| Respond OK. `
- **WHEN** warm-up attempts are planned
- **THEN** each attempt sends one of `Say OK.`, `Reply OK.`, or `Respond OK.` chosen at random
- **AND** surrounding whitespace and empty choices are ignored

#### Scenario: Newline-separated prompt choices are supported

- **GIVEN** `limit_warmup_prompt` contains multiple prompts separated by newlines, including blank lines
- **WHEN** a warm-up attempt is planned
- **THEN** only non-empty trimmed prompts are eligible for random selection

#### Scenario: Single or empty prompt configuration remains compatible

- **GIVEN** `limit_warmup_prompt` is `Say OK.`
- **WHEN** a warm-up attempt is planned
- **THEN** the prompt is `Say OK.`
- **AND** when the configured value contains only separators or whitespace the prompt falls back to `Say OK.`
