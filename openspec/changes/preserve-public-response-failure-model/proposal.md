## Why

When a public Responses stream ends before upstream emits a response envelope, the compatibility normalizer synthesizes a `response.created` event from a failure payload which may omit `model`. Strict clients reject that first event instead of receiving the real terminal error.

## What Changes

- Carry the effective request model into public Responses stream normalization.
- Preserve an upstream model when supplied; use request/observed model only for a missing model in public failure snapshots.
- Keep the original failure code, ordering, accounting and native stream behavior intact. Do not retry or turn a failure into success.

## Capabilities

### Modified Capabilities
- `responses-api-compat`: valid synthetic failure lifecycle for public Responses streaming clients.

## Impact

The public account-backed and model-source Responses streams, plus their regression tests. No configuration, database, model-selection, retry or WebSocket ownership changes.
