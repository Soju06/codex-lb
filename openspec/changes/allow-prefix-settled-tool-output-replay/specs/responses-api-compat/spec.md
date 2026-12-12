## ADDED Requirements

### Requirement: Prefix-settled suffix matches the pending tool manifest

Account-neutral replay MUST match an output-only suffix to the exact pending-call manifest in a verified stored prefix. Missing or legacy call identity MUST fail closed.

#### Scenario: Suffix settles pending calls from the stored prefix

- **GIVEN** the verified stored prefix contains a supported direct tool call
- **AND** the manifest binds the call's versioned identity over its type and applicable payload fields (`name`/`arguments`, `input`, `operation`, or `patch`).
- **AND** a prefix call already settled in the stored prefix needs no direct caller
- **WHEN** the fresh suffix contains the matching direct tool output and no
  fresh tool call
- **THEN** account-neutral replay proof succeeds

#### Scenario: Malformed prefix-settling output fails closed

- **GIVEN** the verified prefix contains a supported pending tool call
- **WHEN** the call is not direct or self-contained, its versioned manifest identity is missing, legacy, or mismatched, outputs are out of prefix order or wrong type, or the suffix contains a new call, orphan or duplicate output, blank `call_id`, response-owned `id`, or account-scoped field
- **THEN** account-neutral replay proof fails closed

### Requirement: Raw response-owned output rejection survives recovery

The raw guard MUST inspect unprojected input and reject unparseable prefixes or response-owned IDs on outputs settling calls in the verified prefix or manifest. Normalization MUST preserve tool-role `id` until this guard runs. After refusal, recovery MUST preserve owner/account boundaries and report `account_scoped_input`.

#### Scenario: Response-owned output behind a canonical Responses-Lite prefix is rejected

- **GIVEN** the verified stored prefix starts with the `additional_tools`
  bundle and its developer message and ends with the pending direct tool call
- **AND** the durable pending-tool manifest is absent or names that call
- **WHEN** the fresh suffix settles that call with an output carrying an `id`
- **THEN** account-neutral replay proof fails
- **AND** the raw guard does not reject the same suffix without the `id`

#### Scenario: Conflicting pending-call manifest fails closed

- **GIVEN** a raw prefix contains pending calls and a recorded manifest is present
- **WHEN** their call IDs, call types or recorded versioned identities disagree
- **THEN** the raw guard refuses replay before projection and preserves the durable owner

#### Scenario: Unparseable raw prefix fails closed

- **GIVEN** raw prefix content cannot be parsed under the canonical contract
- **WHEN** recovery classifies replay eligibility
- **THEN** the raw guard refuses replay and preserves the durable owner


#### Scenario: Fresh suffix output IDs do not count as prefix settlement

- **GIVEN** the verified stored prefix contains no pending direct tool call
- **WHEN** the fresh suffix contains a fresh direct call and matching output
  with a response-owned `id`
- **THEN** the prefix-settling ID guard does not reject that output
  independently of the exact-manifest replay proof

#### Scenario: Recorded-only output ID is rejected

- **GIVEN** the raw prefix has no pending call and the durable manifest names a call
- **WHEN** the suffix has its ID-bearing output but no preceding matching fresh call
- **THEN** the prefix-settling ID guard rejects the output

#### Scenario: Owner-unavailable recovery keeps response-owned output rejected

- **GIVEN** the verified stored prefix contains a pending direct tool call
- **AND** its settling suffix output carries a response-owned `id`
- **WHEN** the previous response owner is unavailable
- **THEN** no replacement account receives the replay

#### Scenario: Turn-state refresh after raw rejection can reattach to the same account

- **GIVEN** a full resend is rejected for account-neutral replay because its
  settling output carries a response-owned `id`
- **WHEN** owner forwarding fails and a released turn-state row otherwise
  qualifies for takeover
- **THEN** recovery can reattach with that output only if the refreshed row
  names the same account as the current durable row
