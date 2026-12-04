## ADDED Requirements

### Requirement: Client-owned tool-search pairs are portable only when complete

A completed tool-search call/output pair is portable only when self-contained, client-owned when ownership is declared, and unambiguously matched in input order. Trimming MUST preserve the complete pair; other item kinds retain their existing replay rules.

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

#### Scenario: Ambiguous tool-search pairs are not trimmed

- **GIVEN** a tool-search call in the candidate removable prefix has a `call_id` also used by another tool-search call anywhere in the input, or its matching outputs are duplicate, missing, or misordered
- **WHEN** the HTTP bridge or WebSocket path attempts previous-response prefix trimming
- **THEN** no prefix is removed; all items remain in original order with existing tool-search item-ID stripping applied

#### Scenario: Explicit null status is not completion

- **GIVEN** a `tool_search_call` or `tool_search_output` has a present `status` value other than the string `"completed"`, including `null`
- **WHEN** the proxy evaluates the item for replay or prefix trimming
- **THEN** the item is not treated as completed and replay fails closed without raising an exception
- **AND** an omitted `status` retains the existing compatibility behavior

#### Scenario: Tool-search call IDs are nonblank strings

- **GIVEN** a `tool_search_call` or `tool_search_output` has a missing, blank, or non-string `call_id`
- **WHEN** the proxy evaluates the pair for account-neutral replay
- **THEN** the pair is rejected as non-portable without raising an exception

#### Scenario: Non-boolean defer_loading fails closed

- **GIVEN** a loadable tool declaration has a present non-boolean `defer_loading`
- **WHEN** the proxy evaluates the pair for account-neutral replay
- **THEN** the pair is rejected as non-portable

#### Scenario: Other replay item kinds keep existing validation

- **GIVEN** a replay contains item kinds other than `tool_search_call` or `tool_search_output`
- **WHEN** the proxy evaluates the request for account-neutral replay
- **THEN** each other item kind keeps its existing replay validation unchanged

### Requirement: Replay trimming preserves complete tool-search pairs

HTTP bridge and WebSocket retries MAY trim a replayed `tool_search_call` only after the pair-safety predicate passes. They MUST retain its unique matching output and following user input in order; ambiguous pairs MUST never be trimmed.

#### Scenario: Retry preserves the matching output and following input

- **GIVEN** a completed client-owned tool-search pair passes the replay-safety predicate and a user input follows the pair
- **WHEN** an HTTP bridge or WebSocket retry trims the replayed call
- **THEN** the matching output and following user input remain in order

### Requirement: Retry bodies preserve client-history identity after sanitization

When an HTTP bridge or WebSocket retry creates a fresh unanchored body from a retry-safe full resend, the proxy MUST preserve the original client-input item count and fingerprint for recovery proof and subsequent continuity matching, whether the continuity anchor was client-supplied or proxy-injected. The outbound body MAY remove the anchor and response-owned tool-search item IDs, but those transformations MUST NOT replace or mutate the raw client input used for prefix proof.

#### Scenario: Original client history survives a sanitized retry

- **GIVEN** a retry-safe HTTP bridge or WebSocket full resend contains the client's original input IDs and a completed assistant boundary followed by fresh input
- **AND** the continuity anchor was client-supplied or proxy-injected
- **WHEN** the retry strips response-owned IDs from its fresh body
- **THEN** the stored input count and fingerprint still represent the original client input
- **AND** a next-turn resend with the original IDs matches the stored prefix and retains the continuity anchor

#### Scenario: Recovery journal lookup and recording share one raw key

- **GIVEN** a retry-safe HTTP bridge resend has client-supplied tool-search item IDs and a proxy-injected anchor
- **WHEN** the bridge looks up and records the recovery attempt for the fresh retry
- **THEN** both operations use the same fingerprint of the anchor-free client request with the original input IDs
- **AND** outbound ID sanitization does not change that recovery key

#### Scenario: Durable reattach uses verified history when session state is absent

- **GIVEN** a durable row stores a positive input count and fingerprint for a completed response
- **AND** an HTTP bridge reattaches without an in-memory input snapshot and the client supplies a matching full resend
- **WHEN** the proxy injects the durable response anchor and prepares a safe fresh retry body
- **THEN** the raw prefix is checked against the durable count and fingerprint before projection
- **AND** the fresh body omits the proxy-injected anchor and strips response-owned tool-search IDs
- **AND** the original full-input count and fingerprint remain available for the next turn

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

