"""SQLite connections and consistent backups for local Codex session commands."""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import signal
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PurePath
from tempfile import TemporaryDirectory, gettempdir, mkdtemp
from typing import BinaryIO
from urllib.parse import quote

# SQLite's Unix rollback-mode VFS uses these bytes for pending, reserved, and shared locks.
_SQLITE_LOCK_START = 0x40000000
_SQLITE_LOCK_LENGTH = 512
_SQLITE_HEADER_PREFIX = b"SQLite format 3\0"
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2
_DEFAULT_BACKUP_TIMEOUT_SECONDS = 5.0
_BACKUP_BUSY_TIMEOUT_MS = 100
_BACKUP_PAGES_PER_STEP = 64


def _has_sqlite_sidecars(db_path: Path) -> bool:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            db_path.with_name(db_path.name + suffix).lstat()
            return True
        except FileNotFoundError:
            continue
    return False


def _is_clean_wal_without_sidecars(db_path: Path) -> bool:
    if _has_sqlite_sidecars(db_path):
        return False
    try:
        with db_path.open("rb") as handle:
            header = handle.read(100)
    except OSError:
        return False
    return len(header) == 100 and header.startswith(_SQLITE_HEADER_PREFIX) and header[18:20] == b"\x02\x02"


def connect_sqlite(db_path: Path, *, read_only: bool = False, immutable: bool = False) -> sqlite3.Connection:
    target = str(db_path)
    if read_only:
        quoted_path = _quote_sqlite_uri_path(db_path.resolve())
        immutable_flag = "&immutable=1" if immutable else ""
        target = f"file:{quoted_path}?mode=ro{immutable_flag}"
    conn = sqlite3.connect(target, timeout=5, uri=read_only)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _exchange_files(replacement: Path, path: Path) -> None:
    if sys.platform != "linux":
        raise OSError("renameat2 RENAME_EXCHANGE requires Linux")
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError("libc does not expose renameat2")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    rc = renameat2(_AT_FDCWD, os.fsencode(replacement), _AT_FDCWD, os.fsencode(path), _RENAME_EXCHANGE)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(path))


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
def _rollback_copy(
    path: Path, *, for_replacement: bool, guard_source: bool = False
) -> Generator[Path | tuple[Path, Callable[[], None]]]:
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
                if guard_source:
                    try:
                        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
                        fcntl.fcntl(fd, fcntl.F_SETOWN, 0)
                    except OSError as exc:
                        raise ValueError(f"Cannot obtain read lease for {path}: {exc}") from exc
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
                staging = Path(mkdtemp(prefix=".codex-state-", dir=path.parent))
                keep_staging = False
                try:
                    replacement = staging / path.name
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
                    try:
                        _exchange_files(replacement, path)
                    except OSError as exc:
                        raise ValueError(f"Cannot atomically replace {path}: {exc}") from exc
                    try:
                        exchanged = _identity(replacement.lstat())
                        lease = fcntl.fcntl(fd, fcntl.F_GETLEASE)
                    except OSError as exc:
                        try:
                            _exchange_files(replacement, path)
                        except OSError as rollback_exc:
                            keep_staging = True
                            raise ValueError(
                                f"Cannot verify replaced database {path} and rollback failed; "
                                f"displaced database retained at {replacement}: {rollback_exc}"
                            ) from exc
                        raise ValueError(f"Cannot verify replaced database {path}: {exc}") from exc
                    if exchanged[:4] != before[:4] or lease != fcntl.F_WRLCK:
                        try:
                            _exchange_files(replacement, path)
                        except OSError as rollback_exc:
                            keep_staging = True
                            raise ValueError(
                                f"Database changed during replacement and rollback failed; "
                                f"displaced database retained at {replacement}: {rollback_exc}"
                            ) from rollback_exc
                        raise ValueError(f"Database changed during replacement: {path}")
                finally:
                    if not keep_staging:
                        shutil.rmtree(staging, ignore_errors=True)
                return
            if guard_source:

                def verify_guard() -> None:
                    if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
                        raise ValueError(f"Another opener requested write access to {path}")
                    if _identity(path.stat(follow_symlinks=False)) != before:
                        raise ValueError(f"Database changed while guarded: {path}")

                yield copy, verify_guard
                verify_guard()
                return
        yield copy


