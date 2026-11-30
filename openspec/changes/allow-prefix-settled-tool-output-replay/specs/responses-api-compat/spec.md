## ADDED Requirements

### Requirement: Prefix-settled suffix matches the pending tool manifest

An account-neutral full-resend proof MUST accept an output-only suffix that
settles the exact pending direct-tool-call manifest in a verified stored
prefix. In this mode, the suffix MUST contain no new calls. Each output MUST
have a nonblank `call_id`, the matching output type, no duplicate call ID, no
`id`, and only account-neutral output fields.

#### Scenario: Suffix settles pending calls from the stored prefix

- **GIVEN** the verified stored prefix contains a supported direct tool call
- **AND** the durable pending-tool manifest names that call ID and call type
- **WHEN** the fresh suffix contains the matching direct tool output and no
  fresh tool call
- **THEN** account-neutral replay proof succeeds

#### Scenario: Malformed prefix-settling output fails closed

- **GIVEN** the verified stored prefix contains a supported direct tool call
- **WHEN** the fresh suffix contains an orphan output, duplicate output, missing
  call ID, mismatched output type, response-owned output field, or fresh tool
  call
- **THEN** account-neutral replay proof fails

### Requirement: Raw response-owned output rejection survives recovery

The response-owned `id` check MUST inspect the raw client body before
projection. It MUST locate the stored pending call using the canonical
Responses-Lite `additional_tools` bundle and developer-message shape, and MUST
fail closed when the raw prefix cannot be parsed, or when an output settling
the parsed or recorded pending manifest carries a response-owned ID. This
rejection MUST remain authoritative during owner-unavailable recovery;
projection MUST NOT permit replay to another account.

#### Scenario: Response-owned output behind a canonical Responses-Lite prefix is rejected

- **GIVEN** the verified stored prefix starts with the `additional_tools`
  bundle and its developer message and ends with the pending direct tool call
- **WHEN** the fresh suffix settles that call with an output carrying an `id`
- **THEN** account-neutral replay proof fails
- **AND** the same suffix without the `id` is accepted

#### Scenario: Owner-unavailable recovery keeps response-owned output rejected

- **GIVEN** the verified stored prefix contains a pending direct tool call
- **AND** its settling suffix output carries a response-owned `id`
- **WHEN** the previous response owner is unavailable
- **THEN** no replacement account receives the replay
