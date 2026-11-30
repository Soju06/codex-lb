from __future__ import annotations

import gzip
import io
import json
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
from app.core.conversation_archive import archive_append_lock, gzip_is_published, zstd_stream_is_prefix_of_gzip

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
    if not path.exists() or not path.is_file():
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
            if explicit:
                path = candidates[0]
                try:
                    fh = stack.enter_context(_open_text(path))
                except FileNotFoundError:
                    if path != gz:
                        raise
                    try:
                        fh = stack.enter_context(_open_text(zs))
                        path = zs
                    except FileNotFoundError as exc:
                        raise ConversationArchiveNotFoundError("Conversation archive file not found") from exc
                for record in _iter_records(fh):
                    yield path, record
                continue

            plain = next((path for path in candidates if path.name.endswith(_JSONL_SUFFIX)), None)
            if plain is not None:
                fh = stack.enter_context(_open_text(plain))
                for record in _iter_records(fh):
                    yield plain, record

            # A singleton needs no writable lock file. If its peer appears while
            # opening, discard that snapshot and open both under the append lock.
            compressed = [path for path in candidates if path in (gz, zs)]
            if not compressed:
                continue
            first = compressed[0]
            peer = zs if first == gz else gz
            pair = len(compressed) > 1 or peer.exists()
            if not pair:
                try:
                    raw = stack.enter_context(first.open("rb"))
                except FileNotFoundError:
                    pair = True
                else:
                    pair = peer.exists()
                    if not pair:
                        fh = _text_from_binary(stack, first, raw)
                        for record in _iter_records(fh):
                            yield first, record
                        continue
                    stack.close()

            with archive_append_lock(gz.parent):
                opened: dict[Path, IO[bytes]] = {}
                for path in (zs, gz):
                    try:
                        opened[path] = stack.enter_context(path.open("rb"))
                    except FileNotFoundError:
                        pass
                published = gz in opened and zs in opened and gzip_is_published(gz, zs)
            if published:
                del opened[gz]
            elif gz in opened and zs in opened:
                try:
                    with gzip.GzipFile(fileobj=opened[gz], mode="rb") as uncompressed:
                        prefix = zstd_stream_is_prefix_of_gzip(uncompressed, opened[zs])
                    if prefix:
                        del opened[zs]
                except (OSError, EOFError, gzip.BadGzipFile, zlib.error, zstandard.ZstdError):
                    pass
                for raw in opened.values():
                    raw.seek(0)
            for path, raw in opened.items():
                fh = _text_from_binary(stack, path, raw)
                for record in _iter_records(fh):
                    yield path, record


def _text_from_binary(stack: ExitStack, path: Path, raw: IO[bytes]) -> IO[str]:
    if path.name.endswith(_ZSTD_JSONL_SUFFIX):
        reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True, closefd=False)
    else:
        reader = gzip.GzipFile(fileobj=raw, mode="rb")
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
