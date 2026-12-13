## 1. Implementation

- [x] 1.1 Add the rejected-ciphertext helper with bounded, TTL-based digest storage.
- [x] 1.2 Strip recorded ciphertext at the HTTP bridge send choke point.
- [x] 1.3 Record and replay once on `invalid_encrypted_content` before pre-created retry classification.

## 2. Verification

- [x] 2.1 Integration tests on `/v1/responses` through the HTTP bridge: `error` and `response.failed` rejections replay once on the same account; known ciphertext is stripped before the first send; no-ciphertext, repeated-rejection and unrelated errors are forwarded unchanged.
- [x] 2.2 Unit tests for detection, stripping, expiry and eviction.
- [x] 2.3 Run lint, type check, focused and HTTP bridge suites, and strict OpenSpec validation.
- [ ] 2.4 Sync the requirement into `responses-api-compat` and archive after review.
