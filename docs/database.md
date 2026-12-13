# Database

SQLite is the default database backend and needs no configuration. PostgreSQL is optional via `CODEX_LB_DATABASE_URL` (for example `postgresql+asyncpg://codex_lb:codex_lb@127.0.0.1:5432/codex_lb`).

## Data paths

| Environment | Path |
|-------------|------|
| Local / uvx | `~/.codex-lb/` |
| Docker | `/var/lib/codex-lb/` |

Backup this directory to preserve your data (database, encryption key, archives).

## Reclaiming SQLite file space

Retention deletes make SQLite pages reusable but do not necessarily shrink the
database file. Dry-run requires a checkpointed database with no pending WAL
data. For a reliable result, stop every codex-lb replica first, then inspect
the potential saving:

```bash
codex-lb-db compact --dry-run
```

To compact, stop every codex-lb replica that uses the database and maintain
exclusive control of the database directory until compaction finishes. Prevent
other processes from renaming or replacing the database entry during that
time. Then run:

```bash
codex-lb-db compact --execute --confirm-stopped
```

The command builds and verifies a same-directory replacement while preserving
the original at the reported `pre-compact` backup path. The live database path
is atomically replaced only after that backup link is durable. Keep the backup until
codex-lb starts successfully and `codex-lb-db check` passes. The command is
SQLite-file only; use PostgreSQL-native maintenance for PostgreSQL deployments.

If post-compaction validation fails, stop every replica again, move the current
database aside, then restore the reported backup and any preserved sidecars:

```bash
db=/var/lib/codex-lb/store.db
backup=/var/lib/codex-lb/store.pre-compact-YYYYMMDDTHHMMSSZ.db
failed="${db}.failed-$(date -u +%Y%m%dT%H%M%SZ)"

mv "$db" "$failed"
for suffix in -wal -shm -journal; do
  if [ -e "${db}${suffix}" ] || [ -L "${db}${suffix}" ]; then
    mv "${db}${suffix}" "${failed}${suffix}"
  fi
done

mv "$backup" "$db"
for suffix in -wal -shm -journal; do
  if [ -e "${backup}${suffix}" ] || [ -L "${backup}${suffix}" ]; then
    mv "${backup}${suffix}" "${db}${suffix}"
  fi
done
```

Compaction and `python -m app.db.recover --replace` share the
`store.db.compact.lock` marker. An interrupted operation can leave it behind.
Use the recorded PID as a clue and verify that all replicas are stopped and no
SQLite maintenance is active. Only then remove the marker manually and retry.

Safe compaction execution is currently unavailable on Windows because the tool
cannot provide the required directory-entry durability guarantee there.

## PostgreSQL via Docker Compose

