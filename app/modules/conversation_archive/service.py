from __future__ import annotations

import gzip
import io
import json
import os
import stat
import zlib
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import IO, Any

import zstandard

from app.core.config.settings import get_settings
from app.core.conversation_archive import (
    archive_append_read_lock,
    is_hourly_archive_stem,
    published_gzip_offset,
    zstd_stream_prefix_len_of_gzip,
)

_JSONL_SUFFIX = ".jsonl"
_GZIP_JSONL_SUFFIX = ".jsonl.gz"
_ZSTD_JSONL_SUFFIX = ".jsonl.zst"
_ARCHIVE_SUFFIXES = (_JSONL_SUFFIX, _GZIP_JSONL_SUFFIX, _ZSTD_JSONL_SUFFIX)


@dataclass(frozen=True)
class ConversationArchivePage:
    records: list[dict[str, Any]]
    total: int
    has_more: bool


class ConversationArchiveNotFoundError(ValueError):
    pass


class ConversationArchiveInvalidFileError(ValueError):
    pass


def read_archive_records(
    *,
    filename: str | None,
    limit: int,
    offset: int,
    direction: str | None = None,
    kind: str | None = None,
    transport: str | None = None,
    request_id: str | None = None,
    requested_at: datetime | None = None,
) -> ConversationArchivePage:
    paths = _archive_paths_for_lookup(filename=filename, requested_at=requested_at, request_id=request_id)
    records: list[dict[str, Any]] = []
    total = 0
    end = offset + limit

    for path, record in _iter_lookup_records(paths, explicit=filename is not None):
        if not _record_matches(
            record,
            direction=direction,
            kind=kind,
            transport=transport,
            request_id=request_id,
        ):
            continue
        if offset <= total < end:
            records.append({**record, "_archive_file": path.name})
        total += 1

    return ConversationArchivePage(
        records=records,
        total=total,
        has_more=end < total,
    )


def _archive_paths_for_lookup(
    *,
    filename: str | None,
    requested_at: datetime | None,
    request_id: str | None,
) -> list[Path]:
    if filename:
        return [_resolve_archive_file(filename)]
    directory = _archive_dir()
    if requested_at is None:
        return list(_iter_archive_paths(directory))

    if request_id is not None:
        return sorted(path for path in _iter_archive_paths(directory) if path.exists() and path.is_file())

    requested_at_utc = requested_at.astimezone(UTC)
    hourly_stems = [(requested_at_utc + timedelta(hours=delta)).strftime("%Y-%m-%dT%H") for delta in (-1, 0, 1)]
    daily_stems = {
        requested_at_utc.strftime("%Y-%m-%d"),
        (requested_at_utc.date() - timedelta(days=1)).strftime("%Y-%m-%d"),
        (requested_at_utc.date() + timedelta(days=1)).strftime("%Y-%m-%d"),
    }
    candidates: list[Path] = []
    for stem in hourly_stems:
        candidates.extend(directory / f"{stem}{suffix}" for suffix in _ARCHIVE_SUFFIXES)
    for stem in daily_stems:
        candidates.extend(directory / f"{stem}{suffix}" for suffix in _ARCHIVE_SUFFIXES)
    return [path for path in candidates if path.exists() and path.is_file()]


def _archive_dir() -> Path:
    return Path(getattr(get_settings(), "conversation_archive_dir")).expanduser()


def _iter_archive_paths(directory: Path) -> Iterator[Path]:
    for suffix in _ARCHIVE_SUFFIXES:
        yield from directory.glob(f"*{suffix}")


