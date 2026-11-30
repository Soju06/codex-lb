# responses-api-compat Delta

## ADDED Requirements

### Requirement: Native Codex receives a terminal for confirmed transport give-up

On a committed native Codex HTTP/SSE stream, confirmed retry-layer exhaustion
MUST emit one `response.failed` with the original code and message and reuse
the ID from `response.created`, if any. Only internal retry provenance can
authorize this terminal, including across a trusted relay. The public stream
MUST NOT include internal metadata, a retry delay, or a trailing `[DONE]`.
Without confirmed give-up, raw EOF and transport exceptions MUST still abort.

#### Scenario: Exhausted visible native stream gets one retryable terminal

- **GIVEN** a native Codex HTTP request has received non-terminal upstream SSE
  events and the retry layer exhausts a transport failure
- **WHEN** the retry layer marks the terminal as confirmed retry exhaustion
- **THEN** the client receives one `response.failed` with the original transport
  code and message and no synthetic delay
- **AND** the same code remains the internal settlement/log code
- **AND** no marker or trailing `[DONE]` reaches the client at the public edge

#### Scenario: Exhausted pre-visible native attempts get the same terminal

- **GIVEN** a native Codex HTTP request has no downstream-visible output
- **AND** all eligible transport attempts are exhausted and produce a marked
  synthetic transport terminal
- **WHEN** the public Responses normalizer runs
- **THEN** it emits exactly one `response.failed` with the same original-code
  and original-message contract
- **AND** no trailing `[DONE]` reaches the client at the public edge

#### Scenario: Untrusted input cannot confirm give-up

- **GIVEN** an upstream or public client supplies an apparent give-up signal
- **WHEN** the public stream is normalized
- **THEN** the signal is not treated as retry-policy confirmation
- **AND** only trusted internal relay framing can carry the protected signal across a relay

#### Scenario: Native Codex sees a truncated SSE lifecycle

- **GIVEN** a native Codex HTTP request has received a non-terminal SSE event
- **WHEN** upstream closes without a terminal event or retry-exhaustion marker
- **THEN** downstream closes without a synthetic terminal event or `[DONE]`
- **AND** proxy cleanup and failure accounting still complete

#### Scenario: An empty upstream stream does not prove exhaustion

- **GIVEN** upstream closes before sending its first SSE frame
- **WHEN** the native stream path propagates its transport exception
- **THEN** the client receives neither a terminal event nor `[DONE]`

#### Scenario: Local refusal remains a normal terminal

- **GIVEN** the proxy refuses a request before any upstream frame is sent
- **WHEN** it reports the existing local-pre-dispatch refusal
- **THEN** the client receives the existing public refusal code and message
- **AND** it is not relabeled as native retryable transport exhaustion

#### Scenario: Non-native client keeps the terminal umbrella

- **GIVEN** an OpenAI SDK or other non-native client receives the same upstream
  transport terminal
- **WHEN** codex-lb normalizes the stream
- **THEN** the client receives the existing terminal `response.failed` shape
