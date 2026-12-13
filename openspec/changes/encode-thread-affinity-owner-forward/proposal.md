# Change: encode-thread-affinity-owner-forward

## Why

Cross-replica owner forwarding of a Codex thread fails with
`bridge_forward_invalid` (#2655). The proxy's own thread selection key starts
with a line feed (the `\ncodex-lb-affinity-v1` namespace that keeps internal
keys unreachable by client headers). The origin validates every value that
becomes a bridge header and refuses that key before it posts, so a request for
a thread owned by another replica never reaches its owner.

## What Changes

- The origin carries the proxy's own thread selection key (affinity kind
  `thread_header`, exact `\ncodex-lb-affinity-v1:thread_header:` format) in a
  new header, `x-codex-bridge-affinity-key-b64`, as the padded URL-safe Base64
  of its UTF-8 bytes, and does not send `x-codex-bridge-affinity-key` for it.
- Every other affinity key is sent in `x-codex-bridge-affinity-key` exactly as
  before. Its text has no special meaning: a key that starts with `b64:` is an
  ordinary key. A key with an illegal control character that is not the
  proxy's thread key is still refused with `bridge_forward_invalid`.
- The owner decodes the new header strictly and verifies both forward
  signatures over the decoded key, which the signatures already cover. A
  corrupt or non-canonical value, a decoded value that is not a thread
  selection key, both affinity-key headers at once, or a key the signature
  does not cover is answered with 400 `bridge_forward_invalid`.

## Capabilities

### Modified Capabilities

- `sticky-session-operations`: "Owner forwarding rejects illegal reconstructed
  header metadata" gains the thread-key exception and the owner's decoding
  rules.

## Impact

`app/modules/proxy/http_bridge_forwarding.py` only. No setting, schema or
dependency change. Signatures and their fields are unchanged.
