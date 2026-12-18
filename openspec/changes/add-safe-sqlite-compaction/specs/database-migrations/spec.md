## ADDED Requirements

### Requirement: SQLite compaction plans without mutation

The owned database CLI MUST provide a dry-run compaction mode for file-backed
SQLite that reports the source path and size, page size/count, freelist pages
and reclaimable bytes, autovacuum mode, and conservative free-space
requirement. Dry-run MUST use an immutable read-only connection and MUST NOT
run `VACUUM`, create a backup or temporary database, checkpoint WAL, or modify
the source.

#### Scenario: Dry-run reports reclaimable storage

- **GIVEN** a file-backed SQLite database with freelist pages
- **WHEN** the operator runs compaction dry-run
- **THEN** the CLI reports page and byte estimates, including the source size
  from the verified snapshot
- **AND** the source and its sidecars remain unchanged

#### Scenario: Dry-run cannot include pending sidecar state

- **WHEN** inspection finds a non-empty WAL, or a rollback journal with a
  non-zero hot-journal header whose committed state requires recovery or
  sidecar mutation
- **THEN** dry-run fails before reporting a plan

#### Scenario: Dry-run snapshot changes

- **WHEN** the database or either sidecar changes during inspection
- **THEN** dry-run fails before reporting a plan

### Requirement: SQLite compaction assumes exclusive directory control

Executing compaction MUST require explicit acknowledgement that all application
replicas are stopped. The operator MUST hold exclusive control of the database
directory for the whole operation. Defending against concurrent third-party
renames or replacements of the source directory entry is out of scope.

#### Scenario: Operator has not confirmed the stopped service

- **WHEN** the operator requests compaction execution without confirming the
  stopped service
- **THEN** execution is rejected

### Requirement: SQLite compaction verifies before replacement

Compaction MUST reject another compaction, a busy WAL checkpoint, free disk
below two checkpointed logical source-file sizes plus the fixed reserve,
failed source or output integrity, a schema identity mismatch, or an observed
external write before replacing the source.

#### Scenario: Unsafe precondition leaves source untouched

- **WHEN** a verification prerequisite fails
- **THEN** compaction fails before source replacement
- **AND** the source path still identifies the original database

### Requirement: Compaction builds a private verified output

Compaction MUST create and verify its output inside an atomically allocated
owner-only directory in the source directory. The entire `VACUUM INTO`
creation window MUST run under a restrictive `077` umask. The temporary copy
MUST remain owner-writable through all output mutations and receive the source
mode, uid, and gid before integrity verification and installation.

#### Scenario: Compaction prepares the output

- **WHEN** compaction builds the output
- **THEN** the temporary copy uses incremental autovacuum
- **AND** before the output-only `VACUUM`, compaction rechecks free space for
  pointer-map expansion and validates the writable filesystem SQLite uses for
  temporary files
- **AND** when output and temporary files share a filesystem, the check
  combines their simultaneous allocations

### Requirement: Compaction locks both databases during installation

Compaction MUST acquire an exclusive SQLite write lock before final source
validation and hold it through sidecar handling and replacement. It MUST hold an
exclusive replacement-inode lock through file and directory durability checks
and close all other SQLite connections before replacement.

#### Scenario: Durability checks run with the corresponding lock held

- **WHEN** compaction checks source or replacement durability
- **THEN** the lock-owning connections and lock-safe fsync descriptors opened
  before their respective locks MAY remain open through those checks

### Requirement: Compaction installs with a durable rollback backup

Compaction MUST abort installation when it detects an unexpected source identity.
It MUST reserve a unique timestamped backup only when the main and sidecar
paths are unused. It MUST durably link the original before atomically
replacing the live path without an absence window, fsync the replacement and
directory, and reject platforms that cannot enforce directory-entry durability.

#### Scenario: Verified compaction preserves data and rollback source

- **GIVEN** the application is stopped and the SQLite database is healthy
- **WHEN** the operator confirms and executes compaction
- **THEN** every committed row and Alembic revision remains present
- **AND** the replacement passes quick integrity checking
- **AND** the replacement uses incremental autovacuum
- **AND** the original database remains at the reported backup path

### Requirement: Compaction releases maintenance handles on failure

Compaction MUST release all maintenance locks and descriptors even if temporary
cleanup or rollback raises. It MUST restore the original database and sidecars
if installation is interrupted.

#### Scenario: Cleanup failure releases installed database

- **WHEN** temporary cleanup raises after a successful installation
- **THEN** the error propagates and all maintenance handles are released
- **AND** the installed database remains readable and writable

#### Scenario: Replacement failure restores the original

- **GIVEN** a verified temporary database and preserved original backup
- **WHEN** moving the temporary database into the source path fails
- **THEN** the tool restores the original source before returning failure

#### Scenario: Interrupted replacement restores sidecars

- **GIVEN** one or more stopped-instance sidecars were moved beside the backup
- **WHEN** replacement is interrupted
- **THEN** the original source and sidecars are restored before the interruption propagates

### Requirement: Replacement recovery shares the maintenance lock

Replacement recovery MUST acquire the shared maintenance lock before
integrity checking or export and hold it through replacement. Contention MUST
NOT create recovery output. A lock error MUST report the marker path and any
recorded PID and give instructions for manual removal after confirming all
replicas are stopped and no SQLite maintenance is active.

#### Scenario: Replacement recovery fails before accessing a locked source

- **GIVEN** compaction holds the source maintenance lock
- **WHEN** replacement recovery starts
- **THEN** recovery rejects the request before integrity checking or export
- **AND** no recovery output is created

### Requirement: Compaction preserves stopped-instance sidecars

After a successful zero-busy WAL checkpoint, compaction MUST reject a non-empty
WAL and MUST preserve any remaining WAL or SHM sidecar under backup-derived
names during replacement. It MUST NOT silently delete sidecar files.

#### Scenario: Non-empty WAL blocks replacement

- **GIVEN** WAL still contains bytes after the checkpoint
- **WHEN** compaction executes
- **THEN** replacement is rejected and the source remains untouched
