## ADDED Requirements

### Requirement: Pre-created WebSocket model rejection retries only movable requests

For exact `model_not_found`, a pre-created WebSocket request MAY use bounded
replay before `response.created`, visible output, or an accepted ID (with no
other request pending); the legacy entitlement replay path retains its own
conditions. Selection MUST require a movable body, keeping non-releasable
owners pinned. After acceptance, exact `model_not_found` MUST fail closed,
even when its message matches capacity wording.

#### Scenario: Accepted model_not_found fails closed despite capacity wording

- **GIVEN** a WebSocket turn has already received `response.created`
- **WHEN** upstream emits exact `model_not_found` whose message says the selected model is at capacity
- **THEN** exact `model_not_found` precedence applies and the turn surfaces unchanged without capacity replay

#### Scenario: Movable pre-created model rejection retries an eligible account

- **GIVEN** a movable Responses WebSocket request has been sent but has not
  received `response.created`
- **AND** account A emits an `error` frame with code `model_not_found`
- **WHEN** account B is eligible
- **THEN** the proxy retries once through the existing bounded path on B
- **AND** it does not emit the rejection from A to the client

#### Scenario: Releasable continuity anchor still moves the follow-up turn

- **GIVEN** a Codex WebSocket session completed its first turn on account A
- **AND** the follow-up repeats the history, so the proxy anchors it on the
  completed response and retains the self-contained full resend
- **WHEN** A emits a pre-created `error` frame with the legacy entitlement
  message or with code `model_not_found`
- **THEN** the proxy installs the retained full resend, releases the anchor's
  owner pin, excludes A and replays once on eligible account B
- **AND** the client observes only B's response lifecycle

#### Scenario: Turn-state owner keeps its own pre-created model rejection

- **GIVEN** a native turn-state session whose follow-up is owner-bound to
  account A by the turn state
- **WHEN** A emits a pre-created `error` frame with the legacy entitlement
  message or with code `model_not_found`
- **THEN** the client receives A's original rejection
- **AND** A is not excluded and no replacement connect is attempted

#### Scenario: Required owner surfaces its own model rejection

- **GIVEN** a WebSocket connect is required to use previous-response owner A
- **AND** A returns HTTP 404 with code `model_not_found`
- **WHEN** the connect failure is handled
- **THEN** the client receives A's original 404 model rejection
- **AND** account A remains pinned and is not excluded
- **AND** no account B selection is attempted

#### Scenario: Fresh selection owner retains its connect rejection

- **GIVEN** a fresh WebSocket request carries a non-neutral reasoning item
- **AND** account A becomes its replay-required owner during selection
- **WHEN** A returns HTTP 404 `model_not_found` while opening the upstream socket
- **THEN** the proxy does not select another account
- **AND** the client receives A's original model rejection


#### Scenario: Input-file owner keeps its original model rejection

- **GIVEN** a pre-created WebSocket request carries an input file owned by
  account A
- **WHEN** A returns a terminal `model_not_found` rejection
- **THEN** the client receives A's original rejection
- **AND** the owner pin remains and no replacement account is selected

#### Scenario: Temporary refresh preference remains movable

- **GIVEN** a movable request retained a preferred account only for forced
  refresh and that refresh completed
- **WHEN** the account emits a pre-created `model_not_found`
- **THEN** the request follows the bounded movable replay path rather than
  treating the temporary preference as an owner pin
- **AND** even after another forced refresh completes, a second
  account/model rejection cannot trigger a further move

#### Scenario: Reauthentication without refresh does not grant a model move

- **GIVEN** account A fails authentication and the proxy moves a pre-created
  request to B without completing a forced refresh
- **WHEN** B rejects the requested model before acceptance
- **THEN** the proxy does not select a third account

#### Scenario: Exhausted movable rejection retains its envelope

- **GIVEN** a movable pre-created request receives HTTP 404
  `model_not_found` from its only eligible account
- **WHEN** bounded replacement selection cannot select another account
- **THEN** the client receives that original HTTP 404, error code, message,
  type, and parameter

### Requirement: HTTP bridge preserves exhausted model rejection

When deterministic failover is enabled and the request is eligible to switch
accounts (unanchored or neutral fresh replay without a turn-state or file owner
pin), an unanchored HTTP bridge request that receives exact `model_not_found`
before acceptance MUST use bounded account replay. When replay is disallowed or
no eligible replacement account exists, the bridge MUST preserve the original
upstream error envelope instead of returning `stream_incomplete`.

