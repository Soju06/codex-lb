# Accepted scope and remaining delivery-stall proof

This records the September 10 decision and the earlier implementation plan.
The [later maintainer decision](https://github.com/Soju06/codex-lb/pull/1903#issuecomment-5662636957)
selects the nonblocking per-request byte cap. See [the current design](design.md)
for shared-reader delivery and native transport.

## Authority and boundary

[Soju06's September 10 disposition](https://github.com/Soju06/codex-lb/pull/1903#issuecomment-5614055969), repeated on [issue 2266](https://github.com/Soju06/codex-lb/issues/2266#issuecomment-5614718256), accepts the 256 MiB live queued-payload boundary. Blocked producer payloads count against it. Aggregate completed replay buffers and total process memory remain outside it. Completed replay retains its existing spool contract.

The same disposition requires bounded per-request delivery-stall termination, retained-prefix delivery followed by failure/EOS, reservation release, and same-session sibling progress. Those outcomes are accepted. The maximum continuous stall duration remains a maintainer decision. Upstream idle timeout measures upstream silence and cannot substitute for that decision.

Under the September 10 decision, the native HTTP-bridge bypass was kept pending separate validation; the [later transport decision](design.md) supersedes that bypass with ordinary native WebSocket selection (as enforced by `tests/integration/test_http_responses_bridge.py`). Native transport and residual performance acceptance remain separate. Do not archive this change or close issue 2266 on the strength of this reconciliation.

## Current implementation and evidence limits

Historically at `d46c98b9f8ca53ed9072f9ff59ee9f229c7ba31b` (the superseded blocking-queue implementation recorded in `deadline-flush-20260908.md`), `upstream_events.py`'s `put_with_request_deadline` used only `bridge_request_deadline` and awaited queue capacity without an independent stall timeout. On the current head, nonblocking per-request byte caps (`_HTTP_BRIDGE_LIVE_EVENT_QUEUE_REQUEST_BYTES`) and deferred-prelude reservations replace blocking producer puts, and `test_http_bridge_terminal_flush_deadline_cannot_report_success_after_lost_output` / `test_http_bridge_live_event_queue_applies_backpressure` remain revision-pinned historical records in `deadline-flush-20260908.md`. No new runtime test is claimed by this document.

| Current proof on this head | What it establishes | What remains missing / mocked |
| --- | --- | --- |
| `tests/unit/test_http_bridge_reader_deadline.py::test_full_live_queue_does_not_block_healthy_sibling` | Real shared reader revokes an overflowing request queue at the request byte cap and completes a healthy same-session sibling without waiting for request expiry | Independent stall expiry (nonblocking cap triggers immediately instead of on a stall timer) |
| `tests/integration/test_http_responses_bridge.py::test_http_bridge_terminal_flush_overflow_preserves_prefix_and_fails` | Real stream generator and dispatcher retain the fitting deferred prelude prefix, emit `upstream_unavailable` (`response.failed`) and EOS without `response.completed`, release byte accounting after draining, and invoke settlement with a non-null synthetic `ApiKeyUsageReservationData` | Submission is mocked and `_settle_stream_api_key_usage` is mocked (not an HTTP socket slow-reader trial or a database-persisted settlement outcome) |
| `tests/integration/test_http_responses_bridge.py::test_v1_responses_http_bridge_budget_exhaustion_after_first_event_stays_sse` | Real ASGI slow-send overflow under both process-wide and per-request byte caps keeps a healthy same-session sibling completing on the single upstream connection (`connect_count == 1`) | Independent stall termination |
| `tests/unit/test_http_bridge_delivery_deadline.py` | Failure latch, budget fallback, and accepted-terminal/EOS-only exception | Independent delivery-stall timing |
| `tests/unit/test_http_bridge_put_waiters.py` | Producer-owned capacity futures, cancellation/timeout reservation release, and zero per-event child tasks | Real HTTP stream end-to-end load |

The terminal-flush test drives service streaming and dispatch with submission mocked, and asserts a mocked `_settle_stream_api_key_usage` call on a synthetic reservation rather than a persisted database outcome. Historical blocking-queue execution results stay tied to their recorded candidates in `deadline-flush-20260908.md`.

## Concrete regression and design plan (historical — superseded)

> **Superseded:** This plan assumed a two-event queue with a blocking producer (`put_with_request_deadline`). The current implementation uses nonblocking `put_nowait` and a per-request byte cap that revokes only the overflowing queue (`upstream_events.py`), as specified in [design.md](design.md) and proved in `tests/integration/test_http_responses_bridge.py` and `tests/unit/test_http_bridge_delivery_deadline.py`. Retained below only as historical context.

Use the existing injected clock/scheduler and real shared reader plus stream generator. Call the future maintainer-selected duration `D`. `D` is a test parameter here, not a production default. Keep both request deadlines beyond the whole scenario. Do not shorten the request budget to simulate delivery-stall expiry.

1. Prepare A and B on one session through the existing bridge request preparation path. Attach their consumers and use a non-null API-key reservation for A. Consume A's `response.created`, then pause its consumer.
2. Send enough A events through the real reader to fill its two-event queue. Send one more A payload. Establish that its producer is waiting with charged bytes. Queue B's created/delta/completed frames behind it.
3. Advance virtual time to just before `D`. Require A's put to remain blocked and its retained bytes to remain accounted. Advance through `D` without reading A and with both request deadlines still in the future.
4. Require A's blocked put to return, its producer-owned credit to be released, and B's frames to reach successful completion on the same session. A's retained prefix and terminal bytes must remain charged. Compare accounting by ownership, not simply against zero.
5. While A remains paused, deliver A's upstream terminal before any further downstream read. Require persistence and settlement to finish before resuming A. Verify original upstream persistence and exactly-once settlement of its actual reservation. Do not replace upstream outcome with the downstream delivery failure or settle twice during later detach. Exercise explicit abandonment as a separate path.
6. Resume A. Require the exact retained prefix, one explicit failure, and EOS. Reject a later successful completion after rejected payload output. If only EOS was blocked after an accepted terminal payload, retain the existing accepted-terminal exception.
7. Drain owned tasks and require no leaked timers, pending puts, request ownership, or bytes. Repeat relevant controls with real timing and both HTTP-error propagation modes. Once SSE starts, terminal failure must stay inside the stream.

The initial regression must fail on the current head because the shared reader stays blocked past `D`, not because a proposed setting or helper is absent. Record setup/import failures separately. The implementation can then reuse the queue's existing expiry/failure latch and producer cleanup, using the earlier of the request deadline and the accepted stall bound for a capacity wait. Keep successful enqueue progress, timer cancellation, repeated cancellation, and EOS-only behavior covered. This is a proposed implementation route, not proof that the current helpers already satisfy the full contract.

A progressing-consumer control must complete even when total stream duration exceeds `D`; the bound concerns continuous blocked delivery. Test that wakeups without enqueue progress do not postpone expiry. Keep the existing process-budget failure control, including a failure payload that cannot reserve bytes.

## Pending upstream overlap

PR [2336](https://github.com/Soju06/codex-lb/pull/2336), inspected open at `940eeeeb919571117610e324cd44ba89999fc7c0`, removes optional ambiguous-continuation recovery modes. It changes request submission and streaming, which future proof fixtures may touch. Its listed scope does not implement the independent live-queue stall bound. Recheck its actual merge/head before implementation and adapt obsolete recovery-mode fixtures if necessary. Do not treat the unmerged proposal as delivery or reopen the accepted live-queue outcome.
