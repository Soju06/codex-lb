## ADDED Requirements

### Requirement: SQLite pre-migration backup rotation removes the oldest first

Rotation MUST order backups by timestamp and then by numeric sequence suffix, where a name without a suffix is the first of its second. It MUST NOT remove the backup it has just created, even when existing backups carry later timestamps, and a new backup MUST NOT take a sequence number at or below one already present for its second.

#### Scenario: Several backups in one second

- **GIVEN** more backups were created in one second than the retention limit allows
- **WHEN** rotation runs
- **THEN** the most recently created backups are kept