def _resolve_archive_file(filename: str) -> Path:
    if Path(filename).name != filename or not filename.endswith(_ARCHIVE_SUFFIXES):
        raise ConversationArchiveInvalidFileError("Invalid conversation archive file name")

    path = _archive_dir() / filename
    try:
        regular = stat.S_ISREG(path.stat().st_mode)
    except FileNotFoundError:
        # A missing hourly gzip can still resolve to its sealed sibling at open time.
        regular = filename.endswith(_GZIP_JSONL_SUFFIX) and is_hourly_archive_stem(
            filename.removesuffix(_GZIP_JSONL_SUFFIX)
        )
    except ValueError:
        regular = False
    if not regular:
        raise ConversationArchiveNotFoundError("Conversation archive file not found")
    return path


def _archive_order(path: Path) -> tuple[str, int]:
    # The sealer concatenates the original zstd before the late gzip records.
    for order, suffix in enumerate((_JSONL_SUFFIX, _ZSTD_JSONL_SUFFIX, _GZIP_JSONL_SUFFIX)):
        if path.name.endswith(suffix):
            return path.name.removesuffix(suffix), order
    return path.name, 0


def _iter_lookup_records(paths: list[Path], *, explicit: bool = False) -> Iterator[tuple[Path, dict[str, Any]]]:
    for stem, group in groupby(sorted(paths, key=_archive_order), key=lambda path: _archive_order(path)[0]):
        candidates = list(group)
        gz = candidates[0].with_name(stem + _GZIP_JSONL_SUFFIX)
        zs = candidates[0].with_name(stem + _ZSTD_JSONL_SUFFIX)
        with ExitStack() as stack:
            explicit_hour = explicit and candidates[0] in (gz, zs) and is_hourly_archive_stem(stem)
            if explicit and not explicit_hour:
                path = candidates[0]
                try:
                    fh = stack.enter_context(_open_text(path))
                except (FileNotFoundError, IsADirectoryError) as exc:
                    raise ConversationArchiveNotFoundError("Conversation archive file not found") from exc
                for record in _iter_records(fh):
                    yield path, record
                continue

            plain = next((path for path in candidates if path.name.endswith(_JSONL_SUFFIX)), None)
            if plain is not None:
                fh = stack.enter_context(_open_text(plain))
                for record in _iter_records(fh):
                    yield plain, record

            if gz not in candidates and zs not in candidates:
                continue
            opened, published = _open_compressed_snapshot(stack, zs, gz)
            if explicit_hour and not opened:
                raise ConversationArchiveNotFoundError("Conversation archive file not found")
            skip_gz_bytes = 0
            if not published and gz in opened and zs in opened:
                prefix_len: int | None = None
                try:
                    with gzip.GzipFile(fileobj=opened[gz], mode="rb") as uncompressed:
                        prefix_len = zstd_stream_prefix_len_of_gzip(uncompressed, opened[zs])
                        if prefix_len is not None:
                            while uncompressed.read(65536):
                                pass
                            del opened[zs]
                except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
                    if prefix_len is not None:
                        skip_gz_bytes = prefix_len
                except zstandard.ZstdError:
                    pass
                for raw in opened.values():
                    raw.seek(0)
            for path, raw in opened.items():
                fh = _text_from_binary(stack, path, raw, skip_bytes=skip_gz_bytes if path == gz else 0)
                for record in _iter_records(fh):
                    yield path, record


