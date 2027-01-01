## MODIFIED Requirements

### Requirement: Multi-replica deployments require shared PostgreSQL coordination

Running more than one application replica SHALL require: a shared PostgreSQL database through which all cross-replica coordination flows (`scheduler_leader` lease, `bridge_ring_members`, `http_bridge_sessions`, `cache_invalidation`, `sticky_sessions`, `runtime_sentinels`); leader election enabled (`CODEX_LB_LEADER_ELECTION_ENABLED`, which defaults to `true`) so singleton schedulers run on exactly one replica; a unique instance id and a reachable replica-specific advertise URL per replica for bridge owner forwarding; and identical encryption key material configured on every replica via `CODEX_LB_ENCRYPTION_KEY` or a shared `CODEX_LB_ENCRYPTION_KEY_FILE`. Explicitly setting `CODEX_LB_LEADER_ELECTION_ENABLED=false` is the single-instance escape hatch that makes every replica treat itself as leader and MUST NOT be used with more than one replica.

#### Scenario: Supported two-replica topology

- **GIVEN** two replicas configured with the same PostgreSQL `CODEX_LB_DATABASE_URL`
- **AND** `CODEX_LB_LEADER_ELECTION_ENABLED` at its default (`true`) on both replicas
- **AND** each replica has a unique bridge instance id with a reachable replica-specific advertise URL
- **AND** both replicas share the same encryption key via `CODEX_LB_ENCRYPTION_KEY` or a shared encryption key file
- **WHEN** both replicas start
- **THEN** exactly one replica acquires the scheduler leader lease and runs singleton schedulers
- **AND** hard-continuity bridge requests landing on the non-owner replica are forwarded to the owner

#### Scenario: Leader election left at its default preserves the singleton guarantee

- **GIVEN** two replicas sharing one PostgreSQL database
- **AND** `CODEX_LB_LEADER_ELECTION_ENABLED` is left at its default (enabled)
- **WHEN** both replicas start
- **THEN** exactly one replica acquires the lease and runs singleton schedulers
- **AND** the operator observes no duplicate upstream polling (usage refresh, automations, retention)
- **AND** explicitly setting `CODEX_LB_LEADER_ELECTION_ENABLED=false` is the single-instance escape hatch that makes every replica treat itself as leader and run singleton schedulers N-fold

## ADDED Requirements

### Requirement: Environment encryption key takes precedence without filesystem side effects

Operators MAY set `CODEX_LB_ENCRYPTION_KEY` (T0 bootstrap `SecretStr`) to raw Fernet key material for stateless replicas. The effective key SHALL resolve as: explicit Python `key` argument > `CODEX_LB_ENCRYPTION_KEY` > `CODEX_LB_ENCRYPTION_KEY_FILE` (or `<data_dir>/encryption.key`). When the environment key is set, token encryption, bridge payload HMAC signing and the `encryption_key_fingerprint` SHALL use it without creating, reading or `chmod`-ing any key file.

#### Scenario: Env key overrides key file and skips filesystem operations

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is set to a valid Fernet key
- **AND** `CODEX_LB_ENCRYPTION_KEY_FILE` points to a non-existent path under a read-only or missing directory
- **WHEN** `get_or_create_key()`, `TokenEncryptor()`, or `compute_encryption_key_fingerprint()` runs
- **THEN** the environment key is used without creating directories, creating the key file, or calling `chmod`

#### Scenario: Unset env key preserves file-based behavior

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is unset
- **WHEN** `get_or_create_key()` runs
- **THEN** the key is loaded from or auto-generated at `CODEX_LB_ENCRYPTION_KEY_FILE` with `0o600` permissions as before

### Requirement: Environment encryption key is validated at settings load

Surrounding whitespace in `CODEX_LB_ENCRYPTION_KEY` SHALL be stripped before use, so the same key yields the same fingerprint as a key file. An empty, whitespace-only or invalid Fernet value SHALL fail settings validation immediately, without falling back to a key file and without including the raw value in the error.

#### Scenario: Invalid env key fails fast at settings load

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is empty, whitespace-only, or not a valid Fernet key
- **WHEN** `Settings` is instantiated
- **THEN** validation fails immediately without falling back to `CODEX_LB_ENCRYPTION_KEY_FILE`
- **AND** the raw key material is not included in the error message

#### Scenario: Surrounding whitespace is stripped

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is a valid Fernet key followed by a newline
- **WHEN** the encryption key fingerprint is computed
- **THEN** it equals the fingerprint of the same key read from a key file without a newline
