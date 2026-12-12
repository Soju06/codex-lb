# Context

## Incident evidence

The live aggregate was `codex-lb:live-stack-4d51de6` at source head
`4d51de672ed466147175f94625454645eb504454`. Request
`b81d9e10-59bd-47fb-b642-5f99dfe459d8` entered through the explicit HTTP bridge
route, selected one account, returned HTTP 200, and delivered 18 chunks totaling
111,687 bytes. At `2026-09-21T08:27:58Z` the downstream-delivery log recorded
`outcome=exception_before_terminal`, `terminal=None`, and `exc=ProxyResponseError`.
The traceback ended in `_normalize_public_responses_stream` while handling a
missing terminal event.

## Decision boundary

The core HTTP client can mark raw EOF as a synthetic transport failure. That
marker alone keeps the native abort lifecycle. Only the retry layer adds the
separate exhaustion signal that allows the public native terminal renderer
to emit a failure event.

The original transport code is retryable in Codex. Keeping it on the wire
also prevents clients or chained proxies from treating a transport failure
as quota exhaustion.

## Worked path

1. `_stream_once` reports a transport failure after output is visible.
2. `_stream_with_retry` settles the account and yields one marked
   `response.failed` carrying the original code.
3. `_normalize_public_responses_stream` consumes the marker, emits one native
   retryable `response.failed`, and stops before forwarding `[DONE]`.
4. Native Codex receives the original error instead of a silent disconnect.
   No reconnect delay is added by the proxy.
