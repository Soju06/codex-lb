## ADDED Requirements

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
