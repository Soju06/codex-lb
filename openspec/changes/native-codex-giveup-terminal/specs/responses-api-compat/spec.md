# responses-api-compat Delta

## MODIFIED Requirements

### Requirement: Native Codex preserves upstream failure lifecycle

A raw upstream EOF MUST abort a native Codex HTTP/SSE stream without a terminal
event or `[DONE]`, even if the core client marks the transport failure.
Cleanup and failure accounting MUST run. Non-native shaping MUST stay unchanged.

After transport retry exhaustion on a committed native Codex HTTP/SSE
Responses stream, the proxy MUST send exactly one `response.failed` with the
original transport code and message. It MUST NOT invent a retry delay, expose
the internal transport marker, or forward a trailing `[DONE]`.
The failure MUST use the ID already sent in `response.created`, if present.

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

#### Scenario: Raised transport failure carries its original error

- **GIVEN** a committed native Codex HTTP stream raises a transport error
- **WHEN** the proxy emits the terminal event
- **THEN** the event carries the original transport code and message
- **AND** any SSE retry directive comes from existing retry metadata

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
