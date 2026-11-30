# responses-api-compat Delta

## ADDED Requirements

### Requirement: Native Codex receives a terminal for confirmed transport give-up

On a committed native Codex HTTP/SSE stream, a retry-layer decision to end
transport attempts MUST emit one `response.failed` with the original code and
message. Use the ID sent in `response.created`, if present. Do not add a delay,
expose internal markers, or send `[DONE]`. A raw EOF or transport exception
without that decision MUST keep the existing abort lifecycle.

#### Scenario: Exhausted visible native stream gets one retryable terminal

- **GIVEN** a native Codex HTTP request has received non-terminal upstream SSE
  events and the retry layer exhausts a transport failure
- **WHEN** the retry layer marks the terminal as confirmed retry exhaustion
- **THEN** the client receives one `response.failed` with the original transport
  code and message and no synthetic delay
- **AND** the same code remains the internal settlement/log code
- **AND** no marker or `[DONE]` reaches the client

#### Scenario: Exhausted pre-visible native attempts get the same terminal

- **GIVEN** a native Codex HTTP request has no downstream-visible output
- **AND** all eligible transport attempts are exhausted and produce a marked
  synthetic transport terminal
- **WHEN** the public Responses normalizer runs
- **THEN** it emits exactly one `response.failed` with the same original-code
  and original-message contract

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
