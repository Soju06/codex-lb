from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from app.db.sqlite_utils import sqlite_connection


def _numbered_backups(source: Path) -> list[tuple[str, int, Path]]:
    backups = []
    for path in source.parent.glob(f"{source.stem}.pre-migrate-*{source.suffix}"):
        name = path.name[len(source.stem) : len(path.name) - len(source.suffix)]
        match = re.fullmatch(r"\.pre-migrate-(\d{8}T\d{6}Z)(?:-(\d+))?", name)
        if match and path.is_file():
            backups.append((match[1], int(match[2] or 0), path))
    # Plain name order would put "-1" before the first backup of that second.
    return sorted(backups)


def _next_backup_path(source: Path, timestamp: datetime) -> Path:
    stamp = timestamp.strftime("%Y%m%dT%H%M%SZ")
    # Never reuse a number that rotation freed: the new backup would sort as the oldest.
    sequence = 1 + max((number for second, number, _ in _numbered_backups(source) if second == stamp), default=-1)
    while True:
        suffix = f"-{sequence}" if sequence else ""
        candidate = source.with_name(f"{source.stem}.pre-migrate-{stamp}{suffix}{source.suffix}")
        if not os.path.lexists(candidate):
            return candidate
        sequence += 1


def list_sqlite_pre_migration_backups(source: Path) -> list[Path]:
    return [path for _, _, path in _numbered_backups(source)]


def _sqlite_backup(source: Path, backup_path: Path) -> None:
    source_mode = source.stat().st_mode
    with sqlite_connection(source) as source_conn:
        with sqlite_connection(backup_path) as backup_conn:
            source_conn.backup(backup_conn)
            backup_conn.execute("PRAGMA journal_mode=DELETE")
    backup_path.chmod(source_mode)


def create_sqlite_pre_migration_backup(
    source: Path,
    *,
    max_files: int,
    now: datetime | None = None,
) -> Path:
    if max_files < 1:
        raise ValueError("max_files must be >= 1")
    if not source.exists():
        raise FileNotFoundError(f"sqlite database not found: {source}")

    timestamp = now or datetime.now(timezone.utc)
    backup_path = _next_backup_path(source, timestamp)

    _sqlite_backup(source, backup_path)

    # Spare the new backup even if the clock stepped back and older ones carry later stamps.
    others = [path for path in list_sqlite_pre_migration_backups(source) if path != backup_path]
    for old_backup in others[: max(0, len(others) + 1 - max_files)]:
        old_backup.unlink()

    return backup_path