#### Scenario: Exhausted pre-created bridge rejection keeps its envelope

- **GIVEN** an unanchored bridge request receives HTTP 404 `model_not_found` before acceptance
- **AND** no replacement account is eligible
- **WHEN** the bridge exhausts bounded replay
- **THEN** the client receives the original status, code, message, type, and parameter

#### Scenario: Owner-bound bridge rejection is not generically replayed

- **GIVEN** a bridge request is bound to its selected account
- **WHEN** that account emits a pre-created `model_not_found` error
- **THEN** the bridge surfaces the original error without generic replay

### Requirement: Movable streams retry pre-acceptance model frames

A Responses stream MAY retry exact `model_not_found` only before `response.created` or visible output, and only for account-neutral dispatches. An upstream top-level `response_id`, upstream nested `response.id`, or dispatch-owner binding MUST suppress cross-account retry; a locally generated fallback ID MUST NOT count as acceptance.

#### Scenario: ID-less model rejection frame reaches an eligible sibling

- **GIVEN** a movable, account-neutral stream has not received
  `response.created` or visible output
- **AND** account A sends a `model_not_found` frame without either a top-level `response_id` or a nested `response.id`
- **WHEN** account B is eligible
- **THEN** the proxy retries on B and forwards B's response

#### Scenario: Accepted response IDs prevent SSE replay

- **GIVEN** account A emits the first `error` or `response.failed` frame with
  `model_not_found`
- **AND** the frame carries a non-empty top-level `response_id` or nested
  `response.id`
- **WHEN** another eligible account is available
- **THEN** the proxy does not dispatch the request to another account
- **AND** SDK-compatible HTTP SSE normalization preserves the original model rejection and accepted response ID

#### Scenario: Dispatch-owned model rejection stays with the selected account

- **GIVEN** account A receives a stream request with an account-bound reasoning item
- **AND** A emits a pre-visible `model_not_found` error without a response ID
- **WHEN** account B is otherwise eligible
- **THEN** the proxy does not dispatch the request to B
- **AND** the client receives A's original error code, type, message, and parameter

#### Scenario: Exhausted movable rejection preserves the upstream envelope

- **GIVEN** an account-neutral stream receives HTTP 404 `model_not_found` with `type=invalid_request_error` and `param=model`
- **AND** no replacement account is eligible
- **WHEN** bounded retry selection is exhausted
- **THEN** the terminal `response.failed` preserves the original error code, type, message, and parameter

#### Scenario: Comment keepalive precedes a response

- **GIVEN** the first upstream SSE block is a comment-only keepalive
- **WHEN** subsequent response events arrive
- **THEN** the stream continues without treating the keepalive as a JSON object

#### Scenario: Later model rejection supersedes an earlier HTTP failure

- **GIVEN** an account-neutral stream retries after an HTTP failure
- **AND** the next account emits a pre-acceptance `model_not_found` frame
- **WHEN** replacement selection is exhausted
- **THEN** the terminal error preserves the later model rejection

#### Scenario: Later HTTP failure supersedes an earlier model rejection

- **GIVEN** an account-neutral stream receives a pre-acceptance
  `model_not_found` frame from its first selected account
- **AND** the replacement account later fails with HTTP 500 or 503
- **WHEN** bounded replacement selection is exhausted
- **THEN** the terminal `response.failed` preserves the later HTTP error's code, type, message, and parameter
- **AND** it does not surface `no_accounts` or the earlier model rejection

#### Scenario: Only HTTP 500 failures before acceptance

- **GIVEN** every upstream attempt returns HTTP 500 before acceptance
- **WHEN** retries are exhausted and no replacement account is eligible
- **THEN** default SSE mode MUST emit `response.failed` with the latest upstream error's code, type, message, and parameter
- **AND** HTTP-propagating mode MUST return HTTP 500 with that error envelope

#### Scenario: Normalize a model rejection for an SDK-compatible SSE client

- **WHEN** the proxy rewrites the upstream model rejection frame for an HTTP SSE client
- **THEN** SDK-compatible HTTP SSE normalization MUST preserve the upstream response ID when rewriting a model rejection frame.

#### Scenario: Return the latest rejection when bounded SSE failover exhausts

- **WHEN** bounded failover exhausts in SSE mode
- **THEN** the terminal `response.failed` MUST preserve the latest upstream rejection's code, type, message, and parameter.
