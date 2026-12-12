# runtime-portability Specification

## Purpose

Define runtime portability contracts so resilience features degrade safely across supported operating systems.

## Requirements

### Requirement: Memory monitor startup remains portable across supported platforms

The resilience memory monitor MUST NOT prevent application startup on platforms where Unix-specific standard-library modules are unavailable. The system MUST resolve RSS measurement through a platform-appropriate provider when one exists, and MUST fall back to treating memory pressure telemetry as unavailable instead of crashing when no provider is available.

#### Scenario: Windows startup does not import Unix-only resource module

- **WHEN** the application starts on Windows
- **AND** the Python runtime does not provide the Unix-only `resource` module
- **THEN** the memory monitor imports successfully
- **AND** application startup continues without `ModuleNotFoundError`

#### Scenario: RSS provider unavailable does not crash request handling

- **WHEN** the memory monitor cannot resolve RSS from `psutil`, a platform API, or `resource`
- **THEN** RSS lookup returns an unavailable result without raising to callers
- **AND** memory warning and rejection checks do not crash request handling

### Requirement: Codex session provider retag CLI

The `codex-lb` CLI SHALL provide a `codex-sessions retag` subcommand that rewrites local Codex session metadata from one supported model provider tag to another supported model provider tag. The command MUST support `openai` and `codex-lb` provider tags, MUST reject unknown providers, and MUST reject retag requests where `--from` and `--to` are the same provider.

#### Scenario: Dry run previews JSONL and SQLite changes without writing

- **WHEN** an operator runs `codex-lb codex-sessions retag --from openai --to codex-lb --dry-run`
- **THEN** the command scans JSONL session files under the selected Codex home
- **AND** it scans `state_*.sqlite` databases that contain a `threads.model_provider` column
- **AND** it reports the matching files and rows
- **AND** it does not create backups or mutate session metadata

#### Scenario: Confirmed retag updates both storage formats with backup

- **WHEN** an operator runs `codex-lb codex-sessions retag --from openai --to codex-lb --yes`
- **THEN** matched JSONL session provider tags are rewritten to `codex-lb`
- **AND** matched SQLite `threads.model_provider` rows are rewritten to `codex-lb`
- **AND** the command creates a backup under the selected Codex home before rewriting matched metadata
- **AND** the command reports a summary of scanned and updated JSONL files and SQLite rows

#### Scenario: Non-interactive writes require explicit confirmation

- **WHEN** the command is run in a non-interactive shell without `--dry-run` and without `--yes`
- **THEN** it refuses to write session metadata
- **AND** it exits with an error explaining that `--yes` is required

#### Scenario: Codex home resolves across host runtimes

- **WHEN** `--codex-home` is provided
- **THEN** the command uses that path as the Codex data directory
- **AND** otherwise it falls back to `CODEX_HOME`, `/codex-home` in containers, a discoverable WSL Windows profile Codex directory, or `~/.codex`

### Requirement: Server CLI validates the main listener port before startup

The `codex-lb` server CLI SHALL accept integer main-listener ports in the inclusive range `0..65535` when supplied through `--port` or `PORT`, and an explicit `--port` SHALL continue to take precedence over `PORT`. The CLI SHALL reject non-integer values and integers outside that range before loading Uvicorn, importing or starting the ASGI application, running its lifespan or migrations, or creating runtime data. A rejection MUST identify `--port/PORT`, state the supported range, and include the invalid value.

#### Scenario: Out-of-range command-line port is rejected before startup

- **WHEN** an operator supplies `--port` with an integer below `0` or above `65535`
- **THEN** the CLI exits with an error that identifies `--port/PORT`, the invalid value, and the supported range `0..65535`
- **AND** Uvicorn is not loaded
- **AND** the ASGI lifespan, migrations, and runtime data creation do not run

#### Scenario: Out-of-range environment port is rejected before startup

- **WHEN** `PORT` contains an integer below `0` or above `65535`
- **AND** no `--port` flag is supplied
- **THEN** the CLI exits with an error that identifies `--port/PORT`, the invalid value, and the supported range `0..65535`
- **AND** Uvicorn is not loaded
- **AND** the ASGI lifespan, migrations, and runtime data creation do not run

#### Scenario: Non-integer listener port is rejected before startup

- **WHEN** the selected `--port` or `PORT` value is not an integer
- **THEN** the CLI exits with an error that identifies `--port/PORT` and the invalid value
- **AND** Uvicorn is not loaded

#### Scenario: Inclusive listener-port boundaries are forwarded

- **WHEN** the selected `--port` or `PORT` value is `0` or `65535`
- **THEN** the CLI forwards the same integer to Uvicorn
- **AND** port `0` retains Uvicorn's ephemeral-listener behavior

#### Scenario: Command-line port retains precedence over the environment

- **WHEN** `PORT` contains any value
- **AND** the operator supplies an in-range `--port` value
- **THEN** the CLI validates and forwards the flag value
- **AND** the environment value does not replace it

### Requirement: Read-only targeted session mismatch preview

The CLI SHALL provide `codex-sessions metadata-mismatches --provider PROVIDER` with optional repeated `--session-id ID` and `--json`. It MUST accept only `openai` and `codex-lb`, compare session IDs in JSONL metadata under `sessions/` and `archived_sessions/` with `threads.id` and `threads.model_provider` in `state_*.sqlite`, and report sessions whose observed tags disagree. It MUST report unsupported observed tags without rewriting them. Preview MUST NOT create backups or change session files, database rows, or `config.toml`. Discovery MUST read at most 1 MiB per JSONL header and MUST NOT parse transcript bodies.

