## Purpose

Let a Codex thread forwarded between replicas keep its thread selection key.
The key starts with a line feed on purpose: HTTP forbids CR/LF in header
values and affinity parsing strips surrounding whitespace, so no client header
can reproduce the internal namespace. The same property kept the key from
travelling in the owner-forward headers (#2655).

## Decisions

- **A separate header, not an in-band prefix.** Encoding the key inside
  `x-codex-bridge-affinity-key` behind a marker such as `b64:` would give a
  meaning to text that clients can send: a client key that starts with `b64:`
  would be decoded by an upgraded owner and read differently by an owner on
  the previous version. A dedicated header leaves every existing key, and every
  owner's reading of it, unchanged.
- **Only the proxy's own thread keys are encoded.** The origin encodes a key
  only when its kind is `thread_header` and it matches the exact format
  `_CodexBackendIdentity.thread_selection_key` produces. Any other key with an
  illegal control character keeps failing closed, as the existing requirement
  says. The owner accepts the encoded header only when it decodes to such a
  key of kind `thread_header`.
- **Signatures cover the decoded key.** Both signatures were already computed
  over `original_affinity_key`; the origin signs the key itself and the owner
  verifies the key it decoded, so a planted or swapped encoded value fails the
  signature check.
- **Strict decoding.** The owner accepts only canonical padded URL-safe Base64
  (re-encoding the decoded bytes must give the same text) of valid UTF-8, and
  never strips the decoded value, so the leading line feed survives. Every
  invalid form is a 400 `bridge_forward_invalid` from
  `parse_forwarded_request`, never a 500.

## Rolling upgrades

An owner on the previous version does not read the new header. A thread
forward from an upgraded origin then carries no affinity key that owner can
verify, and it answers `bridge_forward_invalid`. That is the same outcome the
thread forward has today, where the origin refuses it before posting, so no
forward that works today stops working. Plain-key forwards are byte-for-byte
unchanged in both directions.

## Example

For `thread-id: thread-2655` without a process session, the thread key is
`"\ncodex-lb-affinity-v1:thread_header:thread_only:<sha256 hex>"`. The forward
carries:

```
x-codex-bridge-affinity-kind: thread_header
x-codex-bridge-affinity-key-b64: <urlsafe_b64encode(key.encode("utf-8"))>
```

and no `x-codex-bridge-affinity-key`. The owner hands the decoded key, with
its line feed, to the bridge session lookup.
