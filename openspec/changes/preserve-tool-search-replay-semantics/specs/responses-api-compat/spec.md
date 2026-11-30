## ADDED Requirements

### Requirement: Client-owned tool-search pairs are portable only when complete

Replay safety MUST treat a completed `tool_search_call` / `tool_search_output` pair as account-neutral only if both items are self-contained, uniquely matched by a nonblank `call_id` in input order, and any declared execution owner is `client`. Duplicate or ambiguous IDs, unmatched items, malformed pair shapes, and non-string statuses MUST fail closed.

#### Scenario: Client-owned tool-search pair can move accounts

- **GIVEN** a completed `tool_search_call` with dictionary `arguments` that contain no account-scoped or MCP state
- **AND** its matching completed `tool_search_output` has no `output` field and has a `tools` list of loadable `function` or `custom` declarations, optionally with boolean `defer_loading`, or a `namespace` with nonblank `name`, optional string `description`, and a list of valid `function` / `custom` declarations
- **AND** both items omit `execution` or declare `execution: "client"`
- **WHEN** the proxy evaluates the pair for account-neutral retry
- **THEN** the pair is accepted as portable replay state

#### Scenario: Non-client tool-search owner fails closed

- **GIVEN** a completed `tool_search_call` / `tool_search_output` pair where either item declares `execution` as `server` or another non-client value
- **WHEN** the proxy evaluates the replay for account-neutral retry
- **THEN** the replay is rejected as non-portable

#### Scenario: Discovered tool declaration carries account-scoped state

- **GIVEN** a completed client-owned tool-search pair whose `tools` list contains MCP, hosted, container-bound, unknown, malformed, or nested-namespace declarations
- **WHEN** the proxy evaluates the replay for account-neutral retry
- **THEN** the replay is rejected as non-portable

#### Scenario: Tool-search output uses a shape Codex does not emit

- **GIVEN** replay input whose `tool_search_output` omits `tools`, carries an `output` field, or is marked `failed`
- **WHEN** the proxy evaluates the replay for account-neutral retry
- **THEN** the replay is rejected as non-portable

#### Scenario: Tool-search call/output matches are unique

- **GIVEN** a candidate trimmed prefix contains duplicate tool-search calls with the same `call_id`, or the input contains duplicate, missing, or misordered matching tool-search outputs
- **WHEN** the proxy evaluates the prefix for account-neutral retry
- **THEN** the replay is rejected as non-portable and no ambiguous pair is trimmed

#### Scenario: Malformed status is not a completion marker

- **GIVEN** a tool-search item lacks a usable string `id` and has a non-string `status`
- **WHEN** the proxy evaluates the item for completed replay state
- **THEN** the replay fails closed without raising an exception

### Requirement: Replay trimming preserves complete tool-search pairs

HTTP bridge and WebSocket retries MAY trim a replayed `tool_search_call` only after the pair-safety predicate passes. They MUST retain its unique matching output and following user input in order; ambiguous pairs MUST never be trimmed.

#### Scenario: Retry preserves the matching output and following input

- **GIVEN** a completed client-owned tool-search pair passes the replay-safety predicate and a user input follows the pair
- **WHEN** an HTTP bridge or WebSocket retry trims the replayed call
- **THEN** the matching output and following user input remain in order

### Requirement: WebSocket retry preserves client-history identity

After a WebSocket retry strips response-owned item IDs from an upstream body, the proxy MUST retain the original full-resend client's item count and fingerprint so the next turn's resend with original IDs matches the stored prefix.

#### Scenario: Sanitized WebSocket retry preserves client history identity

- **GIVEN** a WebSocket full resend contains the client's original item IDs and the proxy injects a continuity anchor
- **AND** a successful upstream retry strips response-owned IDs from its retry body
- **WHEN** the client resends the same history with its original IDs on the next turn
- **THEN** the proxy matches the stored prefix using the original client-input item count and fingerprint and retains the continuity anchor

### Requirement: Compact triggers are terminal and singular

The canonical Responses compact endpoint MUST forward one terminal `compaction_trigger` unchanged and reject duplicate or non-terminal triggers before upstream dispatch. The OpenAI-compatible `/v1/responses/compact` endpoint MUST retain normalization of duplicate terminal triggers and reject input whose last item is not a trigger before trailing developer/system hoisting.

