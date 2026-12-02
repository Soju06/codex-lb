## ADDED Requirements

### Requirement: Terminal zero-event bridge socket loss is replayed once

A pooled HTTP Responses upstream WebSocket that ends before any response event or output MUST be retired. The bridge MUST replay an eligible zero-event failure at most once on a fresh connection, preferring the original account when it is selectable and passes ordinary retry-circuit admission; replacement failure MUST NOT allow a third send. Classified account-neutral transport errors and closes after `response.created` MUST NOT be replayed. Active cooldown forbids resend to the failed account.

#### Scenario: Original account preferred unless unselectable
- **GIVEN** an eligible zero-event replay whose original account is selectable and passes ordinary retry-circuit admission
- **WHEN** the bridge opens the fresh replay connection
- **THEN** the original account is preferred
- **AND** an account-bound request retains its owner
- **AND** reusing a stream lease for a preference MUST NOT override current routing restrictions or allow selecting an account that the lease does not cover

#### Scenario: Existing replay guards remain enforced
- **WHEN** the bridge decides on a zero-event replay
- **THEN** reader and idle recovery MUST use the same durable admission check before claiming or sending a replay; a durable acknowledgement or failed lookup forbids resend
- **AND** the durable decision MUST apply only to the exact pending request and operation checked
- **AND** the bridge MUST refuse locally ineligible requests before reading durable state, including requests that exhausted their replay budget, lack required continuity proof, require stripping a client-supplied anchor without an upstream rejection that permits it, or are detached or draining
- **AND** before claiming or resending, the bridge MUST confirm under the pending lock that the checked request still owns the replay, no response progress or acknowledgement has arrived, and its consumer queue remains attached
- **AND** reader progress, including buffered model output, MUST interrupt a pending speculative durable lookup without consuming an event; idle recovery MUST NOT replace a progressed reader and MUST continue draining its response
- **AND** after the durable wait, idle recovery MUST recheck for a reader-owned replay after any terminal socket loss before settling an idle timeout and allow that replay to finish within the original request deadline
- **AND** if the request deadline or idle reader progress abandons a durable replay lookup, the bridge MUST track unfinished lookup cleanup without waiting for it before continuing the response or settling the timeout
- **AND** before resending, the bridge MUST release any response-create lease for a different account and obtain admission for the selected account
- **AND** continuity, cancellation, admission and request deadline guards MUST remain enforced

#### Scenario: Active retry-circuit cooldown does not admit same-account replay
- **GIVEN** an otherwise retry-safe request failed on a hard-affinity bridge key in active cooldown
- **WHEN** the bridge considers zero-event replay and the account-switch exception applies
- **THEN** the bridge MUST NOT resend to the failed account

#### Scenario: Transport loss does not remove the continuity anchor
- **GIVEN** a request carries previous_response_id without an existing safe continuity replay proof
- **WHEN** its socket ends without response events
- **THEN** transport loss MUST NOT authorize anchor removal
- **AND** the request MUST fail closed under existing continuity rules with no fresh-socket replay

#### Scenario: Replay-eligible socket loss is logged
- **WHEN** a replay-eligible socket loss occurs
- **THEN** the bridge logs event=zero_event_replay with the outcome in detail

#### Scenario: Clean close before first response event
- **GIVEN** a retry-safe unanchored request has seen zero response events and no output on its initial socket, and replay admission allows recovery
- **WHEN** upstream closes with code 1000
- **THEN** a fresh socket receives one replay and its completed response reaches the client

#### Scenario: Ineligible initial clean close preserves the existing failure
- **GIVEN** a pre-created request is ineligible for replay and existing failure handling maps a clean close to input rejection
- **WHEN** its initial upstream socket closes with code 1000 before any response event
- **THEN** no replay occurs and the client receives HTTP 502 with `error.code = "upstream_rejected_input"`

#### Scenario: Classified account-neutral transport error is not replayed
- **GIVEN** a pooled socket fails with a classified account-neutral transport error before any response event
- **WHEN** the bridge handles the failure
- **THEN** no replay occurs
- **AND** the original error reaches the client

#### Scenario: Nonterminal protocol errors retain protocol retry selection
- **GIVEN** an otherwise eligible portable pre-created request on a soft bridge key
- **WHEN** the adapter reports a protocol error without transport termination
- **THEN** protocol-error attribution applies and retry selection excludes the failing account

