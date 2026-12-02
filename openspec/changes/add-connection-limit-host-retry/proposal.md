## Why

> Superseded by `add-bounded-stream-resume`, which consolidates connection-limit, service-restart 1012, no-close-frame partial recovery, and quota continuity retry.

An explicit upstream `websocket_connection_limit_reached` terminal currently ends the DSH turn. CLB retires the expired bridge and surfaces the typed error; the DSH recovery plugin's host fence then prevents a second request. Production session `session-449b01af-52b2-45bb-9116-1f543b5421b9` stopped this way even though its attempt contained only partial tool-call chunks and no completed tool-call delivery or execution event.

Partial text, reasoning, and tool-call chunks are not by themselves a tool-execution boundary. The desired behavior is one clean host-level retry for this exact typed terminal, using the host's real attempt boundary so partial blocks are discarded rather than stitched into the ordinary Chat SSE stream.

## What Changes

- Add an independent DSH-plugin one-shot retry permit keyed by the same `agent`, `turn`, `step`, and `signal`.
- Allow exactly one host retry only for CLB's trusted `websocket_connection_limit_reached` terminal; do not match message substrings or generic HTTP 502.
- Require a trusted host observation proving no complete tool call was delivered or handed off for execution. Partial chunks alone do not block retry.
- Keep CLB responsible for retiring the expired socket and opening a fresh WebSocket on the replacement request; do not restart inside an already-output ordinary Chat SSE stream.
- Keep the existing standalone zero-event retry budget and semantics unchanged. On the single connection-limit host retry, disable any new zero-event allowance. For the failure sequence without additional quota rejection or account switching, the original send plus the two recovery mechanisms adds at most two sends (three total); existing quota paths remain outside this count.
- Add stock isolated-host tests for partial text/reasoning/tool-call recovery, complete-tool delivery races, cancellation, duplicate terminals, request isolation, and other-provider isolation.
- After acceptance, default the DSH permit to one retry; 0 disables it. CLB behavior without the DSH permit remains unchanged.

## Capabilities

- `chat-completions-compat`: added typed connection-limit terminal and host-retry boundary.

## Impact

- DSH plugin: `dsh-clb-recovery` request-error fence, one-shot permit state, configuration, README, and stock isolated-host tests.
- CLB: verify and preserve the existing typed connection-expiration handling and socket retirement; add only missing evidence or tests required by the contract.
- No database migration, no zero-event budget change, no CLB mid-stream concatenation, and no online deployment in this task.

## Non-Goals

- Retrying generic 502/503, message-substring matches, local watchdog closes, or unknown transport failures.
- Retrying after a complete tool call was delivered or handed off for execution.
- Continuing a partial assistant response inside the same SSE stream.
- Changing the zero-event retry allowance or its N=1 budget.
- Weakening the host fence for any other provider or request.
