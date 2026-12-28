## Implementation

- [x] Retry the accept for typed peer-gone errors only.
- [x] Install it before the server binds its listener.
- [x] Cover retry, unrelated errors, a closed listener, cancellation, and a real
  Windows listener with aborted clients.
- [x] Run focused tests, lint, type checking, and strict OpenSpec validation.
