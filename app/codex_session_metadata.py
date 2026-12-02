"""Bounded local metadata discovery for preview and targeted repair."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from typing import Any

from app.codex_sessions_retag import _connect_sqlite

SUPPORTED_PROVIDERS = frozenset({"openai", "codex-lb"})
HEADER_LIMIT = 1024 * 1024
# SQLite's Unix rollback-mode VFS uses these bytes for pending, reserved, and shared locks.
_SQLITE_LOCK_START = 0x40000000
_SQLITE_LOCK_LENGTH = 512
_SQLITE_HEADER_PREFIX = b"SQLite format 3\0"
Progress = Callable[[str, int], None]


@dataclass(frozen=True)
class JsonlMetadata:
    path: Path
    session_id: str
    provider: str | None
    header: bytes
    identity: tuple[int, int, int, int]


@dataclass(frozen=True)
class StateMetadata:
    identity: tuple[int, int]
    path: Path
    session_id: str
    provider: str | None


@dataclass(frozen=True)
class MetadataPlan:
    jsonl: tuple[JsonlMetadata, ...]
    rows: tuple[StateMetadata, ...]

    def providers(self) -> dict[str, set[str | None]]:
        result: dict[str, set[str | None]] = {}
        for item in (*self.jsonl, *self.rows):
            result.setdefault(item.session_id, set()).add(item.provider)
        return result

    def select(self, session_ids: Sequence[str]) -> MetadataPlan:
        missing = set(session_ids) - self.providers().keys()
        if missing:
            raise ValueError(f"Session IDs not found: {', '.join(sorted(missing))}")
        return MetadataPlan(
            tuple(item for item in self.jsonl if item.session_id in session_ids),
            tuple(item for item in self.rows if item.session_id in session_ids),
        )


def file_identity(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def validate_provider(provider: str) -> None:
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError("Provider must be openai or codex-lb")


def metadata_payload(header: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON metadata key: {key}")
            result[key] = value
        return result

    record = json.loads(header, object_pairs_hook=unique_object)
    if not isinstance(record, dict):
        raise ValueError("Expected a JSONL session metadata object")
    payload = record.get("payload") if record.get("type") == "session_meta" else record
    if not isinstance(payload, dict):
        raise ValueError("Expected a session metadata payload")
    return record, payload


def rewritten_metadata_header(item: JsonlMetadata, provider: str) -> bytes:
    # Discovery already validated this UTF-8 JSON object and rejected duplicate
    # keys. Locate the value by decoding token boundaries, then splice its bytes.
    text = item.header.decode("utf-8")
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"[ \t\r\n]*")

    def after_whitespace(position: int) -> int:
        match = whitespace.match(text, position)
        assert match is not None
        return match.end()

    def member_span(object_start: int, member: str) -> tuple[int, int] | None:
        position = after_whitespace(object_start + 1)
        while text[position] != "}":
            key, key_end = decoder.raw_decode(text, position)
            value_start = after_whitespace(after_whitespace(key_end) + 1)
            _, value_end = decoder.raw_decode(text, value_start)
            if key == member:
                return value_start, value_end
            position = after_whitespace(value_end)
            if text[position] == ",":
                position = after_whitespace(position + 1)
        return None

    start = after_whitespace(int(text.startswith("\ufeff")))
    type_span = member_span(start, "type")
    if type_span is not None and decoder.raw_decode(text, type_span[0])[0] == "session_meta":
        payload_span = member_span(start, "payload")
        assert payload_span is not None
        start = payload_span[0]
    provider_span = member_span(start, "model_provider")
    if provider_span is None:
        raise ValueError(f"Missing provider value: {item.path}")
    value_start, value_end = provider_span
    header = (text[:value_start] + json.dumps(provider) + text[value_end:]).encode("utf-8")
    if len(header) > HEADER_LIMIT or (len(header) == HEADER_LIMIT and not header.endswith(b"\n")):
        raise ValueError(f"Repaired metadata header exceeds 1 MiB: {item.path}")
    return header


def _linux_mount_id(fd: int) -> str:
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split()[1]
    raise ValueError("cannot determine Linux mount identity")


@contextmanager
def _read_rollback_snapshot(path: Path) -> Generator[sqlite3.Connection]:
    if sys.platform != "linux":
        raise ValueError(f"Cannot snapshot {path}: Linux SQLite locking is required")
    import fcntl

    temp_root = Path(gettempdir()).resolve()
    if temp_root.is_relative_to(path.parent):
        raise ValueError(f"Cannot snapshot {path}: temporary directory must be outside Codex home")
    try:
        with TemporaryDirectory(prefix="codex-state-preview-", dir=temp_root) as directory:
            copy = Path(directory) / path.name
            # Use the same inode locks as the standard Linux SQLite VFS.
            # A shared lock over the reserved and pending bytes disallows
            # concurrent rollback-mode writers while the file is copied.
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
                before = os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError("source must be a regular file with one link")
                parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    if _linux_mount_id(source.fileno()) != _linux_mount_id(parent_fd):
                        raise ValueError("database file mount may hide its SQLite sidecars")
                finally:
                    os.close(parent_fd)
                fcntl.lockf(source, fcntl.LOCK_SH | fcntl.LOCK_NB, _SQLITE_LOCK_LENGTH, _SQLITE_LOCK_START)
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
                with copy.open("wb") as target:
                    shutil.copyfileobj(source, target)
                after = path.stat(follow_symlinks=False)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise ValueError("database changed while copying")
            with closing(_connect_sqlite(copy, read_only=True)) as connection:
                yield connection
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ValueError(f"Cannot snapshot {path}: {exc}") from exc


@contextmanager
def read_state_database(path: Path, *, preview_snapshot: bool = False) -> Generator[sqlite3.Connection]:
    try:
        with ExitStack() as source:
            try:
                connection = source.enter_context(closing(_connect_sqlite(path, read_only=True)))
                if preview_snapshot:
                    # SQLite can defer an open failure until the first page read.
                    connection.execute("PRAGMA schema_version").fetchone()
            except sqlite3.OperationalError as exc:
                if not preview_snapshot or "unable to open database file" not in str(exc).casefold():
                    raise
                source.close()
                connection = source.enter_context(_read_rollback_snapshot(path))
            yield connection
    except (sqlite3.Error, ValueError) as exc:
        raise ValueError(f"Cannot read state database {path}: {exc}") from exc


def read_metadata(path: Path) -> JsonlMetadata:
    identity = file_identity(path)
    with path.open("rb") as handle:
        header = handle.readline(HEADER_LIMIT)
        if len(header) == HEADER_LIMIT and not header.endswith(b"\n"):
            raise ValueError(f"Metadata header exceeds 1 MiB: {path}")
    _, payload = metadata_payload(header)
    session_id, provider = payload.get("id"), payload.get("model_provider")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError(f"Missing or invalid session ID: {path}")
    if file_identity(path) != identity:
        raise ValueError(f"Session changed during discovery: {path}")
    return JsonlMetadata(path, session_id, provider if isinstance(provider, str) else None, header, identity)


def _raise_walk_error(error: OSError) -> None:
    raise error


def discover_metadata(home: Path, progress: Progress, *, preview_snapshot: bool = False) -> MetadataPlan:
    jsonl: list[JsonlMetadata] = []
    rows: list[StateMetadata] = []
    scanned = 0
    for directory in (home / "sessions", home / "archived_sessions"):
        if not directory.is_dir():
            continue
        for root, dirs, files in os.walk(directory, followlinks=False, onerror=_raise_walk_error):
            dirs[:] = sorted(name for name in dirs if not (Path(root) / name).is_symlink())
            for name in sorted(files):
                path = Path(root) / name
                if path.suffix != ".jsonl":
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(home):
                    raise ValueError(f"Session path must stay inside Codex home: {path}")
                jsonl.append(read_metadata(path))
                scanned += 1
                progress("discovery", scanned)
    for path in sorted(home.glob("state_*.sqlite")):
        if path.is_symlink():
            raise ValueError(f"State database must not be a symlink: {path}")
        identity = file_identity(path)[:2]
        with read_state_database(path, preview_snapshot=preview_snapshot) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
            if not {"id", "model_provider"} <= columns:
                continue
            for session_id, provider in conn.execute("SELECT id, model_provider FROM threads"):
                if isinstance(session_id, str):
                    rows.append(
                        StateMetadata(identity, path, session_id, provider if isinstance(provider, str) else None)
                    )
                scanned += 1
                progress("discovery", scanned)
    progress("discovery", scanned)
    return MetadataPlan(tuple(jsonl), tuple(rows))
