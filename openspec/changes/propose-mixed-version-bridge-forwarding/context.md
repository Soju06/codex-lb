# Source and validation

The candidate comes from [Yannic Charlon's #2277](https://github.com/Soju06/codex-lb/pull/2277)
at `072e748a80f12f36a972c9ff7cee22b9f0ea3455`. The original branch retains
all author metadata. The [maintainer's split request](https://github.com/Soju06/codex-lb/pull/2277#issuecomment-5662648091)
asks for independent review after the classifier and #2088.

Yannic's `9c1d222ec` supplies the input-shape, capability, epoch and recovery
proposal. Darafei's `eeb9800cc` and `484ea740e` add compatibility and proof
composition. Darafei's `2a2135079` and `072e748a8` wire and test outbound
generated turn-state. Review the upstream receiver from #2088 before porting
those sender changes. `3169dbfdf` changes reader-handoff test timing and should
be retained only if the implementation's tests need it.

The earlier public body proof and the proof format at `9ede3db64` are distinct.
The original proposal admits ordinary compatible peers but requires a coordinated
owner cutover for file-bound or epoch-gated requests with peers using the older
shape-proof format. That boundary is a proposal to review with the maintainer.

## Test cases for an approved implementation

- New origin to new owner and ordinary legacy forwards in both directions.
  Use frozen signature fixtures in `tests/unit/test_http_bridge_forwarding.py`.
- File-bound requests and explicitly unsupported old-peer combinations.
  Use the #2277 forwarding and epoch fixtures.
- Current peer, absent capability, stale advertisement and owner epoch change.
  Cover admission before upstream dispatch using the original settings, ring
  membership and epoch fixtures.
- A client receives a generated turn-state from a forwarded turn, then echoes
  it through the origin. Verify receiver provenance and the explicit-state
  control using #2088's signed route regression and #2277's outbound cases.
- A typed pre-dispatch refusal preserves anchor and account ownership through
  recovery. Keep the original turn-state-recovery controls.
- Measure representative Responses request parses before and after any
  bridge-boundary input capture. Keep the hot path for other routes at baseline.
