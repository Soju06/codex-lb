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

Existing `limit_warmup_prompt` SHALL accept a choice list beginning with `choices:`, separated by `|` or newlines. The service MUST trim entries and ignore blanks. With multiple choices, each attempt MUST select one at random; a single choice SHALL be used after trimming, and an empty list MUST fall back to `Say OK.`. Values not beginning with `choices:` MUST be sent verbatim as one prompt. No new setting, API field, migration, or dashboard control is required.

#### Scenario: Prefixed prompt choices rotate per attempt

- **GIVEN** `limit_warmup_prompt` is `choices:Say OK.|Reply OK.| Respond OK. `
- **WHEN** warm-up attempts are planned
- **THEN** each attempt sends one of `Say OK.`, `Reply OK.`, or `Respond OK.` chosen at random
- **AND** surrounding whitespace and empty choices are ignored

#### Scenario: Newline-separated prompt choices are supported

- **GIVEN** `limit_warmup_prompt` is `choices:` followed by multiple prompts separated by newlines, including blank lines
- **WHEN** a warm-up attempt is planned
- **THEN** only non-empty trimmed prompts are eligible for random selection

#### Scenario: Legacy literal prompts remain verbatim

- **GIVEN** `limit_warmup_prompt` was saved before choice lists existed and contains pipes or line breaks without the `choices:` prefix
- **WHEN** a warm-up attempt is planned
- **THEN** the configured value is sent verbatim as one prompt

#### Scenario: Leading whitespace keeps a literal prompt verbatim

- **GIVEN** `limit_warmup_prompt` is `  choices:Say OK.|Reply OK.`
- **WHEN** a warm-up attempt is planned
- **THEN** the value is sent verbatim as one prompt without choice parsing

#### Scenario: Dashboard preserves leading spaces but not line breaks

- **GIVEN** dashboard settings contain a single-line prompt with leading spaces, such as `  choices:Say OK.|Reply OK.`
- **WHEN** the operator saves another warm-up field from the dashboard
- **THEN** the saved prompt retains its leading spaces and is not trimmed into a `choices:` list
- **AND** newline-separated choices are edited through the settings API because the dashboard prompt field is single-line

#### Scenario: Single or empty prefixed choice configuration remains compatible

- **GIVEN** `limit_warmup_prompt` is `choices:  Say OK.  `
- **WHEN** a warm-up attempt is planned
- **THEN** the prompt is `Say OK.` after trimming
- **AND** when the prefixed value contains only separators or whitespace the prompt falls back to `Say OK.`