#### Scenario: One terminal trigger is forwarded

- **GIVEN** a compact request whose input contains exactly one terminal
  `compaction_trigger`
- **WHEN** the proxy forwards the request upstream
- **THEN** that trigger remains in the forwarded input

#### Scenario: Canonical duplicate trigger is rejected before upstream work

- **GIVEN** a canonical Responses compact request whose input contains more than one `compaction_trigger`
- **WHEN** the proxy validates the request
- **THEN** it returns a client error before dispatching upstream work


#### Scenario: Canonical compact rejects a non-terminal trigger

- **GIVEN** a canonical Responses compact request with a `compaction_trigger` followed by a non-trigger input item
- **WHEN** the proxy validates the request
- **THEN** it returns a client error before dispatching upstream work

#### Scenario: OpenAI-compatible compact normalizes duplicate terminal triggers

- **WHEN** a client calls `POST /v1/responses/compact` with duplicate terminal
  top-level `compaction_trigger` items
- **THEN** codex-lb preserves the existing compatibility behavior and returns
  HTTP 200 when the compact operation succeeds
- **AND** the forwarded compact input contains one terminal trigger

#### Scenario: OpenAI-compatible compact rejects a trigger hidden by a trailing developer message

- **WHEN** a client calls `POST /v1/responses/compact` with a `compaction_trigger` followed by a trailing developer or system message
- **THEN** codex-lb returns HTTP 400 with `param: "input"` before dispatching upstream work
## MODIFIED Requirements

### Requirement: Verified full resend can recover from selection-time owner loss

An HTTP bridge request MAY move from an unavailable continuity owner to another account only after a typed pre-visible `continuity_owner_unavailable` account-selection result, which the HTTP bridge maps to `previous_response_owner_unavailable`, and positive durable proof that the request contains the complete retained input history. A missing durable owner is not a selector result and MUST fail closed without replay. The durable row MUST provide a positive input-item count and full fingerprint, and the raw prefix of the incoming list-shaped client input MUST match both before proxy-anchor insertion, upstream ID sanitization, or any other projection; the lookup MUST use the same canonical client-input representation from which the stored fingerprint was computed, including client-supplied `id` fields when present.

After the raw prefix proof, the service MUST construct a deterministic plaintext projection by omitting `reasoning` and `web_search_call` items and removing upstream `id` fields from every retained input item. Completed client-owned `tool_search_call` / `tool_search_output` pairs that pass the replay-safety predicate MUST remain in the projection with response-owned IDs stripped, so the replacement account receives the tool-search result instead of rerunning or losing it. Retained `internal_chat_message_metadata_passthrough` MUST contain only a nonblank string `turn_id` when present. The projected suffix after the projected prefix MUST contain a completed assistant `output_text` or `refusal` boundary with nonblank content followed by nonblank fresh text or valid fresh file/image input. The suffix MAY contain multiple intervening turns only when every non-final user-input sequence is followed by another completed assistant boundary and the final sequence ends in fresh input. Direct intrinsic calls MAY precede an assistant boundary only when terminal completed or failed outputs settle every represented call in order. A call at the end of the verified raw prefix MAY be settled by its matching output at the start of the suffix. A direct-call/output sequence alone MUST NOT prove completeness because the persisted metadata does not identify omitted parallel calls. A matching prefix followed only by new user input, empty content, tool-call-only output, in-progress or partial retained output, duplicate, unmatched, or unresolved calls, or misordered call output MUST fail closed.

The service MUST validate the complete projected request after removing `previous_response_id`; it MUST reject nonblank conversation or prompt handles, remaining encrypted content, compaction, opaque account-scoped file/container/vector handles, nonportable file schemes, hosted, MCP, program-mediated, or unknown call or tool-choice state, unknown top-level fields, unknown or malformed top-level reasoning configuration, malformed message/content shapes, and tool outputs without exactly one matching intrinsic call. Assistant messages MUST contain only supported output parts, while user, system, and developer messages MUST contain only supported input parts. Inline data images and HTTP(S) file/image content MAY remain eligible. Eligible declared tools, tool choices, and retained direct calls MUST be shape-validated, account-neutral, and self-contained. Web-search filters, context size, and approximate location MUST use only the recognized nested fields and value types. An apply-patch call MUST use exactly one representation: a recognized structured `operation` with its exact discriminated fields, a nonblank legacy `patch`, or a nonblank legacy `input`.

