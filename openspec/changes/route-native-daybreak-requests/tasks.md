## Implementation
- [x] Persist a per-key toggle, default off, through API/cache and dashboard create/edit.
- [x] Recognize legacy Blue models and the native cyber selector using existing Trusted Cyber eligibility.
- [x] Support WebSocket, HTTP Responses and compact while preserving native fields, key scope, lineage, ownership and retry constraints.
- [x] Reject malformed, duplicate, conflicting and unsupported native selectors for opted-in keys.
- [x] Update normative specs, context and client documentation.

## Verification
- [x] Validate routing, API-key lifecycle, replay and migration regression tests on current main.
- [x] Run the relevant lint, type, dashboard, documentation and OpenSpec checks.
- [x] Review the final feature diff and add before/after screenshots.

## Conversation isolation correction
- [x] Add failing HTTP/compact and WebSocket regressions for ordinary parent/sibling routing, shared session identifiers, same-conversation persistence, and mid-session switching.
- [x] Restrict capability aliases to the conversation and direct continuations, and prevent DBB from rewriting ordinary process locality.
- [x] Verify socket transitions, ownership, restricted retries, persistence failures, and existing routing rules.
Deployment and fork-PR publication are tracked separately in the operator workflow; they do not change this routing contract.

## Simplification
- [x] Consolidate duplicated contract/context and test setup without changing routing behavior or removing regression cases.
- [x] Re-run affected tests, typing, lint and OpenSpec validation; record the required CI hook outcome.

## Upstream review follow-up
- [x] Regress and fix new WebSocket connections using the handshake key's stale account scope.
- [x] Avoid serializing typed payloads for native routing when the key is absent or opted out.
- [x] Validate focused tests and document the contributor-attribution and compact-alias scope dispositions.

## Rebased review follow-up
- [x] Preserve metadata-only conversation identity during terminal HTTP compaction.
- [x] Keep inbound parent response IDs as lookup-only restriction evidence.
- [x] Avoid continuity waits across different identified WebSocket conversations and prove required-socket reuse.
- [x] Correct the identity-less continuity contract to include existing session/turn-state cache restoration within the API-key scope.
- [x] Revalidate constrained selection after deferred response-create capacity recovery.
- [x] Re-run affected local checks: 278 affected tests, lint/format/typing, architecture/cancellation/timing/settings/migration checks, main-spec validation, strict change validation and strict documentation build passed.

Current-head cloud CI and review remain operator-workflow merge gates, tracked separately from these implementation tasks.

- [x] Recheck the current grant at the shared mandatory HTTP dispatch boundary, including retained-account and post-refresh retries, bounded reads, unavailable grants and reservation settlement.
- [x] Move the shared grant check after admission in streaming and compact; regress direct compact and terminal compaction admission/backoff races.
- [x] Keep local grant refusals out of account health and refresh the upstream timeout after grant validation.

## Compact budget refusal follow-up
- [x] Reproduce the inherited account-health penalty after local compact budget exhaustion.
- [x] Mark compact budget refusals as local failures before upstream dispatch.
- [x] Verify direct and terminal compaction for ordinary and Daybreak requests, including reservation settlement: 187 affected HTTP/compact tests pass on the DBB branch; lint/format, typing, Rust audit and strict change validation pass. Main-spec validation passes in CI mode with existing length warnings.
