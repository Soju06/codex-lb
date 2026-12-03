## Why

This change consolidates and supersedes the earlier `add-connection-limit-host-retry` implementation plan; the earlier change remains preserved for history.

Production session `session-449b01af-52b2-45bb-9116-1f543b5421b9` exposed four terminal shapes that the current zero-event retry does not cover: current-account quota exhaustion with a viable pool, service-restart 1012, no-close-frame after partial output, and websocket connection-limit. The first three require a clean host attempt boundary or safe account rebind; the last already has a dedicated but unimplemented plan.

The current `account_quota_continuity_blocked` behavior is too broad for the agreed policy: when the current account is exhausted but another eligible account can safely continue, CLB should retry through the existing quota switch/rebind path. Whole-pool quota exhaustion retains the existing pool-exhaustion error; unsafe continuity remains blocked.

## What Changes

- Add a plugin-owned, single-owner trusted `clb` adapter that preserves exact structured terminal codes while retaining the existing header waterfall, attribution, Chat semantics, and host fence.
- Add a DSH-plugin one-shot stream-resume permit keyed by the same `agent`, `turn`, `step`, and `signal`.
- Arm the permit only for trusted CLB typed terminals: `websocket_connection_limit_reached`, `websocket_service_restart`, `websocket_no_close_frame`, and `websocket_closed_before_completed_1000`.
- Allow partial text, reasoning, and tool-call chunks only after stock rc.3 proof that the replacement attempt discards them.
- Carry authoritative completed-tool evidence from CLB's `response.output_item.done` handling in the typed error envelope; the trusted adapter validates and materializes only those completed tools before preserving the same-attempt typed failure.
- Block retry after complete tool-call delivery or scheduling handoff. The observer must be active from attempt start; unavailable, late, or missed observation fails closed.
- Keep CLB responsible for retiring the old socket and opening a fresh connection; never concatenate a replacement response into an already-output Chat SSE stream.
- Set zero-event allowance to 0 on the controlled replacement HTTP request. Without quota rejection or account switching, the original send plus the two recovery mechanisms is capped at three physical sends.
- Change quota continuity so a viable eligible account is retried; preserve the existing pool-exhaustion error for whole-pool quota exhaustion and `account_quota_continuity_blocked` for unsafe continuity.
- Add stock isolated-host tests, CLB typed-terminal tests, quota pool-walk tests, configuration, README, and final review.

## Capabilities

- `chat-completions-compat`: typed transport terminals and host-retry boundary.
- `account-routing`: quota continuity retry when a safe eligible alternative exists.

## Impact

- DSH plugin `dsh-clb-recovery`: request-error fence, one-shot permit, observer integration, configuration, client panel, README, stock tests.
- CLB: typed public terminal mapping for 1012/no-close, socket retirement verification, quota continuity selection and tests.
- No database migration, no zero-event budget change, no CLB mid-stream concatenation.

## Non-Goals

- Generic 502/503, message-substring matching, local watchdog, unknown close provenance.
- Retry after complete tool delivery or execution handoff.
- Partial-response stitching inside one SSE stream.
- Unlimited retries or account switching after whole-pool exhaustion.
- Online deployment from this change alone.
