## 1. Implementation

- [x] 1.1 Snapshot `latest` columns inside `async with repo_factory() as repos:` in `_clear_revoked_routing_block_if_repaired`.
- [x] 1.2 CAS-upgrade unchanged `reauth_required` rows to `token_revoked`, mark routing unavailable, and invalidate `_selection_inputs_cache` only when the CAS wins.

## 2. Validation

- [x] 2.1 Add unit and integration regression tests for detached rows, CAS contention, and repaired credentials.
- [x] 2.2 Run `make lint`, `make typecheck`, `pytest`, and `openspec validate`.