def _open_compressed_snapshot(stack: ExitStack, zs: Path, gz: Path) -> tuple[dict[Path, IO[bytes]], bool]:
    for _ in range(3):
        with ExitStack() as attempt:
            with archive_append_read_lock(gz.parent) as locked:
                opened: dict[Path, IO[bytes]] = {}
                versions: dict[Path, os.stat_result] = {}
                for path in (zs, gz):
                    sample = _open_regular_archive(attempt, path)
                    if sample is None:
                        continue
                    raw, version = sample
                    versions[path] = version
                    opened[path] = attempt.enter_context(_GzipSnapshot(raw, version.st_size)) if path == gz else raw
                published_offset: int | None = None
                if gz in opened and zs in opened:
                    gz_version = versions[gz]
                    zs_version = versions[zs]
                    published_offset = published_gzip_offset(
                        gz,
                        zs,
                        source_signature=(
                            gz_version.st_dev,
                            gz_version.st_ino,
                            gz_version.st_size,
                            gz_version.st_mtime_ns,
                        ),
                        target_signature=(
                            zs_version.st_dev,
                            zs_version.st_ino,
                            zs_version.st_size,
                            zs_version.st_mtime_ns,
                        ),
                        source_stream=opened[gz],
                    )
                    if published_offset is not None:
                        if published_offset >= gz_version.st_size:
                            del opened[gz]
                        else:
                            opened[gz].seek(published_offset)

            if not locked:
                # A first writer may have created the lock while the paths were opened.
                # Discard that pair and reopen under its lock, never create one here.
                with archive_append_read_lock(gz.parent) as appeared:
                    if appeared or not all(_matches_open_version(path, versions.get(path)) for path in (zs, gz)):
                        continue

            stack.enter_context(attempt.pop_all())
            return opened, published_offset is not None
    raise OSError("Conversation archive changed while opening its compressed files")


def _open_archive_fd(path: str, flags: int) -> int:
    # A sibling can be replaced by a FIFO between discovery and open.
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _open_regular_archive(stack: ExitStack, path: Path) -> tuple[io.FileIO, os.stat_result] | None:
    try:
        raw = stack.enter_context(io.FileIO(path, "rb", opener=_open_archive_fd))
    except (FileNotFoundError, IsADirectoryError):
        return None
    version = os.fstat(raw.fileno())
    if not stat.S_ISREG(version.st_mode):
        raw.close()
        return None
    return raw, version


def _matches_open_version(path: Path, version: os.stat_result | None) -> bool:
    try:
        current = path.stat()
    except FileNotFoundError:
        return version is None
    if not stat.S_ISREG(current.st_mode):
        return version is None
    return (
        version is not None
        and os.path.samestat(current, version)
        and current.st_size == version.st_size
        and current.st_mtime_ns == version.st_mtime_ns
    )


class _GzipSnapshot(io.BufferedReader):
    # Appends after the lock is released must not change this lookup's gzip contents.
    def __init__(self, raw: io.FileIO, size: int) -> None:
        super().__init__(raw)
        self._size = size

    def read(self, size: int | None = -1, /) -> bytes:
        remaining = max(0, self._size - self.tell())
        return super().read(remaining if size is None or size < 0 else min(size, remaining))


def _text_from_binary(stack: ExitStack, path: Path, raw: IO[bytes], *, skip_bytes: int = 0) -> IO[str]:
    if path.name.endswith(_ZSTD_JSONL_SUFFIX):
        reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True, closefd=False)
    else:
        reader = gzip.GzipFile(fileobj=raw, mode="rb")
    if skip_bytes > 0:
        remaining = skip_bytes
        try:
            while remaining > 0:
                chunk = reader.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error, zstandard.ZstdError):
            return io.StringIO("")
    return stack.enter_context(io.TextIOWrapper(reader, encoding="utf-8"))


def _iter_records(fh: IO[str]) -> Iterator[dict[str, Any]]:
    try:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                yield parsed
    except (EOFError, gzip.BadGzipFile, zlib.error, zstandard.ZstdError):
        return


def _open_text(path: Path) -> IO[str]:
    if path.name.endswith(_ZSTD_JSONL_SUFFIX):
        raw = path.open("rb")
        reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True, closefd=True)
        return io.TextIOWrapper(reader, encoding="utf-8")
    if path.name.endswith(_GZIP_JSONL_SUFFIX):
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open(encoding="utf-8")


def _record_matches(
    record: dict[str, Any],
    *,
    direction: str | None,
    kind: str | None,
    transport: str | None,
    request_id: str | None,
) -> bool:
    if direction and record.get("direction") != direction:
        return False
    if kind and record.get("kind") != kind:
        return False
    if transport and record.get("transport") != transport:
        return False
    if request_id and str(record.get("request_id") or "") != request_id:
        return False
    return True
