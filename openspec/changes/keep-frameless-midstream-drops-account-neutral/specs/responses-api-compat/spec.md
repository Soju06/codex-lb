## MODIFIED Requirements

### Requirement: Upstream websocket drops penalize affected accounts

The proxy MUST record a transient upstream error for the account before
signaling failure when an upstream websocket closes while one or more streamed
response requests are pending and have not reached a terminal event, except
when the close carries a classified process-wide
network failure or upstream WebSocket liveness timeout, is a clean close
(`close_code = 1000`) before any `response.*` event, carries the classified
per-socket `upstream_keepalive_timeout` transport error, or is a terminal HTTP
bridge close/error for which the adapter positively reports that no
upstream-authored close frame was observed (`close_code` is absent, the
adapter-synthesized RFC 6455 code `1006`, or an adapter-synthesized normal
closure code on EOF). A frame-less terminal HTTP bridge
ending MUST remain account-neutral regardless of response-event count or
buffered model-output progress. Unless an existing bounded recovery before model or tool output
succeeds, it MUST still fail the interrupted request as `stream_incomplete`.
For an error-kind message, the proxy MUST require positive adapter provenance
that the transport ended; for close-kind messages with an absent close code, it
MUST require positive adapter provenance that no close frame was received.
Protocol errors or upstream-authored empty close frames without that provenance
MUST retain their existing account-health treatment.
It MUST NOT make a post-output request eligible for transparent redispatch, and
an operation with response events or buffered model output MUST remain
acknowledged in the durable ledger. A bounded in-flight retry is still allowed
for lifecycle-only progress under its existing rules. Only a frame-less drop
with zero response events and no buffered model output MAY contribute to the existing windowed eventless account
drain signal; a post-output drop MUST NOT contribute to that signal.

For other closes, the proxy MUST surface `stream_incomplete` to affected pending
requests except when a direct Responses WebSocket request has already
successfully emitted a finite integer `sequence_number`. For that sequenced
direct-WebSocket case, the proxy MUST record the request outcome as
`stream_incomplete` without emitting a synthetic terminal frame under the
active response id, then MUST close the downstream WebSocket with code 1011,
unless the request satisfies the verified no-generation prewarm recovery contract
in "Direct WebSocket replay never mixes numeric response sequences" and its
one-shot replay succeeds.

#### Scenario: websocket closes before pending responses complete

- **GIVEN** a streamed response request is pending on an upstream websocket
- **AND** the direct downstream response has not emitted a numeric sequence, or the request uses another transport
- **WHEN** the websocket closes before a terminal response event is observed
- **AND** the close is neither a classified account-neutral failure nor a frame-less terminal HTTP bridge ending
- **THEN** the pending request fails with `stream_incomplete`
- **AND** the account receives a transient upstream failure signal for routing

#### Scenario: frame-less HTTP bridge drop after output remains account-neutral

- **GIVEN** an HTTP bridge request has emitted model or tool output or buffered a reasoning prelude
- **WHEN** its adapter reports a close-kind ending with no received close frame or an error-kind transport ending
- **AND** no upstream-authored close frame was received
- **THEN** the request fails once with `stream_incomplete`
- **AND** the upstream request is not transparently redispatched
- **AND** the account receives no error-health write or eventless account signal

#### Scenario: sequenced direct websocket closes before completion

- **GIVEN** a direct Responses WebSocket request has successfully emitted a finite integer `sequence_number`
- **AND** the request does not satisfy the verified no-generation prewarm recovery contract or its one-shot replay does not succeed
- **WHEN** the upstream websocket closes before a terminal response event is observed
- **AND** the close does not carry a classified process-wide network failure or upstream WebSocket liveness timeout
- **THEN** the request is recorded as failed with `stream_incomplete`
- **AND** no synthetic terminal frame is emitted under the active response id
- **AND** the downstream WebSocket closes with code 1011
- **AND** the account receives a transient upstream failure signal for routing

#### Scenario: websocket liveness timeout remains account neutral

- **GIVEN** a streamed response request is pending on an upstream websocket
- **WHEN** its transport reports `upstream_websocket_liveness_timeout`
- **THEN** the pending request fails with that classified error code
- **AND** the account receives no failure-health signal
- **AND** the request is not transparently replayed

#### Scenario: clean pre-response close does not penalize the account

- **GIVEN** a hard-affinity HTTP bridge request is pending with no surfaced response event
- **WHEN** the upstream websocket closes cleanly before response output
- **THEN** the proxy records the clean-close retry-circuit outcome
- **AND** the selected account is not penalized

#### Scenario: created-only generate-false Codex prewarm recovers
- **GIVEN** a direct Responses WebSocket request is classified by Codex turn
  metadata as `request_kind = "prewarm"`
- **AND** its normalized request body contains `generate = false`
- **AND** only `response.created` at numeric sequence `0` has been sent
  downstream, with no other response progress or visible output
- **WHEN** the upstream websocket closes before the terminal event
- **THEN** the proxy MAY perform the existing bounded one-shot replay
- **AND** it suppresses the replayed `response.created`
- **AND** it forwards only replay numeric sequences that advance beyond `0`
- **AND** the recovered request is finalized and logged exactly once

### Requirement: Abrupt eventless upstream websocket drops remain account-neutral

A terminal HTTP bridge drop with proven frame-less transport provenance MUST NOT write per-drop account error-health (`record_error`), even after model output. A locally synthesized 1006 is frame-less. The proxy MUST record a settled drop in the existing windowed account-drain signal only if it observed zero response events and no buffered model output, and no established account-neutral transport classification already applies. Drops recovered by bounded replay and classified neutral failures retain their existing handling. The per-bridge retry circuit MUST still record the settled failure at bridge scope.

#### Scenario: Sporadic frame-less drops do not strand a continuity-bound conversation

- **GIVEN** a conversation continuity-bound to account A via `previous_response_id`
- **AND** account A's upstream websocket drops three times with no close frame and zero response events, spread wider than the eventless failure window
- **WHEN** the client sends the next continuity-bound follow-up
- **THEN** account A's `error_count` receives no per-drop increment and stays below the error-backoff threshold
- **AND** the follow-up still routes to account A instead of failing with `previous_response_owner_unavailable`

#### Scenario: Repeated eventless drops inside the window still drain the account

- **GIVEN** an account whose upstream websocket drops with no close frame and zero response events on three separate bridge failures within the eventless failure window
- **WHEN** the third drop is recorded
- **THEN** the windowed eventless failure signal applies the minimum drain penalty so new turns avoid the account until its health probe succeeds

#### Scenario: Attributable close frames and protocol errors keep the account penalty

- **GIVEN** an upstream-authored close frame that is not covered by an account-neutral exception, or a non-terminal protocol-invalid frame
- **WHEN** the reader failure path settles the pending requests
- **THEN** the account penalty semantics are unchanged from before this change
