## Scope and ownership

Version 1 covers streaming Chat Completions through the local WebSocket bridge, including Chat Lite tool continuations. Direct upstream HTTP, model sources, cluster forwarding and a resumed or durable operation cannot assert non-dispatch in v1. If all attempts are not accounted for, omit proof. Parameter, permission and quota errors do not become transient transport failures.

## Wire format

The DSH route opts in with `X-Codex-LB-Dispatch-Recovery: 1`. Keep the original HTTP status, `error.type`, `error.code`, `error.message` and SSE form. Add `error.codex_lb_dispatch`, for example `{"version":1,"state":"not_dispatched","retryable":true}`. States: `not_dispatched`, `unconfirmed` and `accepted` (acknowledgement or output). Only the first plus literal boolean true admits retry. Unknown is omitted. The extension carries no account, credential, payload or topology details.

## Evidence

Capture a send attempt immediately before the transport write, even if it throws or is cancelled. Count all attempts for the request; timestamps, queue membership and lack of a response.created event are insufficient. Capture matching acknowledgement or emitted output before teardown. Expose authorization only for a locally generated transient terminal after the gateway has settled or declined its own fallback. Ignore or strip the reserved extension on pass-through upstream errors. Do not allow upstream-generated data to authorize a retry. In particular, a selected local WebSocket bridge may fall back to raw HTTP under its existing rules. A path that attempts this fallback, uses a model source, carries an external continuity identity, or cannot establish reservation release does not authorize client retry.

## Consumer

Read raw, per-request HTTP or SSE error objects before pi-ai converts them to display text; bind parsing to the configured CLB Chat endpoint. Keep SDK retries disabled and the existing stream, cancellation and tool settlement semantics. Carry the state through distinct structured DSH failure codes so no new Session field is required. Use the existing durable agent retry with an effective maximum of one retry and an allowlist containing only the eligible code for the opt-in route. Missing, invalid, unsupported-version or conflicting evidence cannot trigger the new retry. Preserve partial output as an incomplete attempt, never as a finished tool call. Do not install into the current profile in this phase. A compatible DSH profile uses a normal retry policy with `maxRetries: 1` and only `CODEX_LB_NOT_DISPATCHED` in `retryableCodes`; raw proof is eligible only on a non-redirected request and a `server_error` carried by HTTP 5xx JSON or by a terminal SSE error.

## Alternatives

Classifying display text cannot establish delivery and affects unrelated providers. A response header alone cannot carry a late terminal. A versioned error field and per-request raw reader retain the existing provider and retry architecture. Prefer the pinned pi-ai transport hook; if it cannot retain structured data safely, work at the corresponding adapter boundary instead of inferring state from a formatted string.

## Examples

A temporary local bridge connection failure before any candidate or fallback send may be `not_dispatched/true`. A send exception, a 100-second acknowledgement timeout or a peer 1012 without matching acknowledgement is `unconfirmed/false`. A disconnect after response.created or visible text, reasoning, or tool output is `accepted/false`. An old gateway without the extension cannot trigger the new retry.
