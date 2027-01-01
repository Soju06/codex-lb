# Support `CODEX_LB_ENCRYPTION_KEY` for stateless replicas

## Why

Multi-replica and Kubernetes deployments must share the same Fernet encryption key material so tokens, dashboard cookies, and bridge HMAC signatures remain consistent across replicas. Previously, `CODEX_LB_ENCRYPTION_KEY_FILE` was the only supported source, forcing shared filesystem state even when operators inject secrets via environment variables or secret managers, and risking divergent auto-generated keys on misconfigured or ephemeral disks.

## What Changes

- **T0 `Settings.encryption_key` (`CODEX_LB_ENCRYPTION_KEY`)**: Optional `SecretStr` field validated fail-fast as a Fernet key at settings load (rejecting empty, whitespace-only, or invalid values without echoing the secret).
- **Precedence in `app/core/crypto.py`**: `explicit key arg > CODEX_LB_ENCRYPTION_KEY > CODEX_LB_ENCRYPTION_KEY_FILE / default data-dir key file`. When `CODEX_LB_ENCRYPTION_KEY` is set, `get_or_create_key` and `TokenEncryptor` skip all filesystem operations (`mkdir`, read, write, `chmod`) so read-only filesystems work.
- **Fingerprint & bridge signing parity**: `compute_encryption_key_fingerprint` and `_sign_bridge_payload` already delegate to `get_or_create_key`, so cross-replica sentinel verification and bridge HMAC signing automatically use the env key.
- **Docs & budgets**: Update `.env.example`, `docs/configuration.md`, `docs/deployment/kubernetes.md`, `docs/getting-started.md`, `docs/reference/settings.md`, and `.github/simplicity-budgets.toml` (`settings_fields` `99 -> 100`).

## Non-goals

- Supporting multiple active rotation keys simultaneously (single active key with existing `runtime_sentinels` rotation workflow).
- Changing default behavior when `CODEX_LB_ENCRYPTION_KEY` is unset.