#### Scenario: Request deadline expires before resend
- **GIVEN** the bridge is recovering an eligible zero-event request
- **WHEN** reconnect, account admission, or the durable lookup consumes the remaining request budget
- **THEN** the bridge MUST NOT send another `response.create`
- **AND** it MUST release the account admission lease and settle the failed request
- **AND** the durable lookup MUST be bounded by the time remaining before the request deadline

#### Scenario: Replacement also closes
- **WHEN** the replacement closes before any response event
- **THEN** no third send occurs
- **AND** the original code and message of a classified terminal error reach the client unchanged, including when the adapter raises the error
- **AND** an unclassified replacement close fails the request with `stream_incomplete`

#### Scenario: Response progress blocks transport replay
- **WHEN** a socket ends after any response event or buffered output
- **THEN** this transport recovery MUST NOT replay the request

#### Scenario: Dead socket holds the only continuation anchor
- **GIVEN** a request carries previous_response_id without an existing safe continuity replay proof
- **WHEN** its socket ends without response events
- **THEN** no fresh socket replays the request and existing continuity failure behavior remains

#### Scenario: Transport close after acceptance is not replayed
- **GIVEN** `response.created` was forwarded and no output was observed
- **WHEN** the bridge upstream transport closes abruptly
- **THEN** the request fails with `stream_incomplete` and no replacement send occurs

#### Scenario: Required owner saturation keeps bounded recovery
- **GIVEN** an eligible replay requires a briefly saturated file-pin owner or same-account hard turn-state owner and request time remains
- **WHEN** the bridge reconnects
- **THEN** it MUST wait within the existing bounded recovery and retry that owner without fallback
- **AND** it MUST NOT immediately fail solely because the required owner is saturated

#### Scenario: Expired replay is attributed to the failed socket's account
- **GIVEN** account A's socket closed with zero events and reconnect selected account B
- **WHEN** the request deadline expires before the resend to B
- **THEN** the failure MUST be attributed to A, and B's health and account-timeout counters MUST NOT change
- **AND** the failure log MUST name the same failed account as settlement

#### Scenario: One replay budget spans reader dispatch and downstream idle recovery
- **GIVEN** a zero-event request has consumed its one permitted replay and its replacement socket closes cleanly
- **WHEN** the reader's clean-close dispatch and the downstream idle-recovery caller each decide whether the request may be sent again
- **THEN** the consumed replay budget follows the request across both callers
- **AND** neither caller can authorize a further send, so no third `response.create` occurs

#### Scenario: Failed durable lookup refuses replay and preserves clean-close settlement
- **GIVEN** a pre-created bridge socket closes cleanly before any response event
- **WHEN** the durable operation lookup fails while that clean close is handled
- **THEN** the bridge refuses the replay
- **AND** settlement keeps the original clean-close classification and applies no account penalty

### Requirement: HTTP bridge pre-response idle recovery preserves reader ownership

Downstream recovery MUST cancel and await the old reader before closing its socket, then start exactly one replacement reader. The local close MUST NOT count as an upstream clean-close failure, increment the retry circuit, or retire transferred work. The old reader's finalizer MUST keep the session live through replacement selection and connection.

#### Scenario: downstream idle recovery transfers reader ownership

- **GIVEN** the upstream reader is blocked on the current bridge socket
- **AND** the downstream HTTP stream task initiates eligible pre-response recovery
- **WHEN** the bridge replaces the upstream socket
- **THEN** the old reader is cancelled and awaited before its socket is closed
- **AND** the shared session remains live while the replacement socket opens
- **AND** idle pruning retains the registered session while the handoff is in progress
- **AND** exactly one reader owns the replacement socket
- **AND** the local close does not open or increment the retry circuit
- **AND** pending work remains attached to the replacement session

### Requirement: HTTP bridge pre-response idle recovery is bounded

At the default ten-second keepalive interval the bridge MUST start eligible
pre-response recovery after at most six silent intervals. The watchdog MUST
use time since upstream activity and the absence of a response ID or
`response.created` latency. It MUST cap silent anchored grace at two retire
thresholds and log session state, candidate count, and pending-state verdicts
when skipping a candidate.

#### Scenario: silent pre-response recovery precedes the client timeout

- **GIVEN** the upstream has produced no response event
- **AND** the default ten-second keepalive interval is active
- **WHEN** six silent intervals elapse
- **THEN** the proxy initiates eligible pre-response recovery
- **AND** at least sixty seconds remain before a 120-second client request timeout

