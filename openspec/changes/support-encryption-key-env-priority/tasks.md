# Tasks

## 1. Settings & Crypto

- [x] 1.1 Add `encryption_key: SecretStr | None = None` to `Settings` (`app/core/config/settings.py`) with fail-fast Fernet validation that does not leak the secret in error messages.
- [x] 1.2 Register `"encryption_key": "T0"` in `app/core/config/tiers.py` and bump `[settings_fields].max` from `99` to `100` in `.github/simplicity-budgets.toml`.
- [x] 1.3 Update `get_or_create_key` and `TokenEncryptor` in `app/core/crypto.py` to enforce `explicit key arg > CODEX_LB_ENCRYPTION_KEY > CODEX_LB_ENCRYPTION_KEY_FILE` with zero filesystem side effects when `CODEX_LB_ENCRYPTION_KEY` is set.

## 2. Documentation & OpenSpec

- [x] 2.1 Update `.env.example`, `docs/configuration.md`, `docs/deployment/kubernetes.md`, `docs/getting-started.md`, and `docs/reference/settings.md`.
- [x] 2.2 Author OpenSpec delta under `openspec/changes/support-encryption-key-env-priority/`.

## 3. Verification

- [x] 3.1 Add unit tests (`tests/unit/test_encryption_key_env.py`) for precedence, fail-fast validation, secret redaction, read-only filesystem behavior, encrypt/decrypt, and bridge HMAC signing.
- [x] 3.2 Add integration tests (`tests/integration/test_replica_guardrails.py`) for `verify_encryption_key_fingerprint` with `CODEX_LB_ENCRYPTION_KEY`.
- [x] 3.3 Run `openspec validate`, `make lint`, unit tests, and integration guardrail tests.
