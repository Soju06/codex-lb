## Why

#2387 added `ProxyResponseError.local_pre_dispatch_refusal` so a refusal the
proxy raises itself before any upstream frame is sent is not mistaken for an
upstream transport failure, and applied it to the denied-anchor
before-dispatch fence only. Issue #2388 tracks the sibling refusals that reuse
one of the four transport codes and still reach a native Codex client as a
committed `200` with zero bytes.

One of them is the stale-anchor replay generation check in
`_submit_http_bridge_request_with_handoff`. A verified stale-anchor replay is
the bounded recovery retry after upstream answered the original attempt with
`previous_response_not_found`. Before dispatching it, the submit claims the
retry-circuit generation it captured; when another request has advanced the
circuit in the meantime, the replay is refused as a 503
`upstream_request_timeout` with `Retry-After`. That raise was unflagged, so for
a native client the refusal was treated as "the upstream leg died" and the
client never saw the 503.

## Per-site verdict

Provably pre-dispatch. The check sits in the same dispatch section as the
already-flagged denied-anchor fence, immediately after it, and both run before
`session.pending_requests.append(request_state)` and before
`_send_http_bridge_request_text_with_archive_id`. No path reaches the raise
after the enqueue or the send for the replay request it refuses. The original
attempt did reach upstream, but it ended with an upstream error event, not a
transport failure, and the refused replay is a separate request state that
never left the process.

## What Changes

- Set `local_pre_dispatch_refusal=True` on the stale-anchor replay generation
  suppression. Status, code, message, `Retry-After`, and the
  `stale_anchor_replay_generation_suppressed` log event are unchanged.
- When an internal bridge forward rebuilds an owner's non-200 response, keep
  the owner's `Retry-After` header on the rebuilt error, and carry it through
  the owner-forward service wrapper (`_OwnerForwardRequestError`). Without it,
  a suppression raised on the owner reaches the origin's client as a 503 with
  no retry delay.

## Capabilities

### Modified Capabilities

- responses-api-compat: the stale-anchor replay generation suppression is
  recorded as a local pre-dispatch refusal, so it reaches native Codex clients.

## Impact

`app/modules/proxy/_service/http_bridge/request_submit.py`,
`app/modules/proxy/http_bridge_forwarding.py`, and
`app/modules/proxy/_service/http_bridge/owner_forwarding.py`, with unit
regressions in `tests/unit/test_proxy_http_bridge.py`,
`tests/unit/test_http_bridge_forwarding.py`, and
`tests/unit/test_proxy_utils.py`. Delivery of flagged errors to
native clients, both before and after the downstream commit and across the
internal owner forward, already exists from #2387 and is not changed here.

Scope is this one site. The retry-circuit suppression at the top of
`_submit_http_bridge_request_with_handoff` (`_http_bridge_precreated_retry_block`)
is left for a separate change: it also carries the pre-submit and
cooldown-suppression replay attributes, so its interaction with the bridge
replay path needs its own review.
