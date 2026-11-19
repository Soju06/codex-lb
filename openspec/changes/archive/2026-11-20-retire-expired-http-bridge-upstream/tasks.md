## 1. Regression tests

- [x] 1.1 Reproduce matched and unmatched HTTP bridge expiration with fake sockets, and verify a later image uses the replacement without replay.
- [x] 1.2 Exercise expiration racing an admitted send and verify no frame reaches the expired socket.

## 2. Implementation and validation

- [x] 2.1 Fence only the exact upstream terminal, preserve the matched terminal, and reuse the existing retirement path for peers and resources.
- [x] 2.2 Run focused bridge regressions and strict OpenSpec change validation.
