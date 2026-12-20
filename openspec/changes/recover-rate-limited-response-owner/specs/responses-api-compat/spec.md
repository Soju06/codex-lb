## ADDED Requirements

### Requirement: Verified replay keeps plaintext client tool calls without encrypted copies

For verified HTTP bridge full resends after owner loss, the projection MUST remove a nonblank `encrypted_content` string from completed direct `function_call` or `custom_tool_call` items with nonblank call IDs, names, and plaintext arguments or input. It MUST preserve the plaintext call and its matching output and apply the existing replay checks. Encrypted content on other retained items MUST continue to block replay.

#### Scenario: An exhausted owner has returned encrypted copies of client tool calls

- **GIVEN** account A owns the continuation and the HTTP bridge verifies the incoming full resend against its stored history
- **AND** completed direct function and custom tool calls contain plaintext invocations and matching self-contained results alongside encrypted copies of the calls
- **WHEN** selection reports the required owner unavailable before the turn becomes visible
- **THEN** a permitted replacement receives the full projected history once with the calls and results preserved and the encrypted copies omitted
- **AND** the next continuation can use the replacement's response

#### Scenario: Encrypted call is missing plaintext state or a matching output

- **GIVEN** a resend contains encrypted call state without a completed plaintext client call and its matching output
- **WHEN** the required owner is unavailable
- **THEN** the request fails closed without dispatch to another account

### Requirement: Nonportable owner recovery explains how to continue

After rejecting a verified-prefix full resend for account-scoped input, the HTTP bridge MUST use its pre-visible `502 previous_response_owner_unavailable` message to explain that the turn cannot move and advise waiting for the owner or starting a new thread from a conversation fork. The message MUST omit account identity, reset time, and rejected input. Status, code, retry metadata, and dispatch rules MUST be preserved. This refusal MUST preserve the client anchor.

#### Scenario: An unavailable owner has nonportable retained history

- **GIVEN** a full resend matches the unavailable owner's durable prefix and contains state that fails the account-neutral input check
- **WHEN** the HTTP bridge returns `previous_response_owner_unavailable`
- **THEN** its message offers waiting for owner availability or starting a new thread from a fork
- **AND** the request is not dispatched to another account

#### Scenario: Delta-only follow-up cannot carry history

- **GIVEN** the client sends only a continuation delta for an unavailable owner
- **WHEN** the HTTP bridge returns `previous_response_owner_unavailable`
- **THEN** it preserves the existing error message for this case
