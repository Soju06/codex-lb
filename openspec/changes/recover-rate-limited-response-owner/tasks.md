## 1. Reproduce

- [x] Inspect the owner selector, durable replay proof, relevant capabilities, and existing public-path coverage at base `a9f1996b`.
- [x] Describe the portable-tool projection in the OpenSpec change.
- [x] Reproduce the upstream quota failure and rejected full resend through the public HTTP bridge routes.

## 2. Recover

- [x] Project only the encrypted field on supported completed plaintext direct calls. Preserve durable prefix and output-pair checks.
- [x] Verify a single full replay on the selected replacement and continuation from its new response.
- [x] Verify protected history and selection failure paths remain closed.
- [x] Verify the existing `502` offers client recovery options only for a verified-prefix resend with nonportable state.

## 3. Verify

- [x] Validate native and `/v1` HTTP bridge coverage and forced HTTP. Run Ruff and `git diff --check`.
- [x] Validate direct WebSocket and replay-safety regressions. 703 tests passed with `PYTHONUTF8=1`.
- [x] Sync the stable spec and routing docs. Strict delta validation passed. Strict canonical validation matched all 154 pre-existing warnings at the base. Standard canonical validation passed.
- [x] Review the final diff and both checklists.

## 4. Review follow-up

- [x] Reproduce the generic 502 for a nonportable full resend when the model changes.
- [x] Keep recovery guidance after an owner-preserving model transition without changing routing.
- [x] Restore the original always-WebSocket regression and verify smart routing separately. All 16 targeted cases and all 84 selected bridge regressions passed.
- [x] Verify the relative routing documentation link and its requirement anchor.

## 5. PR review follow-up

- [x] Reproduce the replacement of the guided 502 by 404 on both local and owner-forward recovery paths, and the strict MkDocs link failure.
- [x] Keep the owner anchor for a verified nonportable full resend and confirm guided 502 on repeats while explicit delta retirement still returns 404.
- [x] Use the public source link for the routing guide and verify strict MkDocs, focused regressions, Ruff and OpenSpec. All 20 focused tests passed.