#### Scenario: anchored stuck-gate grace is bounded

- **GIVEN** a pending HTTP bridge request has a prior continuity anchor
- **AND** no response identifier or `response.created` latency has been recorded
- **WHEN** less than two retire thresholds have elapsed since the gate began waiting
- **THEN** the watchdog does not classify the request as stale
- **WHEN** two retire thresholds elapse without upstream activity
- **THEN** the watchdog classifies the request as stale

#### Scenario: upstream activity resolves admission-flag ambiguity

- **GIVEN** a pending request has not acquired the response-created gate
- **AND** upstream activity has not produced a response identifier or `response.created`
- **WHEN** the staleness threshold elapses
- **THEN** the watchdog classifies the request as stale
- **AND** emits a low-cardinality diagnostic carrying session-closed state, candidate count, and pending-state verdicts when it skips a watchdog pass

## MODIFIED Requirements

### Requirement: Upstream websocket drops penalize affected accounts

When an upstream websocket closes while one or more streamed response requests
are pending and have not reached a terminal event, the proxy MUST record a
transient upstream error for the account before signaling failure for those
pending requests, except when the close carries a classified process-wide
network failure or upstream WebSocket liveness timeout, is a clean close
(`close_code = 1000`) before any `response.*` event, carries the classified
per-socket `upstream_keepalive_timeout` transport error, or is a terminal HTTP
bridge close/error for which the adapter positively reports that no
upstream-authored close frame was observed (`close_code` is absent, the
adapter-synthesized RFC 6455 code `1006`, or an adapter-synthesized normal
closure code on EOF). Clean pre-response closes,
keepalive timeouts, process-wide network failures, and liveness timeouts MUST
remain account-neutral and use their classified error and bounded retry or
retry-circuit handling. A frame-less terminal HTTP bridge ending MUST remain
account-neutral regardless of response-event count or buffered model-output
progress. Unless the zero-event transport recovery succeeds, it MUST still fail
the interrupted request as `stream_incomplete`. For an error-kind
message, the proxy MUST require positive adapter provenance that the transport
ended; for close-kind messages with an absent close code, it MUST require
positive adapter provenance that no close frame was received. Protocol errors
or upstream-authored empty close frames without that provenance MUST retain
their existing account-health treatment. It MUST NOT make a post-output request
eligible for transparent redispatch, and an operation with response events or
buffered model output MUST remain acknowledged in the durable ledger. HTTP bridge
transport replay MUST NOT follow any response event, including lifecycle-only
progress; independent accepted capacity-terminal retry remains governed by its own rules. Only a
frame-less drop with zero response events and no buffered model output MAY
contribute to the existing windowed eventless account drain signal; a
post-output drop MUST NOT contribute to that signal.

For other closes, the proxy MUST surface `stream_incomplete` to affected pending
requests except when a direct Responses WebSocket request has already
successfully emitted a finite integer `sequence_number`. For that sequenced
direct-WebSocket case, the proxy MUST record the request outcome as
`stream_incomplete` without emitting a synthetic terminal frame under the active
response id, then MUST close the downstream WebSocket with code 1011, unless the
request satisfies the verified no-generation prewarm recovery contract defined in
"Direct WebSocket replay never mixes numeric response sequences" and its one-shot
replay succeeds.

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
- **AND** the request does not satisfy the verified no-generation prewarm recovery contract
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


### Requirement: Accepted output-free capacity failures are replayed within a single response lifecycle

When a native Codex HTTP bridge or direct WebSocket `response.create` has been accepted upstream — `response.created` and optionally `response.in_progress` were forwarded downstream and no output item, text or tool delta, reasoning prelude, or tool call has been observed — and the turn then fails output-free, the proxy MUST re-send the request exactly once and the client MUST observe a single response lifecycle: exactly one `response.created`, no duplicated `response.in_progress`, and every later frame (including `response.completed` or a second terminal failure) carrying the response id the client already read. The bounded clean-close retry that pre-created requests receive MUST NOT extend an accepted lifecycle to a third send.

