## Context

The model-scoped rejection is handled across direct Responses streams, compact
requests, and pre-created WebSocket turns. Replay is safe only when the body is
account-neutral and the upstream has not accepted a response ID or exposed
output. Dispatch-owned payloads remain on their selected account. See the
proposal and delta specs for the contract.

## Goals / Non-Goals

**Goals:**

- Reuse one required-owner predicate at WebSocket connect and pre-created replay points.
- Retain the exact upstream model-rejection envelope until replacement succeeds or bounded selection exhausts.
- Gate direct SSE retries on account-neutral dispatch, both response-ID shapes, and no visible output.
- Preserve the upstream error type and parameter when model-rejection selection exhausts.
- Allow compact model-rejection failover only for account-neutral serialized bodies.

**Non-Goals:**

- Do not change generic HTTP 5xx normalization or unrelated transient retry budgets.
- Do not add settings, persistence, or a new retry mechanism.
- Do not replay accepted responses or account-bound requests; keep the separate overload carrier unchanged.

## Decisions

1. Extract the existing four-signal required-owner predicate into the WebSocket
   helper layer and use it at both decision sites. A non-null preferred account
   is not sufficient because forced refresh uses it as temporary routing state.
   Duplicating the expression would let the two sites drift again.

2. Generalize the existing pre-created model-rejection fallback state instead
   of creating parallel envelope storage. The state already retains status,
   code, message, type, and param for the legacy entitlement rejection; exact
   `model_not_found` uses the same bounded lifecycle. It is cleared when a
   replacement connection starts, so a replacement's own failure is not hidden.

3. Decide pre-created replay ownership after the replay body is prepared,
   mirroring the accepted-replay branch. The anchored follow-up of a Codex
   session is pinned to the anchor's owner at dispatch, and only the fresh-body
   prep releases that pin together with the proxy-injected anchor. Evaluating
   the owner predicate before the prep silently disabled the existing legacy
   entitlement failover on every continuation turn. The owner that survives
   the prep is one the connect hard-requires (turn state); re-sending the same
   model there can only be rejected again, so that owner keeps its original
   envelope without a replacement connect.

4. Prove the contract at public HTTP and WebSocket routes. Unit checks remain
   supporting evidence; route tests cover temporary refresh preference,
   exhausted failover envelope preservation, and the HTTP 404 response.

5. Compute direct-stream retry permission only after `_authorize_payload_dispatch`
   returns whether an owner must be registered. A model rejection may move only
   when the request is account-neutral and no accepted response ID or output exists.

6. Carry the source error type and parameter on `_RetryableStreamError` for the
   model-rejection path. If bounded replacement selection exhausts, build the
   terminal `response.failed` from that original envelope; other retry paths keep
   their existing defaults.

7. Compact model rejection uses the existing account-neutral replay predicate
   on the serialized compact request before excluding the selected account.

## Risks / Trade-offs

- [A temporary preference is treated as an owner] -> The shared predicate
  deliberately excludes `force_refresh_account_id` and bare preference.
- [A later failure is masked by the old rejection] -> Clear fallback state as
  soon as a replacement connection is selected.
- [A response is replayed after acceptance] -> Keep the existing
  `awaiting_response_created`, response-id, and visible-output gates unchanged.

## Migration Plan

No data migration or deployment migration is required. Because the feature
merges cleanly onto `main` as a squashed or multi-commit change, roll back to
pre-change routing behavior by reverting the complete PR merge or commit range
for this change rather than a single merge commit against its first parent.
