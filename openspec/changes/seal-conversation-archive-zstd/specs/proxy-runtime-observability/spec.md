## ADDED Requirements

### Requirement: Closed conversation archive hours are re-encoded as zstd

The archive writer MUST re-encode closed hourly `.jsonl.gz` files as `.jsonl.zst` in the background only when the archive directory contains an operator-created `.enable-zstd-sealing` file. An hour is closed when the writer targets a later hour and the file has been idle for at least five minutes. The sealer MUST use unique staging and at most two compression worker threads. Processes sharing an archive directory MUST serialize sealing with a file lock.

#### Scenario: closed hour is sealed

- **GIVEN** `2026-04-29T10.jsonl.gz` exists and the writer is appending to `2026-04-29T11.jsonl.gz`
- **AND** the operator has enabled sealing after upgrading all writers sharing the directory
- **WHEN** the file has been idle for five minutes
- **THEN** `2026-04-29T10.jsonl.zst` exists with identical decompressed content
- **AND** `2026-04-29T10.jsonl.gz` no longer exists

#### Scenario: rolling upgrade leaves gzip in place

- **GIVEN** writers sharing the archive directory have not all been upgraded and `.enable-zstd-sealing` is absent
- **WHEN** a writer starts appending to a later hour
- **THEN** no background seal replaces or unlinks the old gzip file
- **AND** archive recording continues in gzip without requiring filesystem locks

#### Scenario: quiet-period file is retried

- **GIVEN** the gzip version observed under the append lock was modified less than five minutes ago
- **WHEN** the quiet period elapses without further writes
- **THEN** the sealer runs again and seals that hour

#### Scenario: disabling archiving stops pending sealing

- **WHEN** the effective archive setting is disabled before a queued retry or before the final archive switch
- **THEN** the retry does not publish a sealed replacement or remove the gzip file

#### Scenario: legacy daily gzip is not sealed

- **GIVEN** the directory contains an idle legacy daily `.jsonl.gz` file
- **WHEN** the writer scans for closed hours
- **THEN** the daily file remains readable under its original filename

#### Scenario: rollover is retried while another seal runs

- **WHEN** the first write of a later hour arrives during an existing sealing pass
- **THEN** the writer retries that rollover without waiting for another write

### Requirement: Archive sealing preserves original records

The final switch MUST exclude appends and MUST retain gzip if it changed during encoding, is unreadable, or fails verification. Before removing gzip, the sealer MUST verify the decompressed SHA-256 of the zstd output. Expected content is gzip alone if old zstd is absent or is a prefix of gzip; otherwise it is old zstd followed by gzip. A process exit during the switch MUST NOT lose records or cause them to be merged twice.

#### Scenario: verification failure keeps the original

- **WHEN** the re-encoded file does not match the gzip original
- **THEN** the gzip file is kept and the partial output is removed

#### Scenario: a repaired gzip is eligible again

- **GIVEN** an earlier sealing pass found an unreadable gzip file
- **WHEN** the gzip is replaced by a readable file that is eligible for sealing
- **THEN** the next pass considers it again

#### Scenario: the existing zstd is incomplete

- **GIVEN** the zstd file for a closed hour ends inside a frame
- **WHEN** the sealer checks the gzip and zstd files
- **THEN** both files are kept unchanged
- **AND** the next eligible scan reconsiders the hour after the zstd is repaired

#### Scenario: append during sealing keeps the original

- **WHEN** the gzip file changes between the start of re-encoding and the final switch
- **THEN** the gzip file and its new records are kept and the staging output is removed
- **AND** the sealer retries after the changed file becomes quiet, without waiting for another rollover

#### Scenario: a sealed gzip path is reused

- **GIVEN** the writer checked an earlier gzip file at that path before it was sealed
- **WHEN** an append encounters a recreated gzip file at that path
- **THEN** the writer checks that file version for corruption before appending

#### Scenario: a legacy peer appends during a rolling upgrade