An output-free failure is either a terminal `error` / `response.failed` whose normalized code is `server_is_overloaded`, `overloaded_error`, or `model_at_capacity`, or whose message names the selected-model capacity, or, on the direct WebSocket surface, a transport close that is not account-neutral. HTTP bridge transport loss MUST instead follow the zero-event-only requirement below and MUST NOT replay an accepted lifecycle. The terminal MUST NOT name another response and MUST NOT report output items or billed output or reasoning tokens. Quota and rate-limit codes after acceptance MUST keep their stronger classification and MUST NOT be replayed. Anchored continuations without a retry-safe fresh payload, requests sharing the socket with another pending request, and requests whose replay budget is consumed MUST NOT be replayed. The other-pending check MUST be evaluated under the pending lock at the moment the replay is decided, after every await the terminal handling performs, never from a snapshot taken before such an await. The requirement "Direct WebSocket replay never mixes numeric response sequences" is unchanged: a direct WebSocket request whose forwarded prelude carried a finite integer `sequence_number` MUST NOT be replayed, and its capacity terminal or transport close keeps the existing fail-closed handling.

The replay MUST capture the client-visible response id and arm prelude suppression before the request's upstream response id is cleared. On the HTTP bridge the replay MUST re-claim the session response-create gate without waiting; when another request holds the gate the upstream terminal MUST be forwarded unchanged. The replay MUST re-acquire shared work admission before sending, and when the request body is account-neutral the failing account MUST be excluded from the replacement selection on the HTTP bridge and on a direct WebSocket whose affinity cannot resolve to a hard sticky owner. A replay that swaps a retry-safe fresh body in for an anchored one MUST re-derive its owner requirement from the fresh body (an account-neutral body releases the anchor owner's pin; an account-bound body keeps it), and the failing account MUST NOT be excluded while the replay is still required to reconnect to it. On the direct WebSocket surface the failing account MUST NOT be excluded either when the request's affinity may resolve to a hard `CODEX_SESSION` owner the request state does not carry -- a `CODEX_SESSION` affinity (bare session header or turn state) or any affinity that consults a raw legacy compatibility row (`legacy_selection_key`) -- because a resolved hard row narrows selection to its owner and excluding that owner fails every re-selection with `hard_affinity_saturated`; such a replay reconnects through selection without an exclusion, exactly as the created-only transport-close replay did before this change. When the fresh body cannot release that pin -- the client supplied the anchor, or the fresh body names an account-scoped upload -- a capacity terminal MUST re-send the anchored body to the account that accepted it and MUST NOT fail the turn closed as `previous_response_owner_unavailable`. The classified capacity code an accepted terminal is replayed under MUST be a transparent replay code (`model_at_capacity` is reported as `server_is_overloaded`). When the request is API-key-backed, the failing account's health write MUST wait for the request's reservation settlement, as for pre-created replays. On the HTTP bridge transport messages MUST NOT replay an accepted turn.

#### Scenario: Bridge terminal capacity error after acceptance is retried on another account

- **GIVEN** the HTTP responses session bridge is enabled and two accounts are selectable
- **AND** upstream delivers `response.created` and `response.in_progress` for a native Codex request and then an `error` with `code = "server_is_overloaded"` or `code = "model_at_capacity"` and no output
- **WHEN** the bridge processes that terminal
- **THEN** the request is re-sent once on the other account
- **AND** the client observes exactly one `response.created`
- **AND** the `response.completed` the client receives carries that `response.created` id

#### Scenario: Bridge bare overload code after an accepted anchored follow-up is replayed

- **GIVEN** an HTTP bridge follow-up turn whose `previous_response_id` the proxy injected and whose full resend is retained as a retry-safe fresh body
- **AND** upstream accepted it (`response.created` forwarded) and produced no output
- **WHEN** upstream then emits an `error` with code `server_is_overloaded` or `overloaded_error` whose message does not name the selected-model capacity
- **THEN** the bridge stages the single-lifecycle replay and hands the request to the pre-created retry exactly as it does after the selected-model capacity message (owner-switch prep with the fresh body, or the anchored body to its owner)
- **AND** a client-supplied anchor is forwarded unchanged, because the bridge's pre-created retry only re-sends proxy-injected anchors

#### Scenario: Bridge abrupt close after acceptance fails without replay

- **GIVEN** an unanchored native Codex bridge request whose `response.created` and `response.in_progress` were forwarded
- **WHEN** the upstream websocket closes with a non-account-neutral close before any output
- **THEN** the request fails with stream_incomplete and no replacement send occurs

#### Scenario: WebSocket accepted capacity failures are retried within one lifecycle