The Docker Compose `postgres` profile uses the Postgres 18 image and mounts the named data volume at
`/var/lib/postgresql`, the parent of the image's versioned `PGDATA` directory. The `postgres` and
`postgres-upgrade` profiles live in the root
[`docker-compose.yml`](https://github.com/Soju06/codex-lb/blob/main/docker-compose.yml)
(`docker-compose.prod.yml` only defines the `server` service, for external PostgreSQL).

## PostgreSQL 19 Compose volume recovery

If Compose detects `19/docker/PG_VERSION`, it stops before PostgreSQL 18 can open an older cluster or initialize an
empty one. The presence of an `18/docker` cluster does not establish which cluster contains the latest writes.

1. Stop all writers to the database and preserve a full backup of the named volume, including both cluster directories.
2. Use a PostgreSQL 19 image on an isolated copy of the volume to inspect the 19 cluster and export any data you need.
   Do not run the PostgreSQL 18 upgrade helper against this volume.
3. Recover into a separate volume. If a verified PostgreSQL 18 backup contains all required data, restore it. If
   PostgreSQL 19 has required writes, plan a logical export and restore into a fresh PostgreSQL 18 cluster and verify
   schema, data and application compatibility before switching. PostgreSQL does not support an in-place major downgrade.
4. Keep the original volume until you have verified the recovered database, including the expected accounts and API keys.

*Spec: [deployment-installation](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/deployment-installation)*

## Upgrading Postgres 16 → 18

Existing Postgres 16 compose volumes must be upgraded before the Postgres 18 container starts:

```bash
docker compose --profile postgres stop postgres
docker run --rm -v codex-lb-postgres-data:/var/lib/postgresql -v "$PWD:/backup" alpine \
  tar -C /var/lib/postgresql -czf /backup/codex-lb-postgres-data-before-pg18.tgz .
docker compose --profile postgres-upgrade run --rm postgres-upgrade
docker compose --profile postgres up -d postgres
```

The `postgres-upgrade` profile runs `pg_upgrade` in one-shot mode against the same named volume and exits after the
data directory has been upgraded to the Postgres 18 layout. Because that helper mounts and rewrites the operator's
database volume, Compose pins the helper image by digest; refresh and review the digest deliberately when changing the
helper image tag. Keep the backup until the application has started and `codex-lb-db check` succeeds against the
upgraded database.

The normal `postgres` service refuses to start when it detects the old root-level `PG_VERSION` file from a pre-18
Compose volume. If that guard fires, run the `postgres-upgrade` profile above before starting Postgres again.
It also refuses nested `/var/lib/postgresql/data` directories that still report a pre-18 major version, because those
layouts need an explicit pg_upgrade before the Postgres 18 container can safely open them.

## Recovering an image rollback with an unknown revision

If startup reports a revision unknown to the image, first deploy a matching or newer image. An older image cannot infer compatibility from the revision label.

Stamping changes migration metadata only. It does not undo schema changes, restore data or cancel database transactions. Even additive changes can break old readers or writes through new constraints and defaults.

Use a metadata-only stamp for an image rollback only after these checks:

1. Stop application writers and migration jobs. Confirm their database transactions have ended, including server-side queries from an interrupted deployment. Stopping a container alone is not proof.
2. Preserve a consistent, recoverable backup of the current database, its encryption key and required data files. Record the current image, database target and recorded revisions. Do not replace newer writes with an old backup.
3. On a disposable copy, verify that the rollback image can read and write the existing schema and data. Review every intervening schema and data migration, including incomplete backfills. If compatibility is unknown or incompatible, keep the matching image or plan a reviewed downgrade using the required migration scripts.
4. Select the exact revision expected by the rollback image. Use a build containing both the recorded and target revisions. The old build cannot stamp an unknown current revision; do not delete or purge migration metadata to bypass that error.
5. Only after those checks, run `python -m app.db.migrate stamp <revision>` in that migration-capable build, replacing `<revision>` with the verified target. Keep the same explicit database configuration. Do not use the newer build's `head`, which can name a different revision.
6. Keep traffic stopped. Run `python -m app.db.migrate current` and `python -m app.db.migrate check` from the rollback image against the same database. Confirm the recorded revision. If the physical schema retains newer objects, `check` exits nonzero with `schema_drift_detected`. Compare every diff with the rehearsal. Stop if any diff is unexpected or if compatibility remains uncertain.
7. If every difference is expected and was accepted during rehearsal, set `CODEX_LB_DATABASE_MIGRATIONS_FAIL_FAST=false` only on the rollback image and record the temporary override. It relaxes the startup guard for migration failures as well as drift. Verify that startup and the rehearsed reads and writes succeed before resuming traffic. Restore the default when a matching image is redeployed after verifying schema alignment. Use a reviewed physical downgrade if retaining the drift is unacceptable.

For example, a newer image may add a nullable column that the rollback image ignores. The column appears in the drift output even when reads and writes pass. A removed column or an unfinished backfill required by the older release rules out a metadata-only rollback.

---

## Advisory migration measurements

Developers can measure selected Alembic revisions with deterministic synthetic accounts and request logs on an empty, owned PostgreSQL database. The explicitly invoked benchmark produces JSON and Markdown reports; durations do not determine pass or fail. Follow the [benchmark guide](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/migration-benchmark/context.md) for target isolation, fixture parameters and transaction limits.

*Specs: [database-backends](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/database-backends) · [database-migrations](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/database-migrations) · [migration-benchmark](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/migration-benchmark)*
