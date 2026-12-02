# responses-api-compat Delta

## ADDED Requirements

### Requirement: Native Codex receives a terminal for confirmed transport give-up

For committed native Codex HTTP/SSE streams, direct or on a negotiated framed
owner relay, confirmed transport give-up MUST send one `response.failed` with
the original error and reuse the ID from `response.created`, if present.
The public stream MUST NOT contain internal metadata, a synthetic retry delay,
or `[DONE]` for that terminal. Only internal transport retry decisions authorize it.
Unconfirmed transport failures and give-up on legacy owner relays MUST abort.

#### Scenario: Exhausted visible native stream gets one retryable terminal

- **GIVEN** a native Codex HTTP request has received non-terminal upstream SSE
  events and the retry layer exhausts a transport failure
- **WHEN** the retry layer marks the terminal as confirmed retry exhaustion
- **THEN** the client receives one `response.failed` with the original transport
  code and message and no synthetic delay
- **AND** the terminal retains the sanitized error metadata from the retry layer
- **AND** the proxy MUST commit any keyed settlement and complete any applicable
  account-health update before emitting the terminal, preserving the original error code
- **AND** queued or failed settlement MUST NOT be treated as committed
- **AND** no marker or trailing `[DONE]` reaches the client at the public edge
- **AND** if the stream used plain HTTP fallback, closing the downstream stream
  MUST await retry iterator cleanup, including account lease release

#### Scenario: Exhausted pre-visible native attempts get the same terminal

- **GIVEN** a native Codex HTTP request has no downstream-visible output
- **AND** all eligible transport attempts are exhausted and produce a marked
  synthetic transport terminal
- **WHEN** the public Responses normalizer runs
- **THEN** it emits exactly one `response.failed` with the same original-code
  and original-message contract, including any sanitized upstream reset timing
- **AND** the retry layer MUST confirm any required keyed settlement and complete
  any applicable account-health writes before emitting the marked terminal
- **AND** a failed settlement or account-health write leaves the give-up unconfirmed
- **AND** no trailing `[DONE]` reaches the client at the public edge

#### Scenario: Untrusted input cannot confirm give-up

- **GIVEN** an upstream or public client supplies an apparent give-up signal
- **WHEN** the public stream is normalized
- **THEN** the signal is not treated as retry-policy confirmation
- **AND** only trusted internal relay framing can carry the protected signal across a relay

#### Scenario: Refresh claim contention does not confirm transport give-up

- **GIVEN** account attempts end in local refresh-claim contention without a Responses transport attempt
- **THEN** the native stream does not synthesize a give-up terminal

#### Scenario: Legacy origin has not negotiated private framing

- **GIVEN** the owner is streaming to a legacy origin without negotiated relay framing
- **WHEN** its transport retry policy gives up
- **THEN** the owner aborts the stream without a synthetic give-up terminal or `[DONE]`

#### Scenario: A confirmed owner terminal ends the native stream

- **GIVEN** a negotiated owner relay forwards a confirmed retry-exhaustion terminal
- **WHEN** the origin ends the native stream at that terminal
- **THEN** the origin MUST close its owned relay iterators before the stream finishes
- **AND** it MUST record the completed relay outcome exactly once without requiring another read

#### Scenario: Retry directive before a forwarded terminal

- **GIVEN** a tracked terminal has an SSE retry directive before its event line
- **WHEN** a framed owner relay writes the complete outer frame
- **THEN** owner delivery accounting recognizes the terminal only if the inner
  event includes data and its terminating SSE blank line (CR, LF, or CRLF)
- **AND** the event field accepts the SSE optional space after the colon
- **AND** the origin receives the original retry directive and terminal

#### Scenario: A negotiated owner relay frame cannot be decoded

- **GIVEN** the owner has acknowledged the forwarded request
- **WHEN** a negotiated frame is truncated or malformed, or claims exhaustion
  without a matching `response.failed` event containing a nested transport error
- **THEN** the proxy uses the existing owner-forward error path
- **AND** the origin does not reclaim settlement of an acknowledged reservation
- **AND** if a terminal has already been forwarded, the origin MUST NOT synthesize
  another terminal for the failed trailer

#### Scenario: An owner returns a redirect status

- **WHEN** the owner returns an HTTP redirect
- **THEN** the origin MUST NOT follow it, expose it to the client, or recover locally
- **AND** the origin MUST return a terminal gateway error and retain the owner status for diagnostics

#### Scenario: The stream wrapper handles an error

- **WHEN** the stream wrapper catches a proxy error
- **THEN** it MUST release any reservation it still owns before classifying the error
- **AND** only a string error code can identify a transport failure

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