For an eligible replay, the service MUST remove `previous_response_id`, strip every downstream session/turn alias, clear hard affinity, exclude the unavailable owner, prevent initial bridge-owner forwarding, and submit the complete projected request through a fresh server-namespaced recovery lane. It MUST NOT replay after downstream-visible output. Selection policy conflicts, authentication/connection failures after selection, incomplete history, or any unsafe request state MUST remain fail-closed.

#### Scenario: Client-supplied full resend moves from A to B

- **GIVEN** account A owns a completed previous response and its durable row stores the completed input count and fingerprint
- **AND** a follow-up supplies that previous response plus an account-neutral full resend whose retained prefix matches both values
- **WHEN** required-owner selection returns typed `continuity_owner_unavailable` before output
- **THEN** the bridge removes the previous-response anchor and all stale affinity headers
- **AND** excludes account A and submits the complete fresh request once on account B
- **AND** the next turn for the recovered task remains on account B

#### Scenario: Proxy-injected anchor protects an equivalent full resend

- **GIVEN** a hard durable alias resolves a completed response and the incoming full resend matches its retained count and fingerprint
- **AND** the proxy injects that response as the reattach anchor
- **WHEN** required-owner selection returns typed `continuity_owner_unavailable` before output
- **THEN** the same fresh-replay rules apply after the injected anchor is removed

#### Scenario: Verified resend contains owner-bound reasoning

- **GIVEN** a verified full resend contains encrypted reasoning, server-assigned item IDs, completed web-search bookkeeping, and a completed client-owned tool-search pair
- **AND** its retained assistant and direct-tool content is otherwise complete and portable
- **WHEN** required-owner selection returns typed `continuity_owner_unavailable` before output
- **THEN** the bridge omits the reasoning and web-search bookkeeping and strips upstream item identities
- **AND** no encrypted content or upstream item identity is sent to account B
- **AND** the completed client-owned tool-search pair remains in the projected input without response-owned IDs
- **AND** the validated plaintext projection is submitted once on account B

#### Scenario: Retained request contains account-scoped state

- **GIVEN** a full resend contains a conversation or prompt handle, compaction, encrypted content outside an omitted reasoning item, an opaque account-scoped file/container/vector handle, a nonportable file scheme, hosted or MCP call or tool-choice state, an unknown call type, or an unmatched tool output
- **WHEN** its required owner is unavailable
- **THEN** the request fails with `previous_response_owner_unavailable`
- **AND** none of that state is sent to another account

#### Scenario: Request shape is not completely understood

- **GIVEN** a purported full resend contains an unknown top-level field or malformed/unknown message content
- **WHEN** its required owner is unavailable
- **THEN** replay eligibility fails closed
- **AND** the service does not infer portability from the retained fingerprint alone

#### Scenario: Matching input prefix omits the prior response output

- **GIVEN** the incoming input prefix matches the durable count and fingerprint
- **AND** the suffix contains only a new user message, a direct-call/output sequence without a later completed assistant boundary, partial retained output, or unresolved direct calls
- **WHEN** the required owner is unavailable
- **THEN** replay eligibility fails closed with `previous_response_owner_unavailable`
- **AND** the proxy does not drop the previous-response anchor or send the incomplete transcript to another account

#### Scenario: Owner was selected before a later failure

- **GIVEN** the required owner was selected successfully
- **WHEN** refresh, authentication, WebSocket connection, transport, or timeout fails before output
- **THEN** the request keeps that ordinary failure classification
- **AND** the service does not activate cross-account full-resend recovery

#### Scenario: Durable continuity row has no account owner

- **GIVEN** a durable continuity row proves retained input but has no account owner
- **WHEN** the request is evaluated before account selection
- **THEN** the bridge returns `previous_response_owner_unavailable`
- **AND** it does not treat the missing owner as a typed selector miss or replay on another account

#### Scenario: Failure occurs after visible output

- **WHEN** any part of a response has become downstream-visible
- **THEN** the service does not replay the request on another account
- **AND** it terminates through the existing partial-output failure contract
