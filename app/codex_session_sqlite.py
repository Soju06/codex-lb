"""SQLite connections and consistent backups for local Codex session commands."""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import stat
import sys
from collections.abc import Generator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PurePath
from tempfile import TemporaryDirectory, gettempdir
from typing import BinaryIO
from urllib.parse import quote

# SQLite's Unix rollback-mode VFS uses these bytes for pending, reserved, and shared locks.
_SQLITE_LOCK_START = 0x40000000
_SQLITE_LOCK_LENGTH = 512
_SQLITE_HEADER_PREFIX = b"SQLite format 3\0"


def connect_sqlite(db_path: Path, *, read_only: bool = False, immutable: bool = False) -> sqlite3.Connection:
    target = str(db_path)
    if read_only:
        quoted_path = _quote_sqlite_uri_path(db_path.resolve())
        immutable_flag = "&immutable=1" if immutable else ""
        target = f"file:{quoted_path}?mode=ro{immutable_flag}"
    conn = sqlite3.connect(target, timeout=5, uri=read_only)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _quote_sqlite_uri_path(path: PurePath) -> str:
    return quote(path.as_posix(), safe="/:")


def _linux_mount_id(fd: int) -> str:
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split()[1]
    raise ValueError("cannot determine Linux mount identity")


def _check_rollback_source(path: Path, source: BinaryIO) -> None:
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("source must be a regular file with one link")
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if _linux_mount_id(source.fileno()) != _linux_mount_id(parent_fd):
            raise ValueError("database file mount may hide its SQLite sidecars")
    finally:
        os.close(parent_fd)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise ValueError(f"SQLite sidecar {suffix} is present")
    header = source.read(100)
    if len(header) != 100 or not header.startswith(_SQLITE_HEADER_PREFIX) or header[18:20] != b"\x01\x01":
        raise ValueError("database is not in SQLite rollback-journal format")
    source.seek(0)


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _rollback_copy(path: Path, *, for_replacement: bool) -> Generator[Path]:
    if sys.platform != "linux":
        raise ValueError(f"Cannot snapshot {path}: Linux SQLite locking is required")
    import fcntl

    temp_root = Path(gettempdir()).resolve()
    if temp_root.is_relative_to(path.parent):
        raise ValueError(f"Cannot snapshot {path}: temporary directory must be outside Codex home")
    mode = os.O_RDWR if for_replacement else os.O_RDONLY
    with TemporaryDirectory(prefix="codex-state-", dir=temp_root) as directory:
        copy = Path(directory) / path.name
        with os.fdopen(os.open(path, mode | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            fd = source.fileno()
            if for_replacement:
                # A SQLite transaction lock alone cannot detect idle open connections.
                try:
                    # Use a signal ignored by default during lease acquisition.
                    # Afterwards poll F_GETLEASE without delivering process-wide signals.
                    fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                    fcntl.fcntl(fd, fcntl.F_SETOWN, 0)
                except OSError as exc:
                    raise ValueError(f"Cannot obtain exclusive access to {path}: {exc}") from exc
            else:
                fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, _SQLITE_LOCK_LENGTH, _SQLITE_LOCK_START)
            before = _identity(os.fstat(fd))
            _check_rollback_source(path, source)
            with copy.open("wb") as target:
                shutil.copyfileobj(source, target)
            if _identity(path.stat(follow_symlinks=False)) != before:
                raise ValueError(f"Database changed while copying: {path}")
            if for_replacement:
                yield copy
                # Prepare the replacement on the original filesystem, even when
                # SQLite itself can open a journal only in the temporary directory.
                with TemporaryDirectory(prefix=".codex-state-", dir=path.parent) as staging:
                    replacement = Path(staging) / path.name
                    with copy.open("rb") as updated, replacement.open("xb") as target:
                        shutil.copyfileobj(updated, target)
                        target.flush()
                        original = os.fstat(fd)
                        os.fchown(target.fileno(), original.st_uid, original.st_gid)
                        shutil.copystat(path, replacement)
                        os.fsync(target.fileno())
                    if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK:
                        raise ValueError(f"Another opener requested access to {path}")
                    if _identity(path.stat(follow_symlinks=False)) != before:
                        raise ValueError(f"Database changed before replacement: {path}")
                    replacement.replace(path)
                return
        yield copy


@contextmanager
def _read_rollback_snapshot(path: Path) -> Generator[sqlite3.Connection]:
    try:
        with _rollback_copy(path, for_replacement=False) as copy, closing(connect_sqlite(copy, read_only=True)) as conn:
            yield conn
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"Cannot snapshot {path}: {exc}") from exc


@contextmanager
def edit_rollback_copy(path: Path, expected_inode: tuple[int, int]) -> Generator[sqlite3.Connection]:
    with _rollback_copy(path, for_replacement=True) as copy:
        info = path.stat(follow_symlinks=False)
        if (info.st_dev, info.st_ino) != expected_inode:
            raise ValueError(f"State database changed before update: {path}")
        with closing(connect_sqlite(copy)) as conn, conn:
            yield conn


@contextmanager
def read_state_database(path: Path) -> Generator[sqlite3.Connection]:
    try:
        with ExitStack() as source:
            try:
                connection = source.enter_context(closing(connect_sqlite(path, read_only=True)))
                # SQLite can defer an open failure until the first page read.
                connection.execute("PRAGMA schema_version").fetchone()
            except sqlite3.OperationalError as exc:
                if "unable to open database file" not in str(exc).casefold():
                    raise
                source.close()
                connection = source.enter_context(_read_rollback_snapshot(path))
            yield connection
    except (sqlite3.Error, ValueError) as exc:
        raise ValueError(f"Cannot read state database {path}: {exc}") from exc


def backup_database(source: sqlite3.Connection, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(destination))) as backup_conn:
        source.backup(backup_conn)
        backup_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        backup_conn.execute("PRAGMA journal_mode=DELETE")
    for sidecar in sidecar_paths(destination):
        sidecar.unlink(missing_ok=True)


def sidecar_paths(db_path: Path) -> tuple[Path, Path]:
    return Path(f"{db_path}-wal"), Path(f"{db_path}-shm")
