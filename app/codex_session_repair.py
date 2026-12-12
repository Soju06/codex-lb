"""Apply one fresh, session-scoped metadata plan with retained recovery evidence."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp

from app import codex_session_sqlite
from app.codex_session_metadata import (
    SUPPORTED_PROVIDERS,
    JsonlMetadata,
    MetadataPlan,
    Progress,
    StateMetadata,
    discover_metadata,
    file_identity,
    read_metadata,
    rewritten_metadata_header,
    validate_provider,
)


def _dedupe_jsonl_plan(plan: MetadataPlan) -> MetadataPlan:
    unique_jsonl: list[JsonlMetadata] = []
    seen_resolved: set[Path] = set()
    for item in plan.jsonl:
        resolved = item.path.resolve()
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        unique_jsonl.append(item)
    if len(unique_jsonl) == len(plan.jsonl):
        return plan
    return MetadataPlan(tuple(unique_jsonl), plan.rows)


def _report_interrupted_backup(backup: Path) -> None:
    message = f"Repair interrupted; retained backup at {backup}"
    for stream in (sys.stderr, sys.__stderr__, sys.stdout):
        if stream is None:
            continue
        try:
            print(message, file=stream, flush=True)
            return
        except (OSError, ValueError):
            continue


def repair_metadata(home: Path, provider: str, session_ids: Sequence[str], progress: Progress) -> Path | None:
    validate_provider(provider)
    if not session_ids:
        raise ValueError("At least one session ID is required")
    plan = _dedupe_jsonl_plan(discover_metadata(home, progress).select(session_ids))
    if any(tags - SUPPORTED_PROVIDERS for tags in plan.providers().values()):
        raise ValueError("Selected sessions contain unsupported provider tags")
    changed = MetadataPlan(
        tuple(item for item in plan.jsonl if item.provider != provider),
        tuple(item for item in plan.rows if item.provider != provider),
    )
    headers = {item.path: rewritten_metadata_header(item, provider) for item in changed.jsonl}
    _check_plan(plan)
    if not changed.jsonl and not changed.rows:
        _verify(plan, provider, headers, progress)
        return None
    backup_root = home / "backups" / "session-metadata-repair"
    if not backup_root.resolve().is_relative_to(home) or any(
        path.is_symlink() for path in (home / "backups", backup_root)
    ):
        raise ValueError("Unsafe backup directory; symlinks are not supported")
    backup_root.mkdir(parents=True, exist_ok=True)
    backup = Path(mkdtemp(prefix="repair-", dir=backup_root))
    try:
        _backup(changed, home, backup, progress)
        with ExitStack() as transactions:
            guarded_paths = {item.path for item in plan.rows} - {item.path for item in changed.rows}
            guards = _check_plan(plan, transactions=transactions, guarded_paths=guarded_paths)
            progress("sqlite", 0)
            for path in sorted({item.path for item in changed.rows}):
                rows = [item for item in plan.rows if item.path == path]
                if path.is_symlink() or any(file_identity(path)[:2] != item.identity for item in rows):
                    raise ValueError(f"State database changed before update: {path}")
                _stage_state_updates(transactions, path, rows, provider, progress)
            for verify_guard in guards:
                verify_guard()
            # Keep direct SQLite transactions and mounted guards open until all JSONL rewrites succeed.
            progress("rewrite", 0)
            for item in changed.jsonl:
                _rewrite(item, headers[item.path], progress)
        _verify(plan, provider, headers, progress)
    except BaseException as exc:
        if not isinstance(exc, Exception):
            _report_interrupted_backup(backup)
            raise
        raise ValueError(f"Repair failed; retained backup at {backup}: {exc}") from exc
    return backup


def _stage_state_updates(
    transactions: ExitStack, path: Path, rows: Sequence[StateMetadata], provider: str, progress: Progress
) -> None:
    try:
        with ExitStack() as direct:
            conn = direct.enter_context(closing(codex_session_sqlite.connect_sqlite(path)))
            direct.enter_context(conn)
            # A rollback-mode reader could block COMMIT after the JSONL replacement.
            conn.execute("BEGIN EXCLUSIVE")
            _execute_state_updates(conn, rows, provider, progress)
            transactions.enter_context(direct.pop_all())
            return
    except sqlite3.OperationalError as exc:
        if "unable to open database file" not in str(exc).casefold():
            raise
    # Close the failed direct connection before requesting exclusive filesystem access.
    # Finish the fallible mount replacement before changing any session file.
    with codex_session_sqlite.edit_rollback_copy(path, rows[0].identity) as conn:
        _execute_state_updates(conn, rows, provider, progress)


def _execute_state_updates(
    conn: sqlite3.Connection, rows: Sequence[StateMetadata], provider: str, progress: Progress
) -> None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'threads'").fetchone() is None:
        raise ValueError("State database threads target must be a table")
    for item in rows:
        if item.provider == provider:
            current_rows = conn.execute(
                "SELECT model_provider FROM threads WHERE id = ?", (item.session_id,)
            ).fetchall()
            if current_rows != [(item.provider,)]:
                raise ValueError(f"Session changed before SQLite update: {item.session_id}")
            continue
        before_changes = conn.total_changes
        cursor = conn.execute(
            "UPDATE threads SET model_provider = ? WHERE id = ? AND model_provider = ?",
            (provider, item.session_id, item.provider),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"Session changed before SQLite update: {item.session_id}")
        if conn.total_changes - before_changes != 1:
            raise ValueError(f"Unexpected SQLite side effects while updating session: {item.session_id}")
        progress("sqlite", 1)


def _preserve_owner(temp: Path, target: Path) -> None:
    chown = getattr(os, "chown", None)
    if chown is None:
        return
    original = target.stat()
    try:
        chown(temp, original.st_uid, original.st_gid)
    except OSError as exc:
        raise ValueError(f"Cannot preserve session file owner; refusing cross-owner replacement: {target}") from exc


def _check_plan(
    plan: MetadataPlan,
    *,
    transactions: ExitStack | None = None,
    guarded_paths: set[Path] | None = None,
) -> list[Callable[[], None]]:
    guards: list[Callable[[], None]] = []
    for item in plan.jsonl:
        if item.path.is_symlink() or file_identity(item.path) != item.identity:
            raise ValueError(f"Session changed since discovery: {item.path}")
    for path in sorted({item.path for item in plan.rows}):
        if path.is_symlink():
            raise ValueError(f"State database changed since discovery: {path}")
        if transactions is not None and guarded_paths is not None and path in guarded_paths:
            conn, verify_guard = transactions.enter_context(codex_session_sqlite.guard_state_database(path))
            guards.append(verify_guard)
            _verify_plan_rows_in_conn(path, conn, plan.rows)
        else:
            with codex_session_sqlite.read_state_database(path) as conn:
                _verify_plan_rows_in_conn(path, conn, plan.rows)
    return guards


def _verify_plan_rows_in_conn(path: Path, conn: sqlite3.Connection, plan_rows: Sequence[StateMetadata]) -> None:
    for item in plan_rows:
        if item.path == path:
            if file_identity(path)[:2] != item.identity:
                raise ValueError(f"State database changed since discovery: {path}")
            rows = conn.execute("SELECT model_provider FROM threads WHERE id = ?", (item.session_id,)).fetchall()
            if rows != [(item.provider,)]:
                raise ValueError(f"Session changed since discovery: {item.session_id}")


def _backup(plan: MetadataPlan, home: Path, backup: Path, progress: Progress) -> None:
    progress("backup", 0)
    for item in plan.jsonl:
        destination = backup / item.path.relative_to(home)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(item.path, destination)
        except OSError:
            shutil.copy2(item.path, destination)
        progress("backup", 1)
    for path in sorted({item.path for item in plan.rows}):
        try:
            with codex_session_sqlite.read_state_database(path) as source:
                codex_session_sqlite.backup_database(source, backup / path.name)
        except (sqlite3.Error, ValueError, TimeoutError) as exc:
            raise ValueError(f"Cannot snapshot state database {path}: {exc}") from exc
        progress("backup", 1)


def _rewrite(item: JsonlMetadata, header: bytes, progress: Progress) -> None:
    temp: Path | None = None
    try:
        with item.path.open("rb") as source, NamedTemporaryFile("wb", dir=item.path.parent, delete=False) as target:
            temp = Path(target.name)
            if source.read(len(item.header)) != item.header:
                raise ValueError(f"Session metadata changed: {item.path}")
            target.write(header)
            copied = 0
            while chunk := source.read(1024 * 1024):
                target.write(chunk)
                copied += len(chunk)
                progress("rewrite", copied)
            target.flush()
            os.fsync(target.fileno())
        if item.path.is_symlink() or file_identity(item.path) != item.identity:
            raise ValueError(f"Session changed before replacement: {item.path}")
        _preserve_owner(temp, item.path)
        shutil.copymode(item.path, temp)
        temp.replace(item.path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _verify(plan: MetadataPlan, provider: str, headers: Mapping[Path, bytes], progress: Progress) -> None:
    progress("verification", 0)
    for item in plan.jsonl:
        current = read_metadata(item.path)
        if (
            current.session_id != item.session_id
            or current.provider != provider
            or current.header != headers.get(item.path, item.header)
        ):
            raise ValueError(f"Session verification failed: {item.path}")
        progress("verification", 1)
    for path in sorted({item.path for item in plan.rows}):
        with codex_session_sqlite.read_state_database(path) as conn:
            for item in plan.rows:
                if item.path == path:
                    rows = conn.execute(
                        "SELECT model_provider FROM threads WHERE id = ?", (item.session_id,)
                    ).fetchall()
                    if rows != [(provider,)]:
                        raise ValueError(f"SQLite verification failed: {item.session_id}")
                    progress("verification", 1)
