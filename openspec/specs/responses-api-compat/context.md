# Responses API Compatibility Context

## Purpose and Scope

This capability implements OpenAI-compatible behavior for `POST /v1/responses`, including request validation, streaming events, non-streaming aggregation, and OpenAI-style error envelopes. The scope is limited to what the ChatGPT upstream can provide; unsupported features are explicitly rejected.

See `openspec/specs/responses-api-compat/spec.md` for normative requirements.

## Idle Codex upstream loss

After a completed response, an idle physical upstream can lose the context
that the client's next delta assumes. The proxy signals that loss by closing
the Codex downstream with code 1012. A connection identity protects a newer
shared continuity anchor from being retired by an older connection's close.
Durable account ownership remains intact.

For example, after response A completes, its upstream closes while no new
request is pending. The downstream reconnects and sends the full conversation
without an injected response-A anchor. This does not recover context that the
client no longer has; a delta alone must still follow existing fail-closed
continuity rules. Public OpenAI-compatible routes and active requests retain
their existing lifecycle behavior.

A turn received during an idle close may still be awaiting preparation or admission. Registration shares the pending lock with the close decision and checks the disconnected state before dispatch; the registered state then uses normal scope cleanup.

## Rationale and Decisions

- **Responses as canonical wire format:** Internally we treat Responses as the source of truth to avoid divergent streaming semantics.
- **Strict validation:** Required fields and mutually exclusive fields are enforced up front to match official client expectations.
- **Cursor alias compatibility:** Cursor UI model labels may append reasoning or speed suffixes to GPT-5 slugs; those are normalized to canonical upstream fields before forwarding.
- **No truncation support:** Requests that include `truncation` are rejected because upstream does not support it.
- **Compact as a separate contract:** Standalone compact is treated as a canonical opaque context-window contract, not as a variant of buffered normal `/responses`.

## Constraints