#### Scenario: Preview cannot open a mounted SQLite database

- **WHEN** a direct read reports that SQLite cannot open a state database
- **THEN** preview MAY use a temporary read-only copy outside Codex home if it can hold SQLite-compatible locks on a clean rollback-mode source with its sidecars visible
- **AND** preview MUST report the database path and fail if it cannot rule out a concurrent write or unincorporated journal state
- **AND** confirmed repair MAY read the same verified snapshot when only the selected JSONL tags need correction
- **AND** repair MUST stage required SQLite writes before changing session files
- **AND** on a Linux directory mount that rejects a direct SQLite write, repair MAY update the selected rows on a verified rollback-mode copy and atomically replace the original while holding exclusive filesystem access
- **AND** repair MUST refuse replacement if it cannot establish exclusive access, verify the original file identity, or rule out unincorporated journal state

#### Scenario: Preview a split provider tag

- **WHEN** a session has JSONL tag `openai` and SQLite tag `codex-lb` and the target is `codex-lb`
- **THEN** preview reports the session ID and both observed tags without changing files
- **AND** consistent unrelated sessions are absent from the mismatch list

### Requirement: Confirmed session-scoped metadata repair

The CLI SHALL provide `codex-sessions repair-metadata --provider PROVIDER --session-id ID --yes` with repeated session IDs and optional `--json`. Repair MUST require explicit `--yes`, reject missing IDs and unsupported observed tags before mutation, and modify only the selected sessions' provider fields. It MUST preserve transcript bytes, unrelated sessions and provider selection including `config.toml`. It MUST back up every planned JSONL file and SQLite database before any mutation, prefer hard-link JSONL backups with copy fallback, preserve exact pre-write JSONL bytes, and retain recoverable SQLite snapshots. It MUST abort when planned data changes, verify selected targets, and report failure with the backup location if a partial write occurs. JSON mode MUST emit one result on stdout and machine-readable phase progress on stderr during discovery, backup, rewrite, SQLite update and verification. Repair MUST NOT claim multi-file transactionality.

#### Scenario: Repair only the selected session

- **WHEN** a confirmed repair selects one inconsistent session
- **THEN** all its supported observed tags equal the target after verification
- **AND** exact pre-write backup evidence exists
- **AND** unrelated sessions and configuration remain unchanged

#### Scenario: Refuse unsafe inputs before writing

- **WHEN** confirmation is absent, a selected ID is missing, an observed tag is unsupported, or a planned file changes before writing
- **THEN** repair exits unsuccessfully without overwriting the unsafe target

#### Scenario: Preserve recovery evidence on partial failure

- **WHEN** a storage write or verification fails after backup
- **THEN** repair exits unsuccessfully and identifies the retained backup location
- **AND** it does not report successful repair

### Requirement: Bounded whole-home retag plan

Discovery MUST read at most 64 KiB per session and group SQLite provider counts once per eligible database. It MUST plan every consecutive leading provider record, including forked headers. If the metadata boundary cannot be established, retag MUST fail before writing. Dry runs MUST reuse counts. Writes MUST back up, atomically replace JSONL files, and verify only planned targets. Transcript bytes, configuration, unrelated sessions and WAL-aware backups MUST be preserved.

#### Scenario: Large transcript dry run

- **WHEN** retag previews a home containing supported leading metadata followed by large transcripts
- **THEN** discovery reads at most 64 KiB from each JSONL file and one grouped count query from each eligible state database
- **AND** discovery uses the existing `sessions` directory scope
- **AND** the summary reports matching files and rows without a second scan or backup

#### Scenario: Forked or resumed session with multiple headers

- **GIVEN** a session starts with multiple provider-bearing headers
- **WHEN** retag plans and applies that session
- **THEN** all leading source-provider headers are replaced and the opaque tail is unchanged
- **AND** an incomplete metadata prefix aborts discovery before backup or mutation

#### Scenario: Confirmed planned mutation

- **WHEN** an operator stops Codex and confirms retag
- **THEN** the command creates recoverable JSONL and SQLite backups before writing
- **AND** JSONL backups prefer hard links with a copy fallback
- **AND** only planned metadata is rewritten and verified
- **AND** transcript bytes, configuration and unrelated sessions remain unchanged

### Requirement: Whole-home retag structured progress

With `--progress-json`, retag MUST emit JSONL phase progress on stderr and keep the summary on stdout. After each phase begins or an item finishes, progress MUST report completed items and a total when known. Completion MUST use the planned target count. A closed reader MUST disable progress without interrupting writes. Failure after backup MUST report the retained path, using stdout if stderr closed, and MUST NOT report completion or automatic rollback.

#### Scenario: Supervised retag

- **WHEN** an operator runs retag with `--progress-json`
- **THEN** stderr contains machine-readable phase progress without transcript contents
- **AND** stdout retains the existing summary

#### Scenario: Write failure after backup

- **WHEN** a planned write fails after backups exist
- **THEN** the command fails and reports the backup path for recovery
- **AND** the diagnostic remains visible on stdout if the progress pipe closed

#### Scenario: Progress reader closes

- **WHEN** the structured-progress reader closes during a confirmed retag
- **THEN** retag completes its planned writes and verification, preserves backups and prints its stdout summary
- **AND** no further progress writes are attempted