- **GIVEN** a direct `/backend-api/codex/responses` WebSocket request whose `response.created` and `response.in_progress` were forwarded
- **AND** the connection carries no Codex session affinity that may resolve to a hard sticky owner (no `CODEX_SESSION` kind and no raw legacy compatibility lookup)
- **WHEN** upstream then emits an output-free capacity `error` or closes the transport abruptly
- **THEN** the proxy reconnects excluding the failing account and re-sends the request once
- **AND** the client observes exactly one `response.created` and one `response.in_progress` and a `response.completed` carrying that id

#### Scenario: A sequenced direct WebSocket prelude keeps the existing fail-closed contract

- **GIVEN** a direct `/backend-api/codex/responses` WebSocket request whose forwarded `response.created` (0) and `response.in_progress` (1) carried finite integer `sequence_number` values
- **WHEN** upstream then emits an output-free capacity `error`
- **THEN** the proxy MUST NOT reconnect or re-send the request and MUST finalize and surface that terminal unchanged
- **WHEN** upstream instead closes the transport abruptly before any output
- **THEN** the proxy MUST record the request as `stream_incomplete` without emitting a synthetic terminal under the visible id and MUST close the downstream WebSocket with code 1011
- **AND** in both cases no replacement account is connected

#### Scenario: Output before the capacity failure disables the replay

- **WHEN** any `response.output_item.added`, text or tool delta, or buffered reasoning prelude was observed before the capacity terminal or transport close
- **THEN** the proxy MUST NOT replay the request and MUST forward the terminal unchanged

#### Scenario: Terminals reporting output are not replayed

- **WHEN** the capacity terminal payload carries a non-empty `output` list, `usage.output_tokens > 0`, or `usage.output_tokens_details.reasoning_tokens > 0`
- **THEN** the proxy MUST NOT replay the request

#### Scenario: Quota and rate-limit codes after acceptance stay fail-closed

- **WHEN** an accepted request fails with `rate_limit_exceeded`, `usage_limit_reached`, `insufficient_quota`, `usage_not_included`, or `quota_exceeded`, even with the selected-model capacity message
- **THEN** the proxy MUST forward the terminal without replaying

#### Scenario: Anchored continuations without a retry-safe fresh payload are not replayed

- **WHEN** the accepted request carries `previous_response_id` and no retry-safe fresh payload is retained
- **THEN** the proxy MUST forward the failure without replaying

#### Scenario: A second capacity failure surfaces one terminal under the visible id

- **WHEN** the replayed request also fails output-free, including a clean upstream close before the replay's `response.created`
- **THEN** the proxy MUST NOT attempt a third send
- **AND** the client observes one terminal failure with no second `response.created` or `response.in_progress`

#### Scenario: An anchored accepted follow-up is replayed with its fresh body on another account

- **GIVEN** a direct WebSocket follow-up turn whose `previous_response_id` the proxy injected and whose full resend is retained as a retry-safe, account-neutral fresh body
- **AND** the connection carries no Codex session affinity that may resolve to a hard sticky owner
- **AND** upstream accepted the turn (`response.created` and `response.in_progress` forwarded) on the anchor's owner
- **WHEN** upstream then emits an output-free capacity `error` with code `server_is_overloaded` or `model_at_capacity`, or closes the transport abruptly
- **THEN** the proxy re-sends the fresh body without `previous_response_id` on another account, excluding the owner
- **AND** the client observes exactly one `response.created` and a `response.completed` carrying that id

#### Scenario: An account-bound accepted replay reconnects to its owner

- **WHEN** an accepted replay's body still requires one account (bound replay owner, uploaded file, anchored owner, or turn-state owner)
- **THEN** the proxy MUST NOT exclude that account and MUST reconnect to it

#### Scenario: A Codex-session accepted replay keeps its hard sticky owner eligible

- **GIVEN** a direct WebSocket connection whose `session_id` (or thread) header selects a `CODEX_SESSION` affinity, so selection consults the raw legacy compatibility row for that key
- **AND** that raw row names one account as the hard owner while the request state carries no owner pin (unanchored, account-neutral turn)
- **AND** upstream accepted the turn on that owner (`response.created` and `response.in_progress` forwarded) and then emitted an output-free capacity `error` or closed the transport abruptly
- **WHEN** the proxy replays the turn
- **THEN** the proxy MUST NOT exclude the owner or request a sticky reallocation, and MUST reconnect through selection so the hard row resolves to the owner again
- **AND** the client observes exactly one `response.created` and a `response.completed` carrying that id, never a connect failure after `hard_affinity_saturated`
- **AND** the owner still receives the capacity health penalty (deferred behind API-key settlement when the request is keyed)
- **AND** a request whose affinity cannot resolve to a hard owner (no `CODEX_SESSION` kind, no raw legacy lookup) is still excluded and moved

