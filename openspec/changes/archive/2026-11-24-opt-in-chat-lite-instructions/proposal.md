## Why

Models that support Responses Lite may leave top-level instructions uncached even on a warm prefix. Chat clients cannot currently request the Lite instruction placement without changing protocols.

## What Changes

- Add per-request opt-in for converting compatible subscription Chat requests to Responses Lite.
- Keep default Chat behavior and all external model-source requests unchanged.

## Capabilities

### Modified Capabilities
- `chat-completions-compat`: optional instruction-preserving upstream encoding.

## Impact

Chat request conversion and subscription dispatch only; no client response, credentials, schema, or persistence change.
