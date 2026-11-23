## 1. Gateway

- [x] Write route-level regressions: HTTP JSON, SSE, send exception, acknowledgement without output, partial output, and reserved upstream metadata.
- [x] Carry dispatch evidence and authorization to the Chat response without changing replay or settlement semantics.

## 2. DSH

- [x] Write a fake Chat server regression for the JSON and SSE paths, configured route, malformed and old-server responses.
- [x] Carry structured failure codes and enforce a one-retry route policy.
- [x] Verify two consecutive safe failures, cancellation, successful retry and preserved partial output with wire counts and durable retry evidence.

## 3. Verification

- [x] Run focused gateway and DSH checks plus keyless composed coverage, including ordinary clients and other providers.
- [x] Validate OpenSpec and record results before any archive or separate production rollout.

Focused evidence: 159 gateway route cases plus a separate acknowledgement-deadline case, 848 DSH package cases, and three exact gateway response replays through the real DSH Loader. Strict validation is scoped to this change. No production rollout or archive performed.
