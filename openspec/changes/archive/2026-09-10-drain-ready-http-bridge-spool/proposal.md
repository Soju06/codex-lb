## Why

The HTTP bridge event flusher sleeps for another interval after each batch even when queued events remain. A queue that spans multiple batches therefore incurs an unnecessary wait between passes.

## What Changes

- Continue bounded background flush passes while eligible events remain queued.
- Preserve one batch per operation per pass, terminal ownership, failure handling and shutdown cancellation.
- Add public-interface regression coverage for draining queued batches without another interval wait.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: Background transcript persistence does not wait for new events or another interval while eligible backlog remains.

## Impact

Only the Python HTTP bridge event batcher and its tests change. No dependency, setting, schema, frontend or transport change is required. Terminal timeout work in PR #1997 remains independently owned.