- Public-contract SSE filtering uses the `response.*` and `error` families, so
  diagnostics such as `responsesapi.websocket_timing` cannot interrupt strict
  client event deserializers. For example, a timing diagnostic between a text
  delta and `response.completed` is removed while both standard events remain.
  Native Codex requests retain vendor events; OpenAI-shaped backend requests
  follow public filtering. This does not normalize string-valued
  `response.instructions` or establish full IntelliJ compatibility (Refs #1934).

- Upstream limitations determine available modalities, tool output, and overflow handling.
- `store=true` is rejected; responses are not persisted.
- `include` values must be on the documented allowlist.
- `truncation` is rejected.
- `previous_response_id` is forwarded when `conversation` is absent, but the `conversation + previous_response_id` conflict remains rejected.
- HTTP `/v1/responses` and HTTP `/backend-api/codex/responses` now use a server-side upstream websocket session bridge by default so repeated compatible requests can keep upstream response/session continuity without forcing clients onto the public websocket route.
- Codex-affinity HTTP bridge sessions can optionally use a conservative first-request prewarm (`generate=false`), but that behavior stays behind an explicit switch so production defaults do not pay an extra upstream request unless operators opt in. The switch is the dashboard setting `http_responses_session_bridge_codex_prewarm_enabled` (Settings → Advanced → Session bridge), resolved from the settings-cache snapshot before a session's prewarm lock; its `CODEX_LB_*` environment variable is a deprecated alias that applies only while the dashboard value is unset.
- When operators configure a multi-instance bridge ring, deterministic owner enforcement now applies only to hard continuity keys such as `x-codex-turn-state` and explicit session headers. Prompt-cache-derived bridge keys remain stable for local reuse, but in gateway-safe mode a non-owner replica may tolerate that locality miss and create or reuse a local session instead of failing with `bridge_instance_mismatch`.
- Codex-facing websocket routes now advertise `x-codex-turn-state` during websocket accept and honor client-provided turn-state on reconnect so routing can stay sticky at turn granularity even when the public websocket reconnects.
- HTTP responses routes now also return `x-codex-turn-state` headers so clients that persist response headers can promote later HTTP requests from prompt-cache affinity to stronger Codex-session continuity.
- `/v1/responses/compact` keeps a final-JSON contract and preserves the raw upstream `/codex/responses/compact` payload shape as the canonical next context window instead of rewriting it through buffered `/codex/responses` streaming.
- Compact transport failures fail closed with respect to semantics: no surrogate `/codex/responses` fallback and no local compact-window reconstruction.
- Compact transport may use bounded same-contract retries only for safe pre-body transport failures and `401 -> refresh -> retry`.
- `/v1/responses/compact` is supported only when the upstream implements it.
- `prompt_cache_key` affinity on OpenAI-style routes is intentionally bounded by a dashboard-managed freshness window, unlike durable backend `session_id` or dashboard sticky-thread routing.
- Codex-native direct websocket `/backend-api/codex/responses` treats upstream `previous_response_id` as an ephemeral anchor. If that anchor goes stale, the proxy masks raw upstream details and emits the sanitized canonical `previous_response_not_found` classifier so compatible Codex clients can retry with full local history and no `previous_response_id`. The upstream Codex socket has emitted this condition both with the canonical code and as a parameterless `invalid_request_error` carrying ``Invalid `previous_response_id`.``; both shapes use the same recovery policy.
- Upstream Responses WebSockets use transport ping/pong control frames to detect a black-holed connection without confusing valid application-event silence with an idle turn. Direct and routed connections reuse `proxy_downstream_websocket_idle_timeout_seconds` for this zero-config liveness budget.
- A post-send liveness timeout is delivery-ambiguous. It remains account-neutral, is never transparently replayed, and retires the affected upstream socket so a client retry opens a fresh route without risking duplicated model work or tool side effects.
- An HTTP SSE first-event `stream_idle_timeout` is also account-neutral for health writes. The request may still exclude that account and fail over, but idle silence must not increment `error_count` or move the account into probe/drain.
- HTTP bridge settlement ownership is explicit: `closed` rejects new work but does not imply that a submitter owns existing siblings. Only a liveness-failed send claims whole-deque settlement under the lifecycle lock; otherwise the reader remains responsible for settling pending requests when the transport dies.
- Transport-end evidence on direct Python `websockets` and routed aiohttp receives distinguishes a closed transport from local decode or protocol errors. For a returned aiohttp error with an unknown cause, an independently closed socket supplies the evidence. Without it, the bridge can use its existing non-transport drop path when its settlement gates allow. The native helper retains its own classification, including backpressure.
- A DRAINING durable row with a live lease is still owned. Foreign `claim_live_session` and local session create must not steal it, including when forced recovery would otherwise run because the owner endpoint is missing; expired or ownerless DRAINING rows remain recoverable.
- Hard-affinity retry-circuit evidence is request-lifecycle evidence: retirement counts only while the bridge still owns an eventless pending request. Idle no-pending retirement remains observable but neutral, so routine socket churn cannot manufacture the first strike for a later real timeout.

## Retry health and reset evidence

HTTP bridge and direct WebSocket retry health use the same parsed reset
evidence as terminal settlement. A keyed request retains that evidence in its
deferred penalty until reservation settlement completes. See `spec.md`,
"Retry health preserves upstream quota reset evidence", for the contract.

For example, a five-day usage-limit reset must not become the 30-second
metadata-free fallback: owner retirement compares the recorded horizon with
the next request's recovery budget. The real deadline lets a later eligible
request use the existing replacement path. Client anchors, file pins, replay
proof requirements, transient-backoff policy, and automatic-reviewer session
recovery remain separate constraints. Missing or invalid metadata, including
JSON booleans, retains the established fallback. No setting or migration is
required for this change.

A required Responses owner narrows dispatch, while quota evidence still comes
from the eligible pool before that restriction. The selector checks the
owner's own usage first because paused or missing accounts can be absent from
pool calculations. A healthy peer keeps the existing retirement path available.
When all eligible accounts are exhausted, the earliest confirmed reset may
belong to a peer. If a reset falls between weekly filtering and selection,
the account stays in the evidence pool, but only windows that are still
exhausted count. Purchased credits can cover a full weekly window during
cooldown, but a full short window still limits the account. The same reset
applies when a turn fails revalidation on a reused socket. Where dashboard
single-account routing applies, only the configured account counts.
A previous-response reconnect keeps its existing
[owner and API-key scope](../sticky-session-operations/spec.md#scenario-previous-response-owner-retains-required-preferred-semantics).

## Fast Mode and Service Tiers

codex-lb accepts the OpenAI/Codex `service_tier` field on Responses and Chat
Completions compatible routes. The legacy `fast` spelling is accepted as an
alias and is forwarded upstream as the canonical `priority` tier.

Fast Mode is request-level intent, not a local speed guarantee. The upstream
Codex backend decides the actual tier for each completed response. codex-lb
therefore records three separate values in request logs:

- `requestedServiceTier`: what the client or API key asked for, after alias
  normalization.
- `actualServiceTier`: what upstream reported in the completed response, when
  upstream included it.
- `serviceTier`: the effective billable tier. This uses `actualServiceTier`
  when present and falls back to `requestedServiceTier` only when upstream omits
  the actual tier.

If a request is sent with `service_tier: "fast"` or `service_tier: "priority"`
and the completed row shows `requestedServiceTier: "priority"` but
`actualServiceTier: "default"`, codex-lb forwarded the priority request and
upstream chose the default tier. That can happen even when websocket transport
is active.

For OpenCode or Codex-compatible clients, enable Fast Mode by sending a
Responses request with:

```json
{
  "service_tier": "priority"
}
```

Clients that expose Fast Mode as `fast` may keep using that spelling; codex-lb
normalizes it to `priority` before forwarding.

### Ultrafast Processing

The [OpenAI Responses API reference](https://developers.openai.com/api/reference/resources/responses/methods/create)
documents `ultrafast` as an access-controlled processing tier currently
available for `gpt-5.6-sol`. codex-lb forwards this canonical value unchanged;
it does not grant Ultrafast access by itself.

Account eligibility comes from live or retained per-account upstream catalog
metadata. The bundled bootstrap catalog deliberately does not advertise
Ultrafast. If no account advertises the tier, an explicit Ultrafast request
cannot select an eligible account; API-key enforcement follows the existing
model-capability fallback when the model itself does not advertise the tier.

Send a Responses request with:

```json
{
  "model": "gpt-5.6-sol",
  "input": "Summarize the change.",
  "service_tier": "ultrafast"
}
```

After completion, verify that the response reports
`service_tier: "ultrafast"`. Request logs retain `ultrafast` in the requested,
actual, and effective billable tier fields when upstream confirms it.

### Operator Fast Mode prohibition

Operators can enable the Routing setting `prohibitFastMode` when qualified
Codex harness model aliases such as `gpt-5.6-sol-xhigh-fast` must run at the
normal OpenAI tier. The alias still supplies its canonical model and reasoning
effort, but does not derive `service_tier: "priority"`. This policy does not
rewrite an explicit client tier or an API-key-enforced tier; see
`openspec/specs/fast-mode-policy/context.md` for scope and operating notes.

API keys can also force the tier for traffic that uses that key. Set the key's
enforced service tier to `priority` or `fast`; both values are stored and
returned as `priority`.

To verify a completed Fast Mode request:

1. `Transport` should be `WS` if you are verifying the websocket Codex path.
2. `requestedServiceTier` should be `priority` when the client requested Fast
   Mode or the API key enforced it.
3. `actualServiceTier` is the upstream result. `default` means upstream did not
   grant priority for that response.

This distinction matters for quota and cost accounting: codex-lb prices the
request from the effective billable `serviceTier`, not from the requested tier
when upstream reports a different actual tier.

## Live HTTP bridge event delivery

Each bridge request can retain live events up to twice the existing upstream
frame limit, within the shared 256 MiB process budget. The shared reader
publishes synchronously and continues processing sibling requests. Overflow
revokes the affected request's queue. The consumer can drain its retained
prefix, an explicit failure, and EOS. Durable settlement and transcript replay
retain their existing ownership and limits.

Buffered reads remove their item synchronously. Empty reads use a future in
the consumer task so a cancelled wake cannot lose an item. Explicit detachment
releases unread payloads after the completion claimant finishes. Bridge
WebSockets use ordinary native transport selection.

## Include Allowlist (Reference)

- `code_interpreter_call.outputs`
- `computer_call_output.output.image_url`
- `file_search_call.results`
- `message.input_image.image_url`
- `message.output_text.logprobs`
- `output.encrypted_content`
- `reasoning.encrypted_content`
- `web_search_call.action.sources`

The output selector is additive: clients may request it alongside reasoning encryption.
The proxy forwards the selector unchanged and continues to reject unknown include values.
The allowlist change does not alter encrypted item handling or account routing.

## Failure Modes

- **Stream ends without terminal event:** Emit `response.failed` with `stream_incomplete`.
- **Upstream error / no accounts:** Non-streaming responses return an OpenAI error envelope with 5xx status.
- **Compact upstream transport/client failure:** Retry only inside `/codex/responses/compact` when the failure is safely retryable; otherwise return an explicit upstream error without surrogate fallback.
- **HTTP bridge session closes or expires:** The next compatible HTTP `/v1/responses` or `/backend-api/codex/responses` request recreates a fresh upstream websocket bridge session; continuity is guaranteed only within the lifetime of one active bridged session.
- **Multi-instance routing without bridge owner policy:** if operators do not configure a bridge ring or front-door affinity, continuity can still fragment across replicas. With a configured bridge ring, hard continuity keys landing on a non-owner replica are proxy-forwarded to the owner replica; the proxy fails closed only when the owner endpoint or ring membership cannot be resolved or the forward signature fails authentication. Gateway-safe prompt-cache requests may accept locality misses and continue locally instead of forwarding.
- **Codex websocket reconnects:** Reconnect continuity now depends on the client replaying the accepted `x-codex-turn-state`; generated turn-state is emitted on accept for backend Codex routes and echoed back when the client already supplies one.
- **Codex websocket stale previous-response anchors:** Direct backend Codex websocket stale-anchor failures are either replayed transparently from a self-contained full resend or surfaced as a sanitized `response.failed` whose `response.error.code` is `previous_response_not_found`; the error omits `param`, the raw upstream envelope, and the missing `resp_...` id. A connect-time failure uses the same code directly at `error.code`. This includes the parameterless upstream message ``Invalid `previous_response_id`.``. OpenAI-compatible `/v1/responses` websocket clients continue to receive generic `stream_incomplete` masking.
- **Websocket handshake forbidden/not-found:** Auto transport now fails loud on `403` / `404` instead of silently hiding the websocket regression behind HTTP fallback.
- **Upstream websocket stops answering pings:** Pending direct-WebSocket and HTTP-bridge work fails with `upstream_websocket_liveness_timeout`; the account remains healthy and the request is not replayed because upstream acceptance is unknown.
- **Repeated eventless bridge failures:** Two consecutive request-affecting pre-response failures can open the hard-key cooldown. A successful terminal response clears the state; an idle close followed by one real timeout remains only one strike.
- **Invalid request payloads:** Return 4xx with `invalid_request_error`.

## Error Envelope Mapping (Reference)

- 401 → `invalid_api_key`
- 403 → `insufficient_permissions`
- 404 → `not_found`
- 429 → `rate_limit_exceeded`
- 5xx → `server_error`

## Examples

Non-streaming request/response:

```json
// request
{ "model": "gpt-5.1", "input": "hi" }
```

```json
// response
{ "id": "resp_123", "object": "response", "status": "completed", "output": [] }
```

Cursor-style model alias request:

```json
{ "model": "gpt-5.4-mini-high", "input": "hi" }
```

This forwards upstream as `model: "gpt-5.4-mini"` with `reasoning.effort: "high"`.

Retry-circuit accounting example: an idle bridge closes with `pending=0`, then
the next request times out before `response.created`. The idle close is logged
but contributes no failure; the timeout is the first strike. Only another
consecutive eventless pending failure may open the repeated-failure cooldown.

Stale-anchor recovery example: a reconnect sends a tool-output delta with a
recent `previous_response_id`, and upstream answers
``{"type":"error","status":400,"error":{"type":"invalid_request_error","message":"Invalid `previous_response_id`."}}``.
Because the delta cannot stand alone, codex-lb returns a sanitized
`previous_response_not_found` signal on the Codex-native route so the client can
retry once with full local history. If the original request already contained a
self-contained full resend, codex-lb instead reconnects and replays that body
without the rejected anchor.

## Direct external compact forwarding

Explicit compact requests use the configured Responses source when native
continuity or an uploaded file does not pin the request to subscription accounts,
provided the selected model declares `supports_compaction: true` (missing
`supports_compaction: true` returns `400 compaction_unsupported` without
contacting the source). Once forwarded, if the source lacks `/responses/compact`
(returning 404 or 405), the proxy also translates that response into
`400 compaction_unsupported` without fallback.
For example, `/v1/responses/compact` for an external model can succeed with no
subscription accounts when the model declares compact support and the source
endpoint succeeds.

The source receives conversation history, opaque compaction state, and tool
definitions that survive the regular Responses capability filter. For example,
`supports_search_tool: true` allows the current web-search tool definition.
A completed web-search call in history remains available for compaction
regardless of that flag. Admission uses the filtered outgoing payload. The
existing source dispatcher owns concurrency, disconnect handling, settlement
and redaction. Native compact ownership and serialization stay in the native
service.

Responses capability does not guarantee provider compact support. Source
responses with status 404 or 405 are translated by the proxy into a `400
compaction_unsupported` response without fallback, rather than returned as
source errors. This feature covers explicit compact endpoints; terminal-trigger
and overflow-pinned compaction retain their existing behavior. It supplies no
provider history store or tool translator.
See issue [#2318](https://github.com/Soju06/codex-lb/issues/2318) and the requirements
in [spec.md](spec.md).

## Subagent messages after HTTP bridge replacement

Codex can append an `agent_message` when a subagent interrupts generation.
Treating that input as an unsupported replay suffix caused complete cumulative
requests to receive an old socket's `store=false` anchor. The replacement socket
then rejected the anchor, even though the client had supplied enough history.

The same-owner context proof recognizes a well-formed agent message after
retained assistant output or an exactly settled durable tool-call manifest.
For example, `[stored user input, custom call, matching output, agent message]`
can start on a replacement socket using the original input and encrypted
content. A missing output cannot be filled in by the agent message. The proof
does not make the payload portable: unavailable-owner fallback and retirement
cannot move that original body to another account. Account-neutral recovery
retains its separate eligibility and projection rules.

## Previous-response replay owner fencing

Removing a stale continuation anchor does not make every retained body
portable. Encrypted reasoning, account-scoped items, file references, and
durable bridge operation identities remain owned by the account that first
received them. The proxy records that dispatch owner and requires it on later
HTTP streaming, HTTP bridge, and direct WebSocket selections.

For example, if account A first receives encrypted reasoning and then returns a
pre-visible Trusted Access or authentication failure, account B must never
receive the retained ciphertext. One forced token refresh may replay the body
on account A; permanent failure or owner unavailability fails closed.

Verified recovery installs a replacement body and updates owner state
atomically. A canonical account-neutral replacement clears the owner and may
use normal failover. A verified nonneutral replacement, including a
Responses-Lite full resend, may replay only on the same owner and preserves the
fence.

For verified HTTP bridge full resends, completed direct function and custom tool
calls can carry both their plaintext invocation and an encrypted copy of the
call. The cross-account projection discards the encrypted copy and keeps the
plaintext call and paired output. A call without plaintext or its matching
result, an opaque agent message, or an unsupported historical control can still
keep the resend on its original owner. The `502` for a verified resend rejected
as account-scoped offers waiting for owner availability or starting a separate
thread from a conversation fork. See [the replay requirements](spec.md).

HTTP bridge tracing archive IDs do not pin neutral requests. A real durable
`operation_id` does pin the request until an explicit operation-rebind path
replaces that identity. Existing file pins and API-key settlement-before-health
ordering remain independent invariants.

## Continuity marker compatibility

The proxy returns `turn_*` or `http_turn_*` values as first-turn continuity
markers. They are useful client echoes, but they are not account-ownership
proof: an alias can be absent after bridge eviction, a process restart, or a
replica handoff. The normative routing rule is in the
`Previous-response source routing follows proven ownership` requirement in
`spec.md`.

When a missing previous-response owner reaches the compatibility path and no
independent hard owner is available, a marker-shaped value can continue only
under the existing sole-eligible-account bound. This deliberately avoids
requiring process-local issuance provenance, which would make valid HTTP bridge
and direct WebSocket reconnects fail at topology or lifecycle boundaries. A
registered marker still resolves to its recorded owner; a resolved
previous-response owner or file pin remains authoritative. A physically present
blank header and any non-synthetic marker stay hard client input and fail closed
in the owner-miss path.

For example, a client can echo `http_turn_<marker>` from an earlier HTTP
response into a later compact request after the bridge alias has disappeared.
With one eligible account, the request can use normal compact selection. In an
owner-miss continuation, an opaque client marker, a blank header, a file pin,
or an unavailable/ambiguous candidate set keeps the hard-owner or fail-closed
rule in force. The same shape-based compatibility is used when a direct
WebSocket continuation crosses an eviction, restart, or replica boundary.

Streaming selection authorizes owner compatibility before opening upstream, but
persists a new owner only after dispatch is observed. A transport failure that
is positively classified as pre-dispatch therefore leaves the body unowned and
eligible for its first real dispatch on another account. Ambiguous failures
remain owner-bound.

## HTTP alias lookup and marker-only compatibility

The [source-ownership requirement](spec.md#requirement-previous-response-source-routing-follows-proven-ownership)
distinguishes a marker's shape from the ownership evidence registered under
it. An HTTP request with only a registered `turn_*` alias still belongs to its
recorded account, even if no enabled model source matches. Skipping the alias
lookup would discard ownership before streaming or a disabled-source probe.
The lookup result is cached only after resolution, and lookup failures retain
the resolver's sanitized HTTP status and payload.

For example, an unregistered `http_turn_*` echo and a missing previous-response
owner can continue through the HTTP bridge if the requesting API key permits
exactly one eligible account. Local issuance history is not required. The
same scoped count applies to compact requests carrying only an unresolved
marker. Empty or ambiguous pools fail closed, while file pins and required
durable bridge owners retain their independent constraints. Both HTTP routes
are regression-tested, including registered aliases and lookup failures.

For cold bridge continuations, the sole-candidate result also authorizes
session creation on that account. Passing account resolution alone is not
enough when the local session has disappeared. The incoming response anchor
stays in the upstream request; this is not stale-anchor removal or proof of a
durable owner.

## Direct WebSocket registered alias ownership

Both direct WebSocket source guards run after registered alias ownership has
been reconciled with independent file and previous-response ownership. For
example, a registered `http_turn_*` alias keeps an initial request on its
subscription owner even when the requested model also appears in the source
catalog. The same decision applies to a later frame on the open socket.

The resolved alias owner stays separate from the preferred account because
compatibility selection and injected continuity can also set that preference.
A conflict fails closed before dispatch. Source-only requests still fall back
to HTTP, and existing replay handling remains unchanged. See the
[source-ownership requirement](spec.md#requirement-previous-response-source-routing-follows-proven-ownership).

## WebSocket security retry exhaustion

The [security-work retry requirement](spec.md#requirement-security-work-authorization-errors-can-route-to-authorized-accounts)
covers exhaustion after a retry as well as an initially unavailable authorized
pool. For example, an ordinary account rejects a security task, the authorized
replacement's session has expired, and excluding that replacement leaves no
authorized candidate. Authentication replay retains the original security error
so the client receives the missing-pool warning and that error, rather than an
internal account-selection code.

Connection failures can reach the same outcome. The selector signals when it
has already sent the terminal error so the connection loop does not send its
last failure again. A later independent request on the same socket checks both
terminal-event ordering and response-create gate release in regression tests.

This handling does not add ordinary-account fallback or change replay safety.
Owner-pinned requests and requests that have exposed output remain ineligible
for an account switch. Account-model rejection fallback is separate: when no
compatible replacement exists, its original 400 remains the useful failure.

The HTTP bridge also reaches pool exhaustion when its last authorized
replacement fails credential refresh or authentication before dispatch. Its
retry handler maps that internal selection code to the same missing-pool
advisory, then forwards the original security denial. For example, an ordinary
account rejects a security task and the only authorized account returns 401
both before and after refresh: the client gets the advisory and original
denial, not the replacement's internal selection failure.

## Known Client Integrations (Reference)

Third-party agents that consume the `/v1` Responses surface documented by this
capability (rendered guide: `docs/client-setup.md`). These are configuration
examples against the existing contract, not separate compatibility surfaces:

- **OpenCode** — built-in `openai` provider with a `baseURL` override; uses the
  Responses API path so `encrypted_content` / multi-turn reasoning state is
  preserved (Chat Completions custom providers drop it).
- **OpenClaw** — custom provider with `"api": "openai-responses"` against
  `/v1`; Codex-native provider builds may target `/backend-api/codex` instead.
- **Hermes Agent** (Nous Research) — named custom provider with
  `api_mode: codex_responses` against `/v1`; the responses transport carries
  reasoning state across turns like the OpenCode path.

### Codex Desktop: restoring Dot

Some Codex desktop builds hide the Dot sidebar entry when `model_provider` is
set to a custom provider ID such as `codex-lb`
([issue #2669](https://github.com/Soju06/codex-lb/issues/2669)). Keeping the
built-in `model_provider = "openai"` and setting top-level
`openai_base_url = "http://127.0.0.1:2455/backend-api/codex"` routes coding
requests through codex-lb without adding or changing proxy behavior (rendered
guide:
[Desktop app: restoring Dot](../../../docs/client-setup.md#desktop-app-restoring-dot-optional)).

- **Constraints:** Trusted, loopback-only proxy with API-key auth disabled and
  Codex signed in to ChatGPT. Because the built-in `openai` provider does not
  inherit `env_key`, `http_headers`, or `model_catalog_url` from an inactive
  `[model_providers.codex-lb]` block, deployments requiring API-key auth or
  capability headers (such as Daybreak Blue) must not disable auth to use this
  recipe.
- **Verification limits:** Reported on macOS desktop build `26.1021.31345` with
  `codex-lb` 1.24.0; other platforms, newer builds, and native voice are
  unverified.
- **Session history and rollback:** Changing `model_provider` changes which
  sessions appear in provider-filtered history. Retagging applies to every
  session matching `--from`, including pre-existing ones; preview matches with
  `--dry-run` first and use the retained backup under
  `backups/provider-retag/` in the selected Codex home (`~/.codex` by default,
  or the `--codex-home` directory passed to the command) if you need to undo a
  run. Restoring that backup overwrites the matched session files,
  `session_index.jsonl`, and `state_*.sqlite` databases with their pre-retag
  contents, so later changes are lost; with Codex stopped, copy the current
  `sessions/` directory, `session_index.jsonl`, and each `state_*.sqlite`,
  `state_*.sqlite-wal`, and `state_*.sqlite-shm` file that exists out of the
  selected Codex home before restoring. After that copy completes, for each
  `state_*.sqlite` database present in the backup directory, remove only its
  `state_<name>.sqlite-wal` and `state_<name>.sqlite-shm` files from the
  selected Codex home before copying the backup database into place so
  unmatched databases keep their live WAL and SHM sidecars. See
  [Codex session retagging](../runtime-portability/context.md#codex-session-retagging)
  for command details and recovery limits.

New client guides added to `docs/client-setup.md` should stay configuration-only
examples of this contract; anything needing new proxy behavior requires its own
OpenSpec change first.

## WebSocket capability and owner counting

Previous-response and marker owner-miss counts use the repository-visible account
collection narrowed only by API-key assignments. For example, if A may own the
previous response and only B advertises the next requested model, B is not a
unique possible owner. The same distinction applies to service tier, health,
quota, capacity, security authorization, and retry exclusions. A sole possible
owner still has to pass normal routing checks before dispatch.

This enumeration has a separate interface from routing selection so callers
cannot accidentally turn routing filters into ownership evidence. Existing
account-deletion visibility stays unchanged. The
[conversation ambiguity contract](../sticky-session-operations/spec.md#scenario-account-cap-pressure-does-not-manufacture-a-conversation-owner)
still uses its model/API-key/security-scoped pool; that is not this owner-miss
compatibility rule. Source precedence, known owners, hard pins, and replay safety
also remain unchanged.

The [owner-evidence contract](spec.md#requirement-previous-response-source-routing-follows-proven-ownership)
defines this boundary. A sole unauthorized candidate is still rejected by
normal capability routing, rather than being dispatched or replaced by an
authorized account outside the ownership constraint.

## Operational Notes

- Pre-release: run unit/integration tests and optional OpenAI client compatibility tests.
- Smoke tests: stream a response, validate non-stream responses, and verify error envelopes.
- Post-deploy: monitor `no_accounts`, `upstream_unavailable`, compact retry attempts, and compact failure phases, especially on direct compact requests.
- Post-deploy: monitor HTTP bridge reuse/create/evict/reconnect counts and any `previous_response_not_found` or queue-saturation errors on `/v1/responses` and `/backend-api/codex/responses`.
- Post-deploy: monitor `capacity_exhausted_active_sessions`, Codex-session bridge reuse/evict counts, websocket handshake 403/404 rates after the narrower auto-fallback policy, and backend Codex HTTP vs websocket cache-ratio gaps.
- When tracing compact incidents, confirm that request logs and upstream logs show direct `/codex/responses/compact` usage without surrogate `/codex/responses` fallback.
- Post-deploy: monitor `no_accounts`, `stream_incomplete`, and `upstream_unavailable`.
- Post-deploy: monitor `upstream_websocket_liveness_timeout`; recurring failures indicate a host route, VPN, proxy, or intermediary that black-holes established WebSockets.
- Post-deploy: correlate retry-circuit `opened`, `half_open`, and `reset` events with bridge `pending` and `response_events_seen` diagnostics. An idle `pending=0` retirement must not precede an immediate two-failure cooldown.
- Post-deploy: monitor `previous_response_not_found` on `/backend-api/codex/responses`; recurring spikes show repeated continuity failures, which may come from malformed client identifiers, server-side invalidation, or connection lifecycle. Clients should perform the documented full-context retry without `previous_response_id`. Investigate socket-lifecycle remediation only when a separate close-reason, reconnect, or transport diagnostic correlates with the failures.
- Websocket/Codex CLI tier verification runbook: `openspec/specs/responses-api-compat/ops.md`

## Self-contained Codex experimental context replay

Codex 0.153.1 sends inline context with `reasoning.context=all_turns`, local message/tool labels, transcript metadata, correlation IDs, and function/custom tool namespaces. The validator recognizes a closed set of fully supplied items in a temporary projection. The dispatched request keeps the native content and labels.

Context containers authenticate which encrypted tool results came from this proxy for the current key and the recorded source session; history-enabled forks can replay those results after their own session ownership is enforced. HTTP and WebSocket replay classification can project those exact ciphertext parts while keeping encrypted reasoning and unknown stored state account bound. In-memory verification evidence is never accepted from client JSON and is not serialized across replicas or durable restoration.

A complete request containing a notes read can therefore retry on eligible B after a pre-visible quota rejection on A. The source-integrated live CLI check did so, kept notes on their Pro owner and queried both Pro and Plus history. Automated tests also cover this behavior on native WebSocket and HTTP bridging. Appending unknown encrypted reasoning still blocks rotation. Sticky selection, API-key scope, retry limits, file ownership and settlement ordering continue to apply.


## Scheduled retry cleanup races

Scheduled cleanup compares the selected observation timestamp, admission generation, failure count and null-safe failure detail before deletion. For example, an old row at generation 3 survives if a replay claims generation 4 after cleanup selected it, even when the timestamp still meets the age cutoff. A conditional-delete miss ends that cleanup pass after its selected batch; the next scheduled pass applies the normal retention rules to the surviving state. See the scheduled cleanup requirement in [spec.md](spec.md).

This uses existing columns and does not establish leased-receipt lifetime protection. The receipt lifecycle and stranded-owner and success-versus-claim policy decisions remain separate in #2271 and PR #1954.

## HTTP continuation promotion

Healthy native HTTP requests use normal policy. The proxy cannot infer every
client-local WebSocket failure from HTTP alone; it uses its existing 60-second
upstream-connect failure marker as concrete failure evidence. Operator HTTP
pins and size bypasses remain effective. The image bypass keeps requests off the
HTTP session bridge but no longer pins the upstream transport, which is resolved
by ordinary precedence; an `input_image` request keeps upstream HTTP only when
its payload exceeds the WebSocket frame budget or still carries an external
image URL. External-URL detection for that decision recurses the whole input, so
a URL nested inside a tool-output array keeps the pin even though the image
inliner never rewrites it — that is the case where the URL is still external at
the upstream. The inliner and the bridge's post-inline guard still read only
top-level `input_image` items and one level of `content`; closing that is a
separate change. No new retry/session registry.

History-only locality is soft, scoped by the bridge's full API-key identifier,
and hashes the complete first user item plus instructions and model. No client
prompt cache field is overwritten. Identical initial prompts may share an idle
connection, but neither histories nor response anchors are merged; the complete
request is sent each time. Existing hard-continuity paths retain their guarded
incremental replay. Conversation IDs get their own hashed locality and are never
combined with an injected previous_response_id.

Chat keeps the existing stream conversion/usage/error/cleanup pipeline and uses
the bridge only after the source-routing branch. Backend stream=false retains
its native non-streaming upstream contract. No claimed latency percentage:
connection reuse is measured separately from admission and successful transport.

For example, a Chat client sending `[user(task), assistant(answer), user(next)]`
without session headers can open a bridge connection. Appending the next
assistant/user pair reuses that connection while sending the entire new history.
The same initial task under a different API key selects a separate connection.

Chat binds existing settlement ownership signals while advancing its bridged
stream. Predispatch failures and cancellation release origin-owned reservations;
accepted or delivery-ambiguous owner forwards retain their settlement owner.
Context bindings do not span yields because startup probes and consumers may
advance the stream from different tasks.

### Image-bypass requirement history

Provenance of `Requirement: Responses input images bypass the HTTP bridge`,
kept with the image-bypass description above. Each step narrowed or clarified
the clause. None reversed an earlier one. The bypass trigger itself has changed
only once, in `keep-replayed-history-images-on-http-bridge` (#2503).

| Date | Commit | Change to `Requirement: Responses input images bypass the HTTP bridge` | Cause |
|---|---|---|---|
| 2026-06-03 | `bcd63c827` (#903) | Added: bypass for "any `input_image` part in top-level input items, nested message content, or tool output content", "over the raw HTTP Responses stream path" | Live beta: an invalid inline PNG held a bridge pending slot until timeout |
| 2026-06-05 | `fb8800f46` (#930) | Code only: the bypass condition gains `image_generation_request` | Restore Codex image-generation tool |
| 2026-07-13 | `07c6babe4` (#1252) | Synced into the main spec unchanged | Bulk archive |
| 2026-09-11 | `cb21daaed` (#2386) | "raw HTTP" became "raw (non-bridge)"; added "MUST NOT by itself pin the upstream stream transport". The bypass trigger was unchanged | #2363: image threads pinned to upstream HTTP |
| 2026-09-26 | `keep-replayed-history-images-on-http-bridge` (#2503) | Bypass trigger narrowed: external URL anywhere, any image in the current turn, or `image_generation` | Replayed history keeps a session off the bridge permanently; #2425 |

Example: turn N of a full-history client. The screenshot came from a tool
several turns ago:

```json
{"model": "gpt-6-luna", "prompt_cache_key": "k", "input": [
  {"role": "user", "content": "look at the page"},
  {"type": "function_call", "call_id": "c1", "name": "screenshot", "arguments": "{}"},
  {"type": "function_call_output", "call_id": "c1",
   "output": [{"type": "input_image", "image_url": "data:image/png;base64,iVBOR..."}]},
  {"role": "assistant", "content": [{"type": "output_text", "text": "I see a form."}]},
  {"role": "user", "content": "now submit it"}
]}
```

- Before: `bypass reason=image`, raw path, and `upstream_transport='auto'` in
  the request log. This repeats on every later turn.
- After: the current turn is the final user message and holds no image, so the
  request stays on the bridge. If the tool output with the screenshot were the
  last item, that one request would bypass. The next turn would not.

Failure modes kept with the clause: a client that sends new images without any
model-output item before them (single-shot) still bypasses; this is the #903
behavior. An external URL in history bypasses forever. This is intended: the
upstream WebSocket does not accept it, and the bridge guard does not see nested
URLs.

## Health persistence after a terminal response

A failed account-error health write must not replace a Responses terminal that the client already received. For example, a quota failure followed by a database error must retain the original quota terminal and log the health failure. The retry loop contains ordinary post-terminal health exceptions after reservation settlement; it preserves cancellation and pre-terminal retry decisions. Issue #2033 has both a public `/v1/responses` regression and stream-handler coverage for keyed owner continuations. The implementation and excluded pre-terminal setups are recorded in `openspec/changes/archive/2026-09-10-fix-post-terminal-health-failures/context.md`.

## HTTP response ownership before delivery

An HTTP response can expose its upstream ID before the detached request-log write finishes. The stream now publishes each authoritative lifecycle ID to the existing bounded process cache before delivering that event, beginning with `response.created` when present. An immediate follow-up can resolve the selected account while the original stream or its log write is still pending. This is same-process owner readiness; it does not promise that an unfinished response is already usable by the upstream provider.

The cache retains its existing API-key partition, session-first lookup and same-key fallback. Durable lookup and unknown-owner rejection remain the miss path. Publication adds no synchronous persistence barrier, registry or cross-replica readiness guarantee, and does not strengthen session identifiers into a new authorization boundary.

Local failure events and locally assigned response IDs are separate facts. `ParsedSseBlock.is_local` identifies generated events; `response_id_is_local` excludes a generated ID even when SDK normalization wraps a real upstream error. These flags remain outside serialized event bytes and survive parsed-payload reattachment. Thus an oversized-frame failure cannot invent an upstream owner, while a real upstream error with a locally assigned ID remains a valid event for timing. The shared HTTP/direct/routed WebSocket normalizer and this provenance contract are owned here; HTTP timing consumes them through the owner dependency. Existing durable-log behavior is unchanged. See the [ownership requirement](spec.md#requirement-observed-http-response-ids-publish-same-process-ownership-before-delivery).

Canonical background JSON acknowledgements with status `queued` or `in_progress` carry the same authoritative response identity as SSE lifecycle events. The lifecycle parser includes both, and the HTTP relay keeps queued events on the parsed path. For example, a two-account request receiving a queued acknowledgement can immediately route a same-process continuation to its known account while its originating log is pending. An in-progress event following token output has the same ownership behavior. The provider still decides whether unfinished work can be continued.

## Local quarantine cleanup and durable adoption

The [cleanup requirements](spec.md#requirement-completion-cleanup-distinguishes-local-failures-from-durable-adoption) distinguish a response's local failure cutoff from the durable evidence it later adopts. A cutoff captured only after loading can erase a concurrent first strike; moving every fence earlier instead delays durable-only cleanup. Keeping both authorities preserves the existing settlement and registration timing.

For example, a local poison arm at time 100 with deadline 700 keeps deadline 700 after a longer durable poison contribution is settled. A first strike recorded during the same completion remains count 1, so the next timeout can reach the existing threshold. A verified replay retains the origin's older cutoff, including when a same-key completion load revokes durable poison before final cleanup.

This change retains the poison-preserving soft cap and TTL behavior. It does not classify unrelated keys as poisoned when the registry fills; broader overflow and unconditional memory-bound choices remain separate.

## Owner-forward SSE framing

The [owner-forward framing contract](spec.md#requirement-owner-forward-http-streams-preserve-sse-event-boundaries)
uses the canonical CR/LF separator detector while retaining the bridge's own
scheduler and request budget. For example, a created event ending in
`\r\n\r\n` followed by a completed event now reaches the origin as two events
before EOF. A trailing CR can dispatch immediately; the following LF, if any,
belongs to that ending rather than the next event.

Malformed UTF-8 decodes as U+FFFD, including final unterminated bytes; downstream
JSON validation still applies. Valid multi-byte UTF-8 split across chunks was
already buffered safely and remains intact. Ordinary owners emit LF, making
this compatibility hardening for the receiver. No migration, operator setting,
account-selection change, or new event-size policy is involved.

## Detached retirement sweep deadline

Issue #2149 bounds aggregate detached-session lock waiting during request finalization. A sweep shares five seconds: if its first attempt consumes three seconds, the next receives two, and later attempts stop at expiry. Deferred generations remain tracked for later requests and their lifecycle owners. The deadline does not cancel resource-close owners or replace their existing close timeout.

## Poisoned generated-turn-state fallback

An exact turn-state alias can refer to an older same-account durable record
while session acquisition falls back to the native thread key (or a legacy
session key). The retry circuit's poison quarantine or abandonment tombstone
on that destination must participate in full-resend anchor planning. Otherwise
planning trims a complete client history against the old anchor and submission
rejects it on the destination, causing the next full resend to repeat the loop.

For example, old turn-state row T retains a 240-item prefix while thread B has
abandoned that anchor. A verified 244-item full resend must reach the original
account with all 244 items, without an injected anchor. A cumulative resend
whose suffix omits the prior assistant output is not a safe fresh resend: it
retains the anchor and fails closed rather than silently losing context. A
delta still needs its prior context; explicit client anchors, sibling keys,
and other API-key scopes retain their existing behavior. The submit-time fence
still handles evidence that arrives after planning, including a recently
cached miss; this change does not remove that final race check or merge
historical durable records.

## Routed file transport failover

File operations follow the existing pre-visible unary retry policy. The file client carries typed dispatch provenance through its service adapter so a refused account-proxy connection can retry another eligible account even though credential-safe transport messages omit low-level details. Typed replay eligibility takes precedence over message text: a proxy endpoint named `timeout-primary` must not turn a TLS verification failure into a retry.

For example, an unpinned upload whose account A cannot connect to its proxy can complete through account B, and the resulting file owner pin belongs to B. Finalization of a file pinned to A remains on A. Ambiguous request delivery, body-read failures, and host-wide network failures do not permit cross-account retries.

Finalization may issue several upstream polls within one downstream call. A refused connection on its first poll can still use an eligible fallback account. After a poll has returned `retry` from A, however, a later refused connection must fail the operation on A: the pre-dispatch status of the later request does not undo the earlier poll's account-local progress. This applies even when no file owner pin was found; direct transport polling retains its existing behavior.

## Stateless turn-state placeholders

A proxy-generated marker can be echoed after WebSocket acceptance even if no upstream account was selected. Treating that marker alone as a missing continuation owner blocked fresh requests in pools with multiple accounts. HTTP bridge, raw HTTP and direct WebSocket now retain placeholder behavior only when the complete original body passes the existing account-neutral fresh-replay validator. They do not project or remove fields to make it pass. Opaque history and unresolved tool outputs still need owner evidence; a successful fresh request does not prove those continuations recovered.

## Ready transcript backlog

The background spooler continues bounded passes while eligible events remain, giving each operation one batch per pass. For example, 320 events queued before the first pass at batch size 32 require ten writes, without nine extra flush-interval waits. This changes backlog scheduling; paced-event coalescing and terminal persistence retain their existing behavior. See the [backlog regression coverage](../../changes/archive/2026-09-10-drain-ready-http-bridge-spool/verification.md#regression-proof).

## Owner-bound native HTTP tool history

The native tool resend requirement in [spec.md](spec.md) extends context verification on the same durable owner. For example, a completed assistant commentary followed by `function_call` and its matching `function_call_output` can accompany native timestamp metadata. When the persisted prefix fingerprint and complete response-bound call manifest match, a replacement HTTP bridge forwards the original history without reusing a dead response ID.

The temporary validation view strips replayed namespace labels and native metadata only for tool-lifecycle checks. It is never sent upstream; reasoning, compaction, leading historical controls, metadata, instructions and cache identity remain in the original body. The normal wire serializer still applies. An unknown manifest, missing parallel result, malformed item or changed prefix does not qualify.

This proof does not make the body account-neutral. An unavailable owner fails closed rather than falling back to another account, including when quarantine suppresses anchor injection. Explicit stale-anchor recovery retains the operation fence, no-visible-output check and single-replay limit. Agent-message suffixes and prefix-settled cross-account replay are separate concerns.
