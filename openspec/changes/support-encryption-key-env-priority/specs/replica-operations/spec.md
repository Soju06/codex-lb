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

Operators MAY configure `CODEX_LB_ENCRYPTION_KEY` (T0 bootstrap `SecretStr`) with raw Fernet key material for stateless replicas. Effective encryption key resolution SHALL follow the precedence: explicit Python `key` argument > `CODEX_LB_ENCRYPTION_KEY` > `CODEX_LB_ENCRYPTION_KEY_FILE` (or `<data_dir>/encryption.key`). When `CODEX_LB_ENCRYPTION_KEY` is set, empty, whitespace-only, or invalid Fernet values SHALL fail fast at settings load without falling back to a key file and without echoing the raw value in validation errors; valid values SHALL be used for token encryption, bridge payload HMAC signing, and `encryption_key_fingerprint` computation without creating, reading, or `chmod`-ing any key file.

#### Scenario: Env key overrides key file and skips filesystem operations

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is set to a valid Fernet key
- **AND** `CODEX_LB_ENCRYPTION_KEY_FILE` points to a non-existent path under a read-only or missing directory
- **WHEN** `get_or_create_key()`, `TokenEncryptor()`, or `compute_encryption_key_fingerprint()` runs
- **THEN** the environment key is used without creating directories, creating the key file, or calling `chmod`

#### Scenario: Invalid env key fails fast at settings load

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is empty, whitespace-only, or not a valid Fernet key
- **WHEN** `Settings` is instantiated
- **THEN** validation fails immediately without falling back to `CODEX_LB_ENCRYPTION_KEY_FILE`
- **AND** the raw key material is not included in the error message

#### Scenario: Unset env key preserves file-based behavior

- **GIVEN** `CODEX_LB_ENCRYPTION_KEY` is unset
- **WHEN** `get_or_create_key()` runs
- **THEN** the key is loaded from or auto-generated at `CODEX_LB_ENCRYPTION_KEY_FILE` with `0o600` permissions as before