An HTTP bridge MAY recover across accounts only after a pre-visible typed `continuity_owner_unavailable` result and positive durable proof of complete, portable client history. It MUST remove stale routing state, use a fresh server-namespaced recovery lane, and fail closed otherwise.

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

#### Scenario: Raw client identity is verified before projection

- **GIVEN** a durable row for a completed response stores a positive input-item count and full fingerprint from the canonical client input
- **AND** the incoming list-shaped full resend includes client-supplied `id` fields when present
- **WHEN** the bridge evaluates the retained raw prefix before recovery
- **THEN** the raw prefix MUST match both the stored count and full fingerprint using the same canonical client-input representation
- **AND** the comparison MUST occur before proxy-anchor insertion, upstream `id` sanitization, or any other projection
- **AND** a mismatch in either value MUST fail closed

#### Scenario: Replay projection preserves safe client state

- **GIVEN** a verified full resend contains reasoning, `web_search_call` bookkeeping, server-assigned item IDs, a completed client-owned tool-search pair, and retained `internal_chat_message_metadata_passthrough`
- **AND** the retained assistant and direct-tool content is otherwise complete and portable
- **WHEN** the service prepares the plaintext recovery projection
- **THEN** it MUST omit reasoning and `web_search_call` items and strip every upstream `id` from retained input items
- **AND** a completed `tool_search_call` / `tool_search_output` pair that passes replay safety MUST remain with response-owned IDs stripped
- **AND** retained `internal_chat_message_metadata_passthrough` MUST contain only a nonblank string `turn_id` when present
- **AND** inline data images and HTTP(S) file/image content MAY remain eligible

#### Scenario: Replay suffix has completed ordered boundaries

- **GIVEN** the raw prefix matches the durable count and fingerprint
- **AND** the suffix contains a completed assistant `output_text` or `refusal` boundary with nonblank content followed by nonblank fresh text or valid fresh file/image input
- **AND** every non-final user-input sequence in a multi-turn suffix is followed by another completed assistant boundary
- **AND** direct intrinsic calls before a boundary are settled by terminal completed or failed outputs in input order
- **WHEN** the required owner is unavailable
- **THEN** the suffix passes completeness only in that order
- **AND** a call at the end of the raw prefix MAY be settled by its matching output at the start of the suffix
- **AND** a direct-call/output sequence alone MUST NOT prove completeness because durable metadata does not identify omitted parallel calls
- **AND** a prefix followed only by new user input, empty content, tool-call-only output, in-progress or partial output, duplicate, unmatched, unresolved, or misordered calls/outputs MUST fail closed

#### Scenario: Projected request rejects nonportable state

- **GIVEN** the projected request retains a nonblank conversation or prompt handle, encrypted content, compaction, an opaque account-scoped file/container/vector handle, a nonportable file scheme, hosted/MCP/program-mediated/unknown call or tool-choice state, an unknown top-level field, unknown or malformed top-level reasoning configuration, malformed message/content shapes, or a tool output without exactly one matching intrinsic call
- **WHEN** the required owner is unavailable
- **THEN** replay eligibility MUST fail closed and none of that state may be sent to another account

#### Scenario: Projected request shapes are explicitly supported

- **GIVEN** assistant messages contain only supported output parts, user/system/developer messages contain only supported input parts, and declared tools, tool choices, and retained direct calls are shape-valid, account-neutral, and self-contained
- **AND** web-search filters, context size, and approximate location use only recognized nested fields and value types
- **AND** any `apply_patch` call uses exactly one representation: a recognized structured `operation` with exact discriminated fields, a nonblank legacy `patch`, or a nonblank legacy `input`
- **WHEN** the complete projection is validated after removing `previous_response_id`
- **THEN** those recognized shapes MAY remain eligible for replay

#### Scenario: Eligible recovery uses fresh routing state

- **GIVEN** a complete portable projection is eligible after account A becomes unavailable
- **WHEN** the bridge prepares the cross-account replay
- **THEN** it MUST remove `previous_response_id`, strip every downstream session/turn alias, clear hard affinity, exclude account A, and prevent initial bridge-owner forwarding
- **AND** it MUST submit the complete projection once through a fresh server-namespaced recovery lane