@contextmanager
def _read_rollback_snapshot(
    path: Path, *, guard_source: bool = False
) -> Generator[sqlite3.Connection | tuple[sqlite3.Connection, Callable[[], None]]]:
    try:
        with _rollback_copy(path, for_replacement=False, guard_source=guard_source) as snapshot_result:
            if guard_source:
                assert isinstance(snapshot_result, tuple)
                copy, verify_guard = snapshot_result
                with closing(connect_sqlite(copy, read_only=True)) as conn:
                    yield conn, verify_guard
            else:
                assert isinstance(snapshot_result, Path)
                with closing(connect_sqlite(snapshot_result, read_only=True)) as conn:
                    yield conn
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"Cannot snapshot {path}: {exc}") from exc


@contextmanager
def edit_rollback_copy(path: Path, expected_inode: tuple[int, int]) -> Generator[sqlite3.Connection]:
    with _rollback_copy(path, for_replacement=True) as copy:
        assert isinstance(copy, Path)
        info = path.stat(follow_symlinks=False)
        if (info.st_dev, info.st_ino) != expected_inode:
            raise ValueError(f"State database changed before update: {path}")
        with closing(connect_sqlite(copy)) as conn, conn:
            yield conn


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            conn.rollback()
    except sqlite3.Error:
        pass


@contextmanager
def _read_clean_wal_snapshot(path: Path) -> Generator[sqlite3.Connection]:
    temp_root = Path(gettempdir()).resolve()
    if temp_root.is_relative_to(path.parent):
        raise ValueError(f"Cannot snapshot {path}: temporary directory must be outside Codex home")
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with TemporaryDirectory(prefix="codex-state-", dir=temp_root) as directory:
            copy = Path(directory) / path.name
            with os.fdopen(os.open(path, open_flags), "rb") as source:
                fd = source.fileno()
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("source must be a regular file")
                if sys.platform == "linux":
                    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        if _linux_mount_id(fd) != _linux_mount_id(parent_fd):
                            raise ValueError("database file mount may hide its SQLite sidecars")
                    finally:
                        os.close(parent_fd)
                lease_acquired = False
                if sys.platform == "linux":
                    import fcntl

                    try:
                        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
                        fcntl.fcntl(fd, fcntl.F_SETOWN, 0)
                        lease_acquired = True
                    except OSError as exc:
                        if exc.errno not in {errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP}:
                            raise ValueError(f"Cannot obtain read lease for {path}: {exc}") from exc
                before = _identity(os.fstat(fd))
                if _has_sqlite_sidecars(path):
                    raise ValueError(f"SQLite sidecar is present for {path}")
                header = source.read(100)
                if len(header) != 100 or not header.startswith(_SQLITE_HEADER_PREFIX) or header[18:20] != b"\x02\x02":
                    raise ValueError(f"Database changed while snapshotting: {path}")
                source.seek(0)
                with copy.open("wb") as target:
                    shutil.copyfileobj(source, target)
                if _has_sqlite_sidecars(path) or _identity(path.stat(follow_symlinks=False)) != before:
                    raise ValueError(f"Database changed while copying: {path}")
                if lease_acquired:
                    import fcntl

                    if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_RDLCK:
                        raise ValueError(f"Another opener requested write access to {path}")
            target = f"file:{_quote_sqlite_uri_path(copy.resolve())}?mode=ro&immutable=1"
            with closing(sqlite3.connect(target, timeout=5, uri=True)) as conn:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA schema_version").fetchone()
                yield conn
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"Cannot snapshot {path}: {exc}") from exc


