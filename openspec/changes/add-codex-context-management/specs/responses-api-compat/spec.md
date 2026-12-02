## ADDED Requirements

### Requirement: Self-contained Codex context replay envelopes
The account-neutral fresh-replay validator SHALL recognize `reasoning.context=all_turns` requests containing fully supplied messages and additional-tools bundles with Codex-local UUID labels.

#### Scenario: Classifying local replay labels
- **WHEN** the replay validator encounters labels on history items
- **THEN** It SHALL accept canonical UUID labels with `msg_`, `at_`, `fc_`, `fco_`, `ctc_` and `ctco_` prefixes on the corresponding message, additional-tools, function and custom-tool items.
- **AND** It SHALL also recognize exactly 50 lowercase hexadecimal characters after `msg_` on assistant messages and after `fc_` or `ctc_` on tool calls.
- **AND** Classification MAY omit these labels and validated transcript metadata from a temporary projection, but MUST NOT rewrite the dispatched body.

#### Scenario: Validating replay metadata
- **WHEN** the client supplies transcript or client metadata
- **THEN** Transcript metadata SHALL contain only an optional nonblank `turn_id`, an optional finite nonnegative numeric `create_time`, and an optional nonempty list of nonblank `content_item_kinds`.
- **AND** The newly accepted client metadata keys SHALL be limited to nonblank string values for `session_id`, `thread_id`, `turn_id`, and `root_turn_id`, in addition to existing permitted keys.

#### Scenario: Checking a namespace declaration
- **WHEN** the client declares a tool namespace
- **THEN** Client tool namespaces SHALL contain only a nonblank name, an optional textual description, and a nonempty list of independently validated function or custom tool declarations.
- **AND** Unknown namespace fields, nested namespaces, and hosted-resource tools within a namespace MUST remain nonportable.

#### Scenario: Applying the existing replay restrictions
- **WHEN** the proxy considers the request for replay
- **THEN** Unknown encrypted retained state, stored response/conversation references, input file IDs, container/vector-store references, incomplete tool exchanges, malformed local labels, and unknown metadata fields MUST continue to prevent cross-account replay.
- **AND** A non-null input item `type` that is not a string MUST make the request ineligible for cross-account replay without raising a classification exception.
- **AND** This requirement MUST NOT relax strict ownership or bypass API-key account scope, failure settlement or retry exclusions.

#### Scenario: Projecting an authenticated context output
- **WHEN** classification processes an authenticated context tool output
- **THEN** Authenticated context tool outputs MAY replace only verified native ciphertext parts in the classification projection.
- **AND** HTTP streaming and WebSocket request state SHALL carry this verification evidence internally and MUST NOT accept it from client fields.
- **AND** The upstream request MUST preserve the native ciphertext.
- **AND** A complete tool exchange with recognized namespace and transcript metadata SHALL remain eligible for the existing replay policy; unverified ciphertext and encrypted reasoning MUST remain fenced.

#### Scenario: Pre-visible quota rejection can change accounts
- **GIVEN** a fully supplied Codex context request containing only the recognized envelope and client-side tool declarations
- **WHEN** account A returns HTTP 429 before any output becomes visible
- **THEN** the existing retry policy may exclude A and submit the unchanged body to eligible account B

#### Scenario: An envelope also contains retained account state
- **GIVEN** a recognized Codex context envelope containing unverified encrypted retained input or a stored account-specific reference
- **WHEN** account A is rejected or becomes unavailable
- **THEN** the proxy does not submit that retained body to account B

#### Scenario: Verified context results survive pre-visible quota rotation
- **GIVEN** a complete tool exchange containing authenticated context output and no other account-specific state
- **WHEN** an HTTP or WebSocket request receives a pre-visible quota rejection
- **THEN** existing retry policy may send the same native ciphertext to another eligible account
- **AND** the request retains ordinary reservation settlement, file ownership and retry exclusions

#### Scenario: An input item has a non-string type
- **GIVEN** an `all_turns` request contains an input item with an array or object as its `type`
- **WHEN** the proxy classifies replay eligibility
- **THEN** it denies cross-account replay without changing the request body
- **AND** an ordinary upstream validation rejection reaches the HTTP client without a proxy classification error
