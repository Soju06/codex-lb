# Tasks

## 1. Classification and ownership

- [x] 1.1 Extend the canonical model-scoped rejection classifier with the exact
  `model_not_found` code, without treating ordinary `invalid_request_error` as
  retryable.
- [x] 1.2 Reuse that classifier in stream account-health handling so retries do
  not write an account error for a model-scoped rejection.
- [x] 1.3 Keep a required WebSocket owner selected and surface its original
  model rejection instead of excluding it for another account.
- [x] 1.4 Consolidate the required-owner predicate so temporary forced-refresh
  preference cannot pin a movable model-rejection replay.
- [x] 1.5 Decide pre-created replay ownership after the fresh-body prep, so a
  proxy-injected anchor is released with its pin and the legacy
  `account_model_unsupported` failover keeps working on continuation turns;
  surface the original rejection for a turn-state owner without a reconnect.

## 2. WebSocket pre-created retry

- [x] 2.1 Reuse the canonical classifier for pre-created `error` and
  `response.failed` events before `response.created`.
- [x] 2.2 Keep accepted output, file-pinned, and previous-owner requests out
  of cross-account replay.
- [x] 2.3 Preserve the original `model_not_found` envelope when bounded
  replacement selection exhausts before opening another account.
- [x] 2.4 Keep the single model-rejection move available after a completed
  WebSocket auth refresh without allowing a second model-rejection move.

## 3. Verification

- [x] 3.1 Cover two-account HTTP rejection health neutrality and a valid
  neighbour request; cover a movable WebSocket pre-created retry and the
  owner-bound original-404 control through the public routes.
- [x] 3.2 Run proxy architecture, cancellation, timing, settings, lint/type,
  targeted route suites, and strict change validation.
- [x] 3.3 Add route regressions for temporary refresh preference, exhausted
  WebSocket envelope retention, and HTTP 404 model-rejection exhaustion.
- [x] 3.4 Add route regressions for the anchored follow-up turn (legacy and
  `model_not_found`) replaying with the fresh body on another account, and the
  turn-state owner control that surfaces the original rejection.
- [x] 3.5 Cover a second model rejection after successful refresh and a
  reauthentication replay that never completed a forced refresh.
- [x] 3.6 Cover exhausted HTTP bridge rejection, fresh WebSocket owner pin,
  pre-acceptance SSE replay, and model_not_found HTTP 429 burst exclusion.

- [x] 3.7 Cover accepted top-level and nested SSE response IDs with an ID-less
  failover control.
- [x] 3.8 Cover account-bound compact model rejection and neutral compact failover.

- [x] 3.9 Cover owner-bound SSE model rejection without account replay.
- [x] 3.10 Preserve SSE error type and parameter when movable retry exhausts.
- [x] 3.11 Cover comment-only first SSE blocks and owner-bound bridge model rejections.
- [x] 3.12 Cover both directions of latest-attempt error ordering and assert
  exhausted bridge replacement selection.