#### Scenario: A transport close of a client-anchored accepted turn reconnects to its owner

- **GIVEN** a direct WebSocket accepted turn (`response.created` and `response.in_progress` forwarded) whose `previous_response_id` the client supplied and whose full resend is retained as a retry-safe fresh body
- **WHEN** upstream closes the transport abruptly before any output
- **THEN** the proxy re-sends the fresh body once to the account that accepted it, keeping the owner pin the client's anchor established and without excluding that account
- **AND** the client observes exactly one `response.created` and a `response.completed` carrying that id

#### Scenario: A turn-state session re-sends an accepted replay to its owner

- **GIVEN** a direct WebSocket connection whose `x-codex-turn-state` resolves to an owner account (the native Codex flow: the handshake token of the previous connection is echoed and the proxy injects the completed id as `previous_response_id`, retaining the full resend as a retry-safe fresh body)
- **AND** upstream accepted the follow-up on that owner and then emitted an output-free capacity `error` or closed the transport abruptly
- **WHEN** the proxy replays the turn with the fresh body
- **THEN** the turn-state owner pin survives the fresh-body install (it is a session pin, not a body pin) and the proxy MUST NOT exclude the owner
- **AND** the proxy reconnects to the owner on a fresh socket and re-sends the fresh body once
- **AND** the client observes exactly one `response.created` and a `response.completed` carrying that id, never `previous_response_owner_unavailable`
- **AND** a pre-created owner replay in the same session (capacity code before `response.created`) is likewise re-sent to the owner instead of excluding it

#### Scenario: A capacity terminal of an anchored accepted turn that cannot leave its owner is re-sent to that owner

- **GIVEN** a direct WebSocket accepted turn (`response.created` and `response.in_progress` forwarded) that carries `previous_response_id` and retains a retry-safe fresh body
- **AND** the fresh body cannot release the anchor owner's pin: the client supplied the anchor, or the fresh body names an account-scoped uploaded file
- **WHEN** upstream emits an output-free capacity `error`
- **THEN** the proxy re-sends the anchored body once to the account that accepted it, without excluding it
- **AND** the client observes exactly one `response.created` and a `response.completed` carrying that id
- **AND** the proxy MUST NOT rewrite the terminal into `previous_response_owner_unavailable`
- **AND** for an API-key-backed request the owner's health write waits for the reservation settlement

#### Scenario: Accepted replay health writes wait for API-key settlement

- **GIVEN** an API-key-backed accepted request that fails output-free and is replayed
- **WHEN** the replay reaches its terminal
- **THEN** the failing account's health write is applied only after the request's reservation settlement commits

#### Scenario: Another pending request or a busy create gate forwards the original error

- **WHEN** another request is pending on the same upstream socket, or another `response.create` holds the bridge session response-create gate
- **THEN** the proxy MUST forward the upstream terminal unchanged and MUST NOT modify the accepted request's identity

#### Scenario: A younger turn admitted while the accepted terminal is handled forwards the original error

- **GIVEN** a direct WebSocket accepted request (`response.created` and `response.in_progress` forwarded) that released the session response-create gate at `response.created`
- **AND** the sender admits and sends a younger `response.create` on the same upstream socket while the reader awaits the accepted request's thread-affinity refresh for its output-free capacity terminal
- **WHEN** the reader decides whether to replay the accepted request
- **THEN** the other-pending guard MUST observe the younger request
- **AND** the proxy MUST forward the upstream terminal unchanged, MUST NOT modify the accepted request's identity, and MUST NOT retire the shared socket under the younger request

#### Scenario: A transport close while another response shares the bridge socket replays nothing

- **GIVEN** an HTTP bridge upstream socket carrying an accepted, output-free request and a sibling: either a response the client is already reading, or a pre-created `response.create` that has not seen its `response.created` yet and still holds the session response-create gate
- **WHEN** the upstream socket closes abruptly
- **THEN** the proxy MUST NOT reconnect the accepted request alone, and MUST NOT reconnect the pre-created sibling alone either
- **AND** both pending requests fail closed with `stream_incomplete` promptly
- **AND** for the visible-sibling shape this is exactly what happened before accepted replays existed; for the pre-created-sibling shape it replaces the earlier behaviour of retrying the pre-created sibling alone while the accepted request stayed bound to the dead upstream until the stale pending sweep -- the pre-created sibling gives up its lone retry so no request is stranded