@contextmanager
def read_state_database(path: Path) -> Generator[sqlite3.Connection]:
    try:
        with ExitStack() as source:
            if _is_clean_wal_without_sidecars(path):
                try:
                    probe = connect_sqlite(path, read_only=True)
                except sqlite3.OperationalError as exc:
                    if "unable to open database file" not in str(exc).casefold():
                        raise
                    raw_conn = source.enter_context(_read_rollback_snapshot(path, guard_source=False))
                    assert isinstance(raw_conn, sqlite3.Connection)
                    yield raw_conn
                    return
                probe.close()
                yield source.enter_context(_read_clean_wal_snapshot(path))
                return
            try:
                connection = source.enter_context(closing(connect_sqlite(path, read_only=True)))
                # SQLite can defer an open failure until the first page read.
                connection.execute("PRAGMA schema_version").fetchone()
            except sqlite3.OperationalError as exc:
                if "unable to open database file" not in str(exc).casefold():
                    raise
                source.close()
                raw_conn = source.enter_context(_read_rollback_snapshot(path, guard_source=False))
                assert isinstance(raw_conn, sqlite3.Connection)
                connection = raw_conn
            yield connection
    except (sqlite3.Error, ValueError) as exc:
        raise ValueError(f"Cannot read state database {path}: {exc}") from exc


@contextmanager
def guard_state_database(path: Path) -> Generator[tuple[sqlite3.Connection, Callable[[], None]]]:
    """Read a state database and retain a source guard through a dependent mutation."""
    try:
        with ExitStack() as source:
            try:
                if path.is_symlink():
                    raise ValueError(f"State database must not be a symlink: {path}")
                before_stat = path.stat(follow_symlinks=False)
                before_identity = (before_stat.st_dev, before_stat.st_ino)
                connection = source.enter_context(closing(connect_sqlite(path)))
                source.callback(_rollback_quietly, connection)
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("PRAGMA schema_version").fetchone()
            except sqlite3.OperationalError as exc:
                message = str(exc).casefold()
                if "unable to open database file" not in message and "readonly" not in message:
                    raise
                source.close()
                guarded = source.enter_context(_read_rollback_snapshot(path, guard_source=True))
                assert isinstance(guarded, tuple)
                yield guarded
                return

            def verify_direct_guard() -> None:
                if path.is_symlink():
                    raise ValueError(f"State database changed while guarded: {path}")
                current_stat = path.stat(follow_symlinks=False)
                if (current_stat.st_dev, current_stat.st_ino) != before_identity:
                    raise ValueError(f"State database changed while guarded: {path}")

            yield connection, verify_direct_guard
            verify_direct_guard()
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ValueError(f"Cannot read state database {path}: {exc}") from exc


def backup_database(
    source: sqlite3.Connection,
    destination: Path,
    *,
    timeout_seconds: float = _DEFAULT_BACKUP_TIMEOUT_SECONDS,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    previous_busy_timeout = source.execute("PRAGMA busy_timeout").fetchone()
    restore_timeout = int(previous_busy_timeout[0]) if previous_busy_timeout is not None else 5000
    deadline = time.monotonic() + timeout_seconds

    def _progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out backing up state database {destination.name}")

    try:
        source.execute(f"PRAGMA busy_timeout={_BACKUP_BUSY_TIMEOUT_MS}")
        with closing(sqlite3.connect(str(destination))) as backup_conn:
            source.backup(backup_conn, pages=_BACKUP_PAGES_PER_STEP, progress=_progress)
            backup_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            backup_conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        try:
            source.execute(f"PRAGMA busy_timeout={restore_timeout}")
        except sqlite3.Error:
            pass
    for sidecar in sidecar_paths(destination):
        sidecar.unlink(missing_ok=True)


def sidecar_paths(db_path: Path) -> tuple[Path, Path]:
    return Path(f"{db_path}-wal"), Path(f"{db_path}-shm")
