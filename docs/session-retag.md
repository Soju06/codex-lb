# Whole-home session retag

This command changes provider tags in local Codex session metadata. Its contract
is defined in [runtime portability](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/runtime-portability).

Preview first:

```bash
codex-lb codex-sessions retag --from openai --to codex-lb \
  --codex-home /path/to/.codex --dry-run --progress-json
```

Stop Codex and Codex CLI before applying the same command with `--yes` instead of
`--dry-run`. Keep them stopped until verification finishes. The command leaves
`config.toml` and provider selection unchanged.

Discovery reads at most 64 KiB per JSONL file under `sessions/` and runs one
grouped provider-count query per eligible `state_*.sqlite` database. It recognizes
consecutive leading records with a string provider, including multiple
`session_meta` headers in a forked session. Transcript bytes stay opaque.
Malformed initial metadata and prefixes whose end cannot be established
within the byte limit fail before backup or mutation.
Files without recognized leading provider metadata do not become targets.
Archived sessions remain outside this command's existing scope.

Matched JSONL files are backed up with hard links, falling back to copies when
links are unavailable. Rewriting replaces the working file and preserves the
backup. SQLite backups use SQLite's snapshot API, including committed WAL data.
The existing SQLite copy-based write fallback is retained. Verification reads
only planned targets; unrelated files and databases are not rescanned.

`--progress-json` sends JSONL phase events to stderr while keeping the existing
human summary on stdout. Each event has `phase`, `completed`, and `total` fields.
The total is null until discovery enumerates the files. Phases are `discovery`,
`backup`, `rewrite`, `verification`, and `complete`. Counts refer to files and
databases, not bytes or rows. A phase emits a start event and per-item updates.
Completion reports the same planned target count as verification.
If the stderr reader closes, progress stops and later failure diagnostics use stdout.
A single large file copy or database operation can take time between events.
Dry runs omit write phases. Errors produce a nonzero exit and a diagnostic;
consumers must not interpret missing `complete` as success.

Backups live under `backups/provider-retag/` in the selected Codex home
(`~/.codex` by default, or the `--codex-home` directory passed to the command).
A failure after backup creation reports the retained path. Changes may be
partial across files and databases. There is no automatic rollback or
cross-file transaction. Keep the client stopped and use the retained originals
for recovery. Restoring a backup overwrites the matched session files,
`session_index.jsonl`, and `state_*.sqlite` databases with their pre-retag
contents, so any later changes are lost; with Codex stopped, copy the current
`sessions/` directory, `session_index.jsonl`, and each `state_*.sqlite`,
`state_*.sqlite-wal`, and `state_*.sqlite-shm` file that exists out of the
selected Codex home before restoring. After that copy completes, for each
`state_*.sqlite` database present in the backup directory, remove only its
`state_<name>.sqlite-wal` and `state_<name>.sqlite-shm` files from the
selected Codex home before copying that backup database into place so
unmatched databases keep their live WAL and SHM sidecars.
Hard links do not protect against another process writing the old inode in place.