#### Scenario: A binary frame does not replay an accepted turn

- **WHEN** the bridge upstream socket yields a protocol-invalid binary frame while an accepted request is pending
- **THEN** the proxy MUST NOT replay the accepted request

### Requirement: HTTP bridge accepted replays keep a hard-capable Codex session owner eligible

For accepted output-free capacity replay on a hard HTTP bridge key whose affinity can resolve a hard owner, the bridge MUST keep the accepting account eligible and use normal fresh hard-request selection. For pre-created capacity replay, soft keys, model fallback, and hard keys that cannot resolve a hard owner, it MUST keep the failing-account exclusion. Pre-created transport closes follow the zero-event requirement. Direct WebSocket and bridge MUST share the hard-owner affinity predicate.

#### Scenario: Bridge bare-session accepted failure is re-sent to its hard sticky owner

- **GIVEN** the HTTP responses session bridge is enabled, two accounts are selectable, and a native Codex request carries a `session_id` header, so the bridge session key is hard (`session_header`) and its affinity consults the raw legacy `CODEX_SESSION` row for that value
- **AND** that raw row names the accepting account as the hard owner while the request carries no owner pin (unanchored, account-neutral turn)
- **AND** upstream delivers `response.created` and `response.in_progress` on that owner and then an output-free capacity `error` (`server_is_overloaded` or `model_at_capacity`) before any output
- **WHEN** the bridge replays the turn
- **THEN** the replacement selection is performed with no excluded account and resolves the raw row to the same owner
- **AND** the request is re-sent once to that owner on a fresh socket and never to the other account
- **AND** the client observes exactly one `response.created` and a `response.completed` carrying that id, never a `hard_affinity_saturated` selection failure or a synthetic `stream_incomplete`
- **AND** the reconnect MUST re-acquire the account-scoped response-create lease through normal selection without setting an owner pin or waiting for saturation on a self-excluded owner

#### Scenario: Accepted capacity replay follows fresh hard-request selection

- **GIVEN** an accepted output-free Codex turn is eligible to replay within its single response lifecycle on a hard `session_header`, `thread_header`, or `turn_state_header` key
- **AND** its affinity is `CODEX_SESSION` or consults a raw `legacy_selection_key` row
- **WHEN** fresh hard-request selection returns a different account (for example, a soft namespaced owner is unavailable)
- **THEN** the bridge MUST NOT require the accepting account and MUST NOT send the prior socket’s turn state in the replacement handshake


#### Scenario: Created-only capacity and soft-key bridge replays keep excluding the failing account

- **GIVEN** the same hard `session_header` bridge session whose affinity consults the raw legacy row
- **WHEN** a pre-created request (no `response.created` observed) is replayed after a capacity terminal
- **THEN** the silent account is excluded from the replacement selection exactly as before this change
- **WHEN** instead an accepted output-free request on a soft bridge session key (for example `request` or `prompt_cache`) is replayed
- **THEN** the failing account is excluded and the replay moves to another account, unchanged

### Requirement: Safe HTTP bridge pre-created retries MUST avoid stalled owners

For an unanchored HTTP bridge request safely retried after a stall before response creation, the service MUST exclude the stalled account unless the request requires its file owner. Terminal zero-event socket loss follows the zero-event replay requirement instead.

#### Scenario: unanchored bridge request stalls before response creation

- **WHEN** an unanchored HTTP bridge request stalls and is safely replayable before `response.created`
- **AND** it has no account-scoped file requirement
- **THEN** the bridge excludes the stalled account before reconnecting

#### Scenario: file-backed bridge request stalls before response creation

- **WHEN** an unanchored HTTP bridge request requires its file-owner account
- **AND** it stalls and is retried before `response.created`
- **THEN** the bridge does not exclude or clear the required file owner

## REMOVED Requirements

### Requirement: Clean upstream close before any response event fails fast

**Reason**: The terminal zero-event requirement distinguishes eligible initial loss, ineligible initial clean close, and replacement loss. The reader handoff and watchdog rules are retained separately.
