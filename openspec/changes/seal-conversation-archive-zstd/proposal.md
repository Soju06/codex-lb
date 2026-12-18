## Why

The archive writer appends each batch to the hourly file as its own gzip member, so repeated conversation context across requests is never deduplicated. On a 572 MiB (raw) hourly file gzip -6 gives 301 MiB, while zstd level 9 with a 128 MiB window gives about 34 MiB (24 MiB with a 2 GiB window), with an identical SHA-256 of the decompressed content. A month of traffic at that ratio costs hundreds of gigabytes more than it needs to.

## What changes

- Once an hourly `.jsonl.gz` file is closed (older hour, untouched for 5 minutes), a background thread re-encodes it to `.jsonl.zst` (zstd level 9, 128 MiB window), verifies the decompressed SHA-256 against the expected content, and only then removes the gzip file. The expected content is the gzip content, or the existing `.jsonl.zst` content followed by the gzip content when an existing `.jsonl.zst` for that hour is not a prefix of the gzip (late appends after sealing).
- Corrupt gzip files, a gzip file that changes while it is re-encoded, and verification mismatches leave the gzip file untouched.
- The conversation archive reader serves `.jsonl.zst` next to `.jsonl.gz` and legacy `.jsonl`.
- Automatic sealing is disabled until an operator creates `.enable-zstd-sealing` inside the archive directory. Create it only after every writer sharing the directory runs a version that honors the append lock. Before rolling back any writer, resolve any interrupted publication, remove the marker, and let in-flight sealing finish before starting the old writer.
- Because a pre-zstd reader neither discovers `.jsonl.zst` nor accepts it by filename, keep a zstd-capable reader serving the archive during rollback, or before starting a gzip-only reader restore and verify `.jsonl.gz` copies for every `.jsonl.zst` hour:
  1. Stop writers, remove `.enable-zstd-sealing`, wait for in-flight sealing to finish, and resolve any `.jsonl.gz.published` markers first so already-incorporated gzip records are not merged again.
  2. For each `.jsonl.zst` without a `.jsonl.gz` sibling, re-encode its decompressed stream into a temporary `.jsonl.gz`, verify the decompressed SHA-256 matches the `.jsonl.zst` stream, atomically move it into `<hour>.jsonl.gz`, and remove `<hour>.jsonl.zst`.
  3. For each `.jsonl.zst` that also has a `.jsonl.gz` sibling (from an interrupted switch or late appends): if `.jsonl.zst` is a prefix of `.jsonl.gz`, verify `<hour>.jsonl.gz` and remove `<hour>.jsonl.zst`; otherwise combine decompressed `<hour>.jsonl.zst` followed by any unmerged `<hour>.jsonl.gz` suffix (skipping any prefix already covered by `.published`) into a verified replacement `<hour>.jsonl.gz`, atomically replace `<hour>.jsonl.gz`, and remove `<hour>.jsonl.zst` and `.published`.

## Scope

`app/core/conversation_archive.py`, `app/modules/conversation_archive/service.py`, and the owning observability requirement. No new setting (the settings surface is ratcheted): the re-encode is lossless and verified, and `zstandard` is already a dependency.
