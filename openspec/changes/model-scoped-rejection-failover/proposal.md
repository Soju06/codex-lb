# Change: model-scoped-rejection-failover

## Why

An upstream `model_not_found` rejection is about the requested model, not the
health of the account that carried it. Treating it as a transient account
failure lets one unavailable model back off every candidate account and block
unrelated traffic. Conversely, a movable request can legitimately find an
account with a different entitlement before it has accepted an upstream
response. The WebSocket path must make that same distinction for connect and
pre-created terminal events without violating continuity ownership.

## What Changes

- Classify exact `model_not_found` for bounded pre-visible failover and keep
  account health neutral when that code reaches health handling.
- Limit Responses SSE replay to pre-visible, account-neutral dispatches with no
  top-level or nested response ID; preserve owner-bound errors and the original
  envelope when replacement selection is exhausted.
- Limit compact model-rejection failover to account-neutral payloads so
  account-bound request state never moves to a different account.
- Let a movable pre-created Responses WebSocket request retry that exact error
  before `response.created`; preserve the existing `invalid_request_error`
  behavior for all other ordinary invalid requests.
- Surface the original rejection for a required WebSocket owner; it must not
  exclude that owner and replace the error with an owner-unavailable result.

## Capabilities

### Modified Capabilities

- account-routing: model-scoped rejections do not alter account health.
- responses-api-compat: SSE replay respects response acceptance; compact model
  failover moves only account-neutral payloads; WebSocket retry remains limited
  to movable requests before acceptance.

## Impact

Shared classification, SSE replay, compact failover, stream health accounting,
and pre-created WebSocket retry paths. No setting, schema, dashboard, or
transport protocol is added.