- **GIVEN** a writer appends while sealing is disabled and a legacy peer starts a gzip member before the upgraded writer checks the resulting file size
- **WHEN** all writers finish upgrading and the operator enables sealing
- **THEN** suffix validation starts at a verified gzip member boundary

#### Scenario: a peer extends a checked gzip

- **GIVEN** sealing has been enabled after all writers honor the append lock and a writer checked the gzip through a complete member boundary
- **WHEN** another writer appends members to the same file
- **THEN** normal recovery checks validate only bytes appended since that boundary
- **AND** a corrupt suffix still triggers gzip recovery

#### Scenario: interrupted format switch

- **GIVEN** both `<hour>.jsonl.gz` and `<hour>.jsonl.zst` exist and the zstd content is a prefix of the gzip content
- **WHEN** the reader lists or searches archives
- **THEN** only the gzip file is read, so no record is returned twice
- **AND** the next sealing pass re-encodes the gzip over the zstd file and removes the gzip after verification

#### Scenario: late appends after sealing

- **GIVEN** a gzip file recreated for an hour that already has a `.jsonl.zst` with different content
- **THEN** the reader serves the zstd records before the late gzip records, in the same pagination order as after sealing
- **AND** the sealer appends the gzip content to the zstd file as another frame, verifies the combined content, and removes the gzip

#### Scenario: process exits before publication

- **WHEN** a sealer exits before publishing the verified zstd file
- **THEN** the gzip remains intact and another sealer can use its own staging file

#### Scenario: archive directory is shared across processes

- **GIVEN** multiple archive processes share a directory on a filesystem supporting file locks
- **WHEN** a process seals an hour
- **THEN** it uses a unique staging file and no more than two compression worker threads
- **AND** no other process seals in that directory until the first releases the sealer lock
- **AND** gzip appends cannot interleave with checking the source and publishing its replacement

### Requirement: Archive readers recognize both formats

The reader MUST accept `.jsonl.zst` wherever it accepts `.jsonl.gz` or legacy `.jsonl`. When a process exit leaves redundant gzip and zstd copies, archive listings MUST return the affected records once.

Reconciliation MUST use the gzip and zstd file versions opened for the lookup. Any append lock held for opening MUST be released before decompressing or comparing records.

#### Scenario: reader serves both formats

- **GIVEN** one hour stored as `.jsonl.zst` and another as `.jsonl.gz`
- **WHEN** an authenticated dashboard admin opens request details or lists archive records
- **THEN** records from both files are returned

#### Scenario: publication overlaps a lookup

- **GIVEN** a lookup selects the gzip file of a closed hour
- **WHEN** sealing publishes zstd before the reader opens the gzip file
- **THEN** the reader returns the hour's records once from its replacement

#### Scenario: process exits after late append publication

- **WHEN** a sealer exits after publishing a zstd file that incorporates late gzip appends but before removing the gzip
- **AND** another process reads or seals that hour, including across mounts with different device numbers
- **THEN** archive listings show the incorporated records once and subsequent writes or seals do not incorporate them again

### Requirement: Archived records remain accessible across sealing and mounts

The dashboard MUST resolve a previously returned hourly gzip filename to its zstd replacement if the gzip no longer exists. Reading mixed-format archives MUST NOT require write access to the archive directory. Opening a compressed archive MUST ignore siblings that are not regular files. An hourly gzip filename MUST use the same logical-hour record ordering before and after sealing, including when late gzip records coexist with an existing zstd file.

#### Scenario: pagination continues after sealing

- **GIVEN** a client received an hourly gzip filename before the hour was sealed
- **WHEN** it requests another page by that filename after sealing
- **THEN** the reader returns the requested page from the zstd replacement

#### Scenario: mixed formats on a read-only mount

- **GIVEN** an archive directory on a read-only mount contains gzip and zstd records
- **WHEN** the dashboard searches the archive by request ID
- **THEN** the reader returns matching records without opening files for writing
