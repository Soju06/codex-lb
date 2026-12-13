## 1. Forwarding

- [x] 1.1 Send the proxy's own thread selection key in `x-codex-bridge-affinity-key-b64` and keep every other key in `x-codex-bridge-affinity-key`.
- [x] 1.2 Decode the encoded header strictly on the owner and answer `bridge_forward_invalid` for every invalid form.

## 2. Verification

- [x] 2.1 Cover the origin-to-owner-route product path for anchored and unanchored thread forwards.
- [x] 2.2 Cover plain and `b64:` keys, foreign control-character keys, corrupt encodings and planted keys.
- [x] 2.3 Update the sticky-session-operations specification and validate the OpenSpec change.
