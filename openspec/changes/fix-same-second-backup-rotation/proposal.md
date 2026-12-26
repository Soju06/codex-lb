## Why

A second pre-migration backup in the same second gets a `-1` suffix. Rotation sorts by file name, and `-1.db` sorts before `.db`, so the newer backup counts as the oldest. At the file limit, rotation deletes it, sometimes the one it just returned, and keeps the older copy. `-10` also sorts before `-2`.

## What Changes

Order backups by timestamp and then by numeric suffix, and never reuse a suffix that rotation freed. File names and the retention limit stay the same.

## Impact

SQLite pre-migration backups only.
