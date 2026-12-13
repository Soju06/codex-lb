## Why

Codex carries reasoning state between turns as `encrypted_content` on `reasoning` and `compaction` input items, and only the account that produced a ciphertext can decrypt it. When a conversation reaches an account that did not produce it (for example after a client-side gateway moves the session from another provider or pool to codex-lb), upstream rejects every request with `invalid_encrypted_content`. The client re-sends the same history on each turn, so the HTTP bridge forwards the same failure forever and the user has to start a new conversation.

## What Changes

- The HTTP bridge records SHA-256 digests of reasoning/compaction ciphertext in a request upstream rejected as `invalid_encrypted_content`, in a process-local, TTL- and size-bounded set.
- If that request has produced no client-visible output, has no other pending request on the session and has not been replayed, the bridge drops those items and replays it once through the existing pre-created retry path.
- Every later HTTP bridge send drops input items whose ciphertext is in the set, so the next turns of the same conversation succeed without another rejection.
- Other errors, requests without ciphertext, requests with visible output and already-replayed requests forward the upstream error unchanged.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `responses-api-compat`: recover HTTP bridge requests from `invalid_encrypted_content` rejections.

## Impact

HTTP bridge send and upstream terminal-event paths, one helper module, integration and unit tests, and OpenSpec. No settings, schema, dependency or dashboard changes. Direct WebSocket and forced-HTTP transports are unchanged.
