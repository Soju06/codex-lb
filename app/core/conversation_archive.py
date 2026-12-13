from __future__ import annotations

import atexit
import base64
import contextlib
import errno
import gzip
import hashlib
import json
import logging
import os
import queue
import shutil
import stat
import tempfile
import threading
import time
import zlib
from collections.abc import Generator, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final

import zstandard

from app.core.config.inheritable import resolve_inheritable
from app.core.config.settings import Settings, get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.utils.request_id import get_request_id

if os.name == "nt":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

_REDACTED = "[redacted]"
_SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "api-key",
        "api_key",
        "cookie",
        "openai-api-key",
        "proxy-authorization",
        "set-cookie",
        "x-api-key",
    }
)
_WRITE_LOCK = threading.Lock()
_WRITER_LOCK = threading.Lock()
_WRITE_QUEUE_MAX_RECORDS = 4096
_WRITE_QUEUE_MAX_BYTES = 8 * 1024 * 1024
_WRITE_QUEUE_BYTES = 0
_WRITE_QUEUE_BYTES_LOCK = threading.Lock()
_WRITE_QUEUE_BYTES_CONDITION = threading.Condition(_WRITE_QUEUE_BYTES_LOCK)
_WRITE_QUEUE: queue.Queue[tuple[Path, dict[str, Any], int] | None] = queue.Queue(maxsize=_WRITE_QUEUE_MAX_RECORDS)
_WRITER_THREAD: threading.Thread | None = None
_BACKPRESSURE_WARNING_INTERVAL_SECONDS = 60.0
_BACKPRESSURE_LAST_WARNING_AT = -_BACKPRESSURE_WARNING_INTERVAL_SECONDS
_BACKPRESSURE_SUPPRESSED_WARNINGS = 0
_BACKPRESSURE_WARNING_LOCK = threading.Lock()
# The size in each validated signature is the last known good compressed boundary.
_RECOVERY_CHECKED_PATHS: dict[Path, tuple[int, int, int, int]] = {}
# Track when unvalidated growth was last modified externally: (dev, inode, size, since_epoch).
_EXTERNAL_GROWTH_SEEN: dict[Path, tuple[int, int, int, float]] = {}
_DISK_PRESSURE_PAUSE_SECONDS = 60.0
_DISK_PRESSURE_WARNING_INTERVAL_SECONDS = 300.0
_DISK_PRESSURE_PAUSED_UNTIL = 0.0
_DISK_PRESSURE_LAST_WARNING_AT = -_DISK_PRESSURE_WARNING_INTERVAL_SECONDS
_DISK_PRESSURE_LOCK = threading.Lock()
_ARCHIVE_DIR_MODE = 0o700
_ARCHIVE_FILE_MODE = 0o600
_APPEND_LOCK_NAME = ".archive-write.lock"
_SEAL_LOCK_NAME = ".archive-seal.lock"
_SEAL_OPT_IN_NAME = ".enable-zstd-sealing"
_GZIP_SUFFIX = ".jsonl.gz"
_ZSTD_SUFFIX = ".jsonl.zst"
_HOUR_STEM_FORMAT = "%Y-%m-%dT%H"
# 128 MiB window: repeated conversation context across requests dedupes inside
# it, and it is the default decoder limit, so ``zstd -d`` and python readers
# need no ``--long`` / ``max_window_size`` override.
_ZSTD_LEVEL = 9
_ZSTD_WINDOW_LOG = 27
_ZSTD_THREADS = 2
_ZSTD_CHUNK_BYTES = 1024 * 1024
# A closed hour is only sealed once nothing touched it for this long, so a
# replica with a slightly lagging clock can still finish its last append.
_SEAL_QUIET_SECONDS = 300.0
# Margin added to a quiet-period retry timer so the file is surely past the quiet period.
_SEAL_RETRY_SLACK_SECONDS = 1.0
_SEAL_LOCK = threading.Lock()
_SEAL_RETRY_LOCK = threading.Lock()
_PENDING_SEAL_RETRIES: set[tuple[Path, bool]] = set()
_SEALED_UP_TO: dict[Path, str] = {}
# Warn once per unreadable file version; a later append or repair can make it readable.
_UNSEALABLE: dict[Path, tuple[int, int, int, int]] = {}


# M5 conversation archive: ``dashboard_settings`` column, ``Settings`` field and
# provenance key share one name (configuration-tiers).
CONVERSATION_ARCHIVE_SETTING = "conversation_archive_enabled"
# Audit action written by the settings API whenever the effective toggle flips:
# enabling turns the proxy into a full prompt/response recorder readable by the
# same dashboard admin, so the on/off event carries the actor explicitly.
CONVERSATION_ARCHIVE_TOGGLED_ACTION = "conversation_archive_toggled"
# Hoisted out of the resolver: ``archive_enabled()`` runs once per archived
# frame, and a ``model_fields`` lookup per call showed up in the gate's cost.
_CONVERSATION_ARCHIVE_DEFAULT: Final[bool] = bool(Settings.model_fields[CONVERSATION_ARCHIVE_SETTING].default)


def resolve_archive_enabled(dashboard_settings: object | None, startup_settings: object | None = None) -> bool:
    """Effective archive toggle: dashboard column, else the deprecated env alias, else off.

    ``dashboard_settings`` is the cached ``DashboardSettings`` row (``None``
    before the settings cache loaded, or in tests); ``startup_settings``
    defaults to the process ``Settings``. Missing attributes resolve to the
    code default so partial fakes keep working.
    """
    environment = startup_settings if startup_settings is not None else get_settings()
    return bool(
        resolve_inheritable(
            getattr(dashboard_settings, CONVERSATION_ARCHIVE_SETTING, None),
            bool(getattr(environment, CONVERSATION_ARCHIVE_SETTING, _CONVERSATION_ARCHIVE_DEFAULT)),
            _CONVERSATION_ARCHIVE_DEFAULT,
        ).value
    )


#: Set while synthetic diagnostic traffic is in flight. The archive exists to
#: record what Codex and the upstream actually said to each other; a generated
#: filler corpus an operator diagnostic invented is neither, and at ~28k tokens
#: per call it would bury the real traffic it sits between.
_ARCHIVE_SUPPRESSED: ContextVar[bool] = ContextVar("conversation_archive_suppressed", default=False)


@contextlib.contextmanager
def suppress_conversation_archive() -> Generator[None]:
    """Keep generated diagnostic traffic out of the archive for this task.

    Scoped to the current context, so it covers the upstream calls awaited
    inside the block (and any task spawned from them) without touching the
    operator's ``conversation_archive_enabled`` setting or any concurrent real
    request.
    """

    token = _ARCHIVE_SUPPRESSED.set(True)
    try:
        yield
    finally:
        _ARCHIVE_SUPPRESSED.reset(token)


def archive_enabled() -> bool:
    """Whether the writer records traffic, as of the last dashboard-settings snapshot.

    Reads ``SettingsCache.cached_row()`` — never the database — so the twenty
    ``archive_*`` call sites in the upstream clients stay synchronous and
    lock-free; before the first cache load the environment alias applies, and
    an invalidation never takes the gate back to that layer. Every replica
    refreshes the snapshot off the cache-invalidation bus, so a dashboard
    toggle reaches frames of already-open streams without a restart and
    without a request having to arrive first.

    Synthetic diagnostic traffic inside ``suppress_conversation_archive()`` is
    excluded regardless of the setting: it is generated locally, not a record
    of anything Codex said.
    """
    if _ARCHIVE_SUPPRESSED.get():
        return False
    return resolve_archive_enabled(get_settings_cache().cached_row())


def archive_json(
    *,
    direction: str,
    kind: str,
    transport: str,
    payload: Any,
    account_id: str | None = None,
    method: str | None = None,
    url: str | None = None,
    status_code: int | None = None,
    headers: Mapping[str, str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    if not archive_enabled():
        return

    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "request_id": get_request_id(),
        "direction": direction,
        "kind": kind,
        "transport": transport,
        "account_id": account_id,
        "method": method,
        "url": url,
        "status_code": status_code,
        "headers": _redact_headers(headers),
        "payload": payload,
    }
    if extra:
        record["extra"] = dict(extra)
    _enqueue_record(_archive_path(), record)


def archive_text(
    *,
    direction: str,
    kind: str,
    transport: str,
    text: str,
    account_id: str | None = None,
    method: str | None = None,
    url: str | None = None,
    status_code: int | None = None,
    headers: Mapping[str, str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    archive_json(
        direction=direction,
        kind=kind,
        transport=transport,
        payload={"text": text},
        account_id=account_id,
        method=method,
        url=url,
        status_code=status_code,
        headers=headers,
        extra=extra,
    )


def archive_bytes(
    *,
    direction: str,
    kind: str,
    transport: str,
    data: bytes,
    account_id: str | None = None,
    method: str | None = None,
    url: str | None = None,
    status_code: int | None = None,
    headers: Mapping[str, str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    if not archive_enabled():
        return

    archive_json(
        direction=direction,
        kind=kind,
        transport=transport,
        payload={
            "encoding": "base64",
            "data": base64.b64encode(data).decode("ascii"),
        },
        account_id=account_id,
        method=method,
        url=url,
        status_code=status_code,
        headers=headers,
        extra=extra,
    )


def _redact_headers(headers: Mapping[str, str] | None) -> dict[str, str] | None:
    if headers is None:
        return None
    redacted: dict[str, str] = {}
    for key, value in headers.items():
        redacted[key] = _redact_header_value(key, value)
    return redacted


def _archive_path() -> Path:
    settings = get_settings()
    directory = Path(getattr(settings, "conversation_archive_dir")).expanduser()
    filename = f"{datetime.now(UTC).strftime(_HOUR_STEM_FORMAT)}{_GZIP_SUFFIX}"
    return directory / filename


def flush_archive_writer() -> None:
    _WRITE_QUEUE.join()


def _enqueue_record(path: Path, record: dict[str, Any]) -> None:
    if _archive_disk_pressure_active():
        return
    queued_bytes = _serialized_record_size(record)
    if not _reserve_archive_queue_bytes(queued_bytes):
        should_warn, suppressed_warnings = _archive_backpressure_warning_state()
        if should_warn:
            logger.warning(
                "Conversation archive writer queue byte budget is full; waiting for async archive writer capacity",
                extra={
                    "queue_max_bytes": _archive_queue_max_bytes(),
                    "record_bytes": queued_bytes,
                    "suppressed_warnings": suppressed_warnings,
                },
            )
        _reserve_archive_queue_bytes_blocking(queued_bytes)
    queued = False
    try:
        _ensure_writer_thread()
        _WRITE_QUEUE.put_nowait((path, record, queued_bytes))
        queued = True
    except queue.Full:
        logger.warning(
            "Conversation archive writer queue is full; waiting for async archive writer capacity",
            extra={"queue_max_records": _WRITE_QUEUE_MAX_RECORDS},
        )
        _WRITE_QUEUE.put((path, record, queued_bytes))
        queued = True
    except Exception:
        logger.warning("Failed to enqueue conversation archive record; dropping it", exc_info=True)
    finally:
        if not queued:
            _release_archive_queue_bytes(queued_bytes)


def _ensure_writer_thread() -> None:
    global _WRITER_THREAD
    if _WRITER_THREAD is not None and _WRITER_THREAD.is_alive():
        return
    with _WRITER_LOCK:
        if _WRITER_THREAD is not None and _WRITER_THREAD.is_alive():
            return
        _WRITER_THREAD = threading.Thread(
            target=_writer_loop,
            name="conversation-archive-writer",
            daemon=True,
        )
        _WRITER_THREAD.start()


def _writer_loop() -> None:
    while True:
        item = _WRITE_QUEUE.get()
        batch: list[tuple[Path, dict[str, Any], int]] = []
        stop_after_batch = False
        try:
            if item is None:
                _WRITE_QUEUE.task_done()
                return
            batch.append(item)
            while True:
                try:
                    next_item = _WRITE_QUEUE.get_nowait()
                except queue.Empty:
                    break
                if next_item is None:
                    stop_after_batch = True
                    _WRITE_QUEUE.task_done()
                    break
                batch.append(next_item)
            _append_records(batch)
        finally:
            for queued_item in batch:
                _release_archive_queue_bytes(queued_item[2])
                _WRITE_QUEUE.task_done()
        if stop_after_batch:
            return


def _append_record(path: Path, record: Mapping[str, Any]) -> None:
    _append_records([(path, record, 0)])


def _append_records(items: Sequence[tuple[Path, Mapping[str, Any], int]]) -> None:
    if not items:
        return
    if _archive_disk_pressure_active():
        return

    grouped: dict[Path, list[Mapping[str, Any]]] = {}
    for path, record, _queued_bytes in items:
        grouped.setdefault(path, []).append(record)

    with _WRITE_LOCK:
        if _archive_disk_pressure_active():
            return
        for path, records in grouped.items():
            try:
                path.parent.mkdir(mode=_ARCHIVE_DIR_MODE, parents=True, exist_ok=True)
                if stat.S_IMODE(path.parent.stat().st_mode) != _ARCHIVE_DIR_MODE:
                    path.parent.chmod(_ARCHIVE_DIR_MODE)
                with _archive_append_guard(path.parent) as sealing_enabled:
                    if sealing_enabled:
                        _recover_published_gzip(path, _zstd_path(path), require_opt_in=True)
                    resolved_path = path.resolve()
                    validated = _recover_corrupt_gzip_archive(path, validate_growth=sealing_enabled)
                    if len(records) == 1:
                        _write_gzip_jsonl_record(path, records[0])
                    else:
                        _write_gzip_jsonl_records(path, records)
                    post_signature = _file_signature(path)
                    if validated:
                        if sealing_enabled:
                            _RECOVERY_CHECKED_PATHS[resolved_path] = post_signature
                            _EXTERNAL_GROWTH_SEEN.pop(resolved_path, None)
                        else:
                            if resolved_path not in _RECOVERY_CHECKED_PATHS:
                                # With legacy writers active, only the empty boundary is safe on a new file.
                                dev, inode, _, modified = post_signature
                                _RECOVERY_CHECKED_PATHS[resolved_path] = (dev, inode, 0, modified)
                            _EXTERNAL_GROWTH_SEEN[resolved_path] = (
                                post_signature[0],
                                post_signature[1],
                                post_signature[2],
                                min(time.time(), post_signature[3] / 1_000_000_000),
                            )
                    else:
                        seen = _EXTERNAL_GROWTH_SEEN.get(resolved_path)
                        if seen is not None and seen[:2] == post_signature[:2]:
                            _EXTERNAL_GROWTH_SEEN[resolved_path] = (
                                post_signature[0],
                                post_signature[1],
                                post_signature[2],
                                seen[3],
                            )
            except Exception as exc:
                resolved_path = path.resolve()
                _RECOVERY_CHECKED_PATHS.pop(resolved_path, None)
                _EXTERNAL_GROWTH_SEEN.pop(resolved_path, None)
                if _is_disk_pressure_error(exc):
                    _pause_archive_for_disk_pressure(path, exc)
                    return
                logger.warning("Failed to append conversation archive record", exc_info=True)

    for path in grouped:
        _schedule_seal_of_closed_hours(path)


@contextlib.contextmanager
def _archive_append_guard(directory: Path) -> Generator[bool]:
    # Lock upgraded writers before reading the marker so enabling sealing cannot race their appends.
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_archive_file_lock(directory / _APPEND_LOCK_NAME))
        except OSError:
            if _automatic_sealing_enabled(directory):
                raise
            yield False
        else:
            yield _automatic_sealing_enabled(directory)


@contextlib.contextmanager
def archive_append_read_lock(directory: Path) -> Generator[bool]:
    """Hold the existing append lock without creating or writing it, when available."""
    if os.name == "nt":
        yield False
        return
    try:
        fd = os.open(directory / _APPEND_LOCK_NAME, os.O_RDONLY)
    except (FileNotFoundError, PermissionError):
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
        except OSError as exc:
            if exc.errno not in {errno.ENOSYS, errno.EOPNOTSUPP}:
                raise
            yield False
        else:
            yield True
    finally:
        os.close(fd)


@contextlib.contextmanager
def _archive_file_lock(path: Path) -> Generator[None]:
    # Keep the lock file in place: a waiter may already have opened its inode.
    fd = os.open(path, os.O_CREAT | os.O_RDWR, _ARCHIVE_FILE_MODE)
    try:
        if os.name == "nt":
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EACCES:
                        raise
                    time.sleep(0.05)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _serialized_record_size(record: Mapping[str, Any]) -> int:
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return len(line.encode("utf-8")) + 1


def _estimated_record_size(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 4
    if isinstance(value, int | float):
        return len(str(value))
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, bytes | bytearray | memoryview):
        return len(value)
    if isinstance(value, Mapping):
        return 2 + sum(_estimated_record_size(key) + _estimated_record_size(item) + 2 for key, item in value.items())
    if isinstance(value, list | tuple):
        return 2 + sum(_estimated_record_size(item) + 1 for item in value)
    return len(str(value).encode("utf-8"))


def _reserve_archive_queue_bytes(size: int) -> bool:
    global _WRITE_QUEUE_BYTES
    with _WRITE_QUEUE_BYTES_LOCK:
        if not _can_reserve_archive_queue_bytes(size):
            return False
        _WRITE_QUEUE_BYTES += size
        return True


def _reserve_archive_queue_bytes_blocking(size: int) -> None:
    global _WRITE_QUEUE_BYTES
    with _WRITE_QUEUE_BYTES_CONDITION:
        while not _can_reserve_archive_queue_bytes(size):
            _WRITE_QUEUE_BYTES_CONDITION.wait(timeout=0.1)
        _WRITE_QUEUE_BYTES += size


def _can_reserve_archive_queue_bytes(size: int) -> bool:
    max_bytes = _archive_queue_max_bytes()
    if _WRITE_QUEUE_BYTES + size <= max_bytes:
        return True
    return size > max_bytes and _WRITE_QUEUE_BYTES == 0


def _release_archive_queue_bytes(size: int) -> None:
    global _WRITE_QUEUE_BYTES
    with _WRITE_QUEUE_BYTES_CONDITION:
        _WRITE_QUEUE_BYTES = max(0, _WRITE_QUEUE_BYTES - size)
        _WRITE_QUEUE_BYTES_CONDITION.notify_all()


def _archive_queue_max_bytes() -> int:
    configured = getattr(get_settings(), "conversation_archive_queue_max_bytes", _WRITE_QUEUE_MAX_BYTES)
    return max(1, int(configured))


def _archive_backpressure_warning_state() -> tuple[bool, int]:
    global _BACKPRESSURE_LAST_WARNING_AT, _BACKPRESSURE_SUPPRESSED_WARNINGS
    now = time.monotonic()
    with _BACKPRESSURE_WARNING_LOCK:
        if now - _BACKPRESSURE_LAST_WARNING_AT >= _BACKPRESSURE_WARNING_INTERVAL_SECONDS:
            suppressed = _BACKPRESSURE_SUPPRESSED_WARNINGS
            _BACKPRESSURE_SUPPRESSED_WARNINGS = 0
            _BACKPRESSURE_LAST_WARNING_AT = now
            return True, suppressed
        _BACKPRESSURE_SUPPRESSED_WARNINGS += 1
        return False, 0


def _write_gzip_jsonl_record(path: Path, record: Mapping[str, Any]) -> None:
    _write_gzip_jsonl_records(path, [record])


def _write_gzip_jsonl_records(path: Path, records: list[Mapping[str, Any]]) -> None:
    if not records:
        return
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, _ARCHIVE_FILE_MODE)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != _ARCHIVE_FILE_MODE:
            os.fchmod(fd, _ARCHIVE_FILE_MODE)
        with os.fdopen(fd, "ab") as fh:
            fd = -1
            with gzip.open(fh, "at", encoding="utf-8") as gzip_fh:
                for record in records:
                    json.dump(record, gzip_fh, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                    gzip_fh.write("\n")
    finally:
        if fd >= 0:
            os.close(fd)


def _archive_disk_pressure_active() -> bool:
    with _DISK_PRESSURE_LOCK:
        return time.monotonic() < _DISK_PRESSURE_PAUSED_UNTIL


def _pause_archive_for_disk_pressure(path: Path, exc: BaseException) -> None:
    global _DISK_PRESSURE_LAST_WARNING_AT, _DISK_PRESSURE_PAUSED_UNTIL
    now = time.monotonic()
    with _DISK_PRESSURE_LOCK:
        _DISK_PRESSURE_PAUSED_UNTIL = max(_DISK_PRESSURE_PAUSED_UNTIL, now + _DISK_PRESSURE_PAUSE_SECONDS)
        should_warn = now - _DISK_PRESSURE_LAST_WARNING_AT >= _DISK_PRESSURE_WARNING_INTERVAL_SECONDS
        if should_warn:
            _DISK_PRESSURE_LAST_WARNING_AT = now

    if should_warn:
        logger.warning(
            "Conversation archive disk pressure detected; pausing archive writes",
            extra={
                "archive_file": str(path),
                "pause_seconds": _DISK_PRESSURE_PAUSE_SECONDS,
                "error": str(exc),
            },
        )


def _is_disk_pressure_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in {errno.ENOSPC, errno.EDQUOT}:
            return True
        message = str(current).lower()
        if (
            "no space left on device" in message
            or "disk quota exceeded" in message
            or "database or disk is full" in message
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _recover_corrupt_gzip_archive(path: Path, *, validate_growth: bool) -> bool:
    """Return whether a successful append can advance the validated boundary."""
    resolved_path = path.resolve()
    try:
        signature = _file_signature(path)
    except FileNotFoundError:
        _RECOVERY_CHECKED_PATHS.pop(resolved_path, None)
        _EXTERNAL_GROWTH_SEEN.pop(resolved_path, None)
        return True
    cached = _RECOVERY_CHECKED_PATHS.get(resolved_path)
    if cached == signature:
        _EXTERNAL_GROWTH_SEEN.pop(resolved_path, None)
        return True
    offset = 0
    if cached is not None and cached[:2] == signature[:2] and cached[2] < signature[2]:
        # A legacy peer may still be writing the suffix without the append lock; wait until growth is stable.
        if not validate_growth:
            now = time.time()
            seen = _EXTERNAL_GROWTH_SEEN.get(resolved_path)
            if seen is not None and seen[:3] == signature[:3]:
                since = seen[3]
            else:
                since = min(now, signature[3] / 1_000_000_000)
            if now - since < _SEAL_QUIET_SECONDS:
                _EXTERNAL_GROWTH_SEEN[resolved_path] = (signature[0], signature[1], signature[2], since)
                return False
        offset = cached[2]
    _RECOVERY_CHECKED_PATHS.pop(resolved_path, None)
    _EXTERNAL_GROWTH_SEEN.pop(resolved_path, None)
    if signature[2] == 0:
        return True
    zstd_target = _zstd_path(path)
    published_offset = published_gzip_offset(path, zstd_target, source_signature=signature)
    check_offset = max(offset, published_offset) if published_offset is not None else offset
    if check_offset >= signature[2]:
        readable = True
    else:
        readable = _gzip_archive_is_readable(path, offset=check_offset)
    if not validate_growth and _file_signature(path) != signature:
        # The read may have completed a member that was still partial when we took its signature.
        return False
    if readable:
        _RECOVERY_CHECKED_PATHS[resolved_path] = signature
        return True

    if not validate_growth and _file_signature(path) != signature:
        return False

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.corrupt-{timestamp}")
    recovered = path.with_name(f".{path.name}.recovered-{timestamp}")
    recovered_count = 0
    try:
        preserve_prefix = (
            published_offset if published_offset is not None and 0 < published_offset <= signature[2] else 0
        )
        with path.open("rb") as raw, recovered.open("wb") as target:
            if preserve_prefix:
                remaining = preserve_prefix
                while remaining > 0:
                    chunk = raw.read(min(_ZSTD_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise EOFError("Unexpected EOF while copying published gzip prefix")
                    target.write(chunk)
                    remaining -= len(chunk)
            with gzip.GzipFile(fileobj=raw, mode="rb") as source:
                while True:
                    try:
                        line = source.readline()
                    except (EOFError, gzip.BadGzipFile, zlib.error):
                        break
                    if not line:
                        break
                    target.write(gzip.compress(line))
                    recovered_count += 1
        path.replace(backup)
        recovered.replace(path)
        new_signature = _file_signature(path)
        if preserve_prefix:
            parsed = _parse_publish_marker(path)
            if parsed is not None:
                _source_id, target_id, prefix_hash = parsed
                _publish_marker(path).write_text(
                    json.dumps(
                        [
                            [new_signature[1], preserve_prefix, new_signature[3]],
                            target_id,
                            *([prefix_hash] if prefix_hash is not None else []),
                        ]
                    ),
                    encoding="utf-8",
                )
        _RECOVERY_CHECKED_PATHS[resolved_path] = new_signature
        logger.warning(
            "Recovered readable conversation archive prefix from corrupt gzip file",
            extra={
                "archive_file": str(path),
                "backup_file": str(backup),
                "recovered_records": recovered_count,
            },
        )
        return True
    except Exception:
        recovered.unlink(missing_ok=True)
        logger.warning("Failed to recover corrupt conversation archive gzip", exc_info=True)
        return False


def _gzip_archive_is_readable(path: Path, *, offset: int = 0) -> bool:
    try:
        with path.open("rb") as raw:
            raw.seek(offset)
            with gzip.GzipFile(fileobj=raw, mode="rb") as fh:
                for _chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    pass
    except (EOFError, gzip.BadGzipFile, zlib.error):
        return False
    return True


def _automatic_sealing_enabled(directory: Path) -> bool:
    # Enable only after every writer sharing this directory honors the append lock.
    try:
        return (directory / _SEAL_OPT_IN_NAME).is_file()
    except OSError:
        return False


def _runtime_sealing_enabled(directory: Path) -> bool:
    return archive_enabled() and _automatic_sealing_enabled(directory)


def _schedule_seal_of_closed_hours(active_path: Path, *, retry: bool = False) -> None:
    """Seal closed hours in the background, once per hour rollover of ``active_path``.

    Retry a rollover if another pass holds the lock. Quiet-period retries bypass
    rollover suppression so an idle hour can seal without a further write.
    """
    directory = active_path.parent
    if not _runtime_sealing_enabled(directory):
        _SEALED_UP_TO.pop(directory, None)
        return
    previous_name = _SEALED_UP_TO.get(directory)
    candidate_stem = active_path.name.removesuffix(_GZIP_SUFFIX)
    if (
        previous_name is not None
        and is_hourly_archive_stem(previous_name.removesuffix(_GZIP_SUFFIX))
        and (not is_hourly_archive_stem(candidate_stem) or active_path.name < previous_name)
    ):
        effective_path = directory / previous_name
        force_scan = True
    else:
        effective_path = active_path
        force_scan = retry
    if not force_scan and previous_name == effective_path.name:
        return
    if not _SEAL_LOCK.acquire(blocking=False):
        _arm_seal_retry(effective_path, _SEAL_RETRY_SLACK_SECONDS, retry=force_scan)
        return
    _SEALED_UP_TO[directory] = effective_path.name

    def run() -> None:
        retry_in: float | None = None
        try:
            if not _runtime_sealing_enabled(directory):
                return
            _sealed, retry_in = _seal_pass(
                directory,
                active_stem=effective_path.name.removesuffix(_GZIP_SUFFIX),
                quiet_seconds=_SEAL_QUIET_SECONDS,
                require_opt_in=True,
            )
        except Exception:
            logger.warning("Failed to seal closed conversation archive hours", exc_info=True)
        finally:
            if not _runtime_sealing_enabled(directory):
                _SEALED_UP_TO.pop(directory, None)
            _SEAL_LOCK.release()
        if retry_in is not None:
            _arm_seal_retry(effective_path, retry_in + _SEAL_RETRY_SLACK_SECONDS)

    try:
        threading.Thread(target=run, name="conversation-archive-sealer", daemon=True).start()
    except Exception:
        if previous_name is None:
            _SEALED_UP_TO.pop(directory, None)
        else:
            _SEALED_UP_TO[directory] = previous_name
        _SEAL_LOCK.release()
        logger.warning("Failed to start conversation archive sealer thread", exc_info=True)


def _arm_seal_retry(active_path: Path, delay: float, *, retry: bool = True) -> None:
    if not _runtime_sealing_enabled(active_path.parent):
        return
    key = (active_path, retry)
    with _SEAL_RETRY_LOCK:
        if key in _PENDING_SEAL_RETRIES:
            return
        _PENDING_SEAL_RETRIES.add(key)

    def run() -> None:
        with _SEAL_RETRY_LOCK:
            _PENDING_SEAL_RETRIES.discard(key)
        _schedule_seal_of_closed_hours(active_path, retry=retry)

    try:
        timer = threading.Timer(delay, run)
        timer.daemon = True
        timer.start()
    except Exception:
        with _SEAL_RETRY_LOCK:
            _PENDING_SEAL_RETRIES.discard(key)
        logger.warning("Failed to start conversation archive seal retry timer", exc_info=True)


def seal_closed_archive_hours(directory: Path, *, active_stem: str, quiet_seconds: float | None = None) -> int:
    """Re-encode closed hourly ``.jsonl.gz`` files as ``.jsonl.zst``; return the count sealed."""
    sealed, _retry_in = _seal_pass(
        directory,
        active_stem=active_stem,
        quiet_seconds=_SEAL_QUIET_SECONDS if quiet_seconds is None else quiet_seconds,
    )
    return sealed


def is_hourly_archive_stem(stem: str) -> bool:
    try:
        hour = datetime.strptime(stem, _HOUR_STEM_FORMAT)
    except ValueError:
        return False
    return hour.strftime(_HOUR_STEM_FORMAT) == stem


def _seal_pass(
    directory: Path, *, active_stem: str, quiet_seconds: float, require_opt_in: bool = False
) -> tuple[int, float | None]:
    """One sealing scan; also return seconds until the soonest quiet-period skip becomes eligible."""
    if require_opt_in and not _runtime_sealing_enabled(directory):
        return 0, None
    sealed = 0
    retry_in: float | None = None
    now = time.time()
    for path in sorted(directory.glob(f"*{_GZIP_SUFFIX}")):
        stem = path.name.removesuffix(_GZIP_SUFFIX)
        if not is_hourly_archive_stem(stem) or stem >= active_stem:
            continue
        try:
            signature = _file_signature(path)
        except FileNotFoundError:
            continue
        if _UNSEALABLE.get(path) == signature:
            continue
        _UNSEALABLE.pop(path, None)
        idle = now - signature[3] / 1_000_000_000
        if idle < quiet_seconds:
            remaining = quiet_seconds - idle
            retry_in = remaining if retry_in is None else min(retry_in, remaining)
            continue
        did_seal, changed_delay = _seal_gzip_archive_locked(
            path, quiet_seconds=quiet_seconds, require_opt_in=require_opt_in
        )
        if did_seal:
            sealed += 1
        if changed_delay is not None:
            retry_in = changed_delay if retry_in is None else min(retry_in, changed_delay)
    return sealed, retry_in


def _file_signature(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _zstd_path(path: Path) -> Path:
    return path.with_name(path.name.removesuffix(_GZIP_SUFFIX) + _ZSTD_SUFFIX)


def _publish_marker(path: Path) -> Path:
    return path.with_name(f".{path.name}.published")


def _stream_sha256(raw: IO[bytes], *, limit: int) -> str:
    digest = hashlib.sha256()
    remaining = limit
    while remaining > 0:
        chunk = raw.read(min(_ZSTD_CHUNK_BYTES, remaining))
        if not chunk:
            raise EOFError("Unexpected EOF while hashing published gzip prefix")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def _parse_publish_marker(path: Path) -> tuple[list[int], list[int], str | None] | None:
    try:
        payload = json.loads(_publish_marker(path).read_bytes())
    except (FileNotFoundError, ValueError, OSError):
        return None
    if not isinstance(payload, list) or len(payload) not in {2, 3}:
        return None
    source_version, target_version = payload[0], payload[1]
    prefix_hash = payload[2] if len(payload) == 3 else None
    if prefix_hash is not None and not isinstance(prefix_hash, str):
        return None
    if not all(
        isinstance(version, list) and len(version) in {3, 4} and all(isinstance(item, int) for item in version)
        for version in (source_version, target_version)
    ):
        return None
    source_id = source_version[1:] if len(source_version) == 4 else source_version
    target_id = target_version[1:] if len(target_version) == 4 else target_version
    return source_id, target_id, prefix_hash


def published_gzip_offset(
    path: Path,
    target: Path,
    *,
    source_signature: tuple[int, int, int, int] | None = None,
    target_signature: tuple[int, int, int, int] | None = None,
    source_stream: IO[bytes] | None = None,
) -> int | None:
    """Return the compressed byte offset of ``path`` already incorporated into ``target``, if any."""
    parsed = _parse_publish_marker(path)
    if parsed is None:
        return None
    source_id, target_id, prefix_hash = parsed
    try:
        src_sig = source_signature if source_signature is not None else _file_signature(path)
        tgt_sig = target_signature if target_signature is not None else _file_signature(target)
    except FileNotFoundError:
        return None
    if list(tgt_sig[1:]) != target_id:
        return None
    if list(src_sig[1:]) == source_id:
        return src_sig[2]
    if prefix_hash is not None and src_sig[1] == source_id[0] and src_sig[2] >= source_id[1]:
        try:
            if source_stream is not None:
                source_stream.seek(0)
                actual_hash = _stream_sha256(source_stream, limit=source_id[1])
                source_stream.seek(0)
            else:
                with path.open("rb") as raw:
                    actual_hash = _stream_sha256(raw, limit=source_id[1])
        except (OSError, EOFError):
            return None
        if actual_hash == prefix_hash:
            return source_id[1]
    return None


def gzip_is_published(path: Path, target: Path) -> bool:
    """Check whether a published zstd file already contains this exact late gzip file."""
    try:
        return published_gzip_offset(path, target) == _file_signature(path)[2]
    except FileNotFoundError:
        return False


def _recover_published_gzip(path: Path, target: Path, *, require_opt_in: bool = False) -> bool:
    try:
        source_size = _file_signature(path)[2]
    except FileNotFoundError:
        return False
    offset = published_gzip_offset(path, target)
    if offset is not None and offset < source_size:
        # Later appends sit after the incorporated prefix; keep both the file and marker until merged.
        return False
    published = offset is not None
    if require_opt_in and not _automatic_sealing_enabled(path.parent):
        return False
    if published:
        path.unlink()
    _publish_marker(path).unlink(missing_ok=True)
    return published


def _read_exact(reader: Any, size: int) -> bytes:
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = reader.read(remaining)
        if not chunk:
            break
        parts.append(chunk)
        remaining -= len(chunk)
    return b"".join(parts)


def _complete_zstd_stream_chunks(raw: IO[bytes]) -> Generator[bytes]:
    # Small compressed chunks bound the output allocation even for RLE blocks.
    dctx = zstandard.ZstdDecompressor()
    decoder = dctx.decompressobj()
    complete = False
    while compressed := raw.read(1024):
        while compressed:
            if complete:
                decoder = dctx.decompressobj()
            output = decoder.decompress(compressed)
            complete = decoder.eof
            compressed = decoder.unused_data
            if output:
                yield output
    if not complete:
        raise zstandard.ZstdError("Incomplete zstd frame")


def _complete_zstd_chunks(path: Path) -> Generator[bytes]:
    with path.open("rb") as raw:
        yield from _complete_zstd_stream_chunks(raw)


def zstd_stream_prefix_len_of_gzip(gz: gzip.GzipFile, raw: IO[bytes]) -> int | None:
    """Return decompressed byte length of ``raw`` if it is a leading prefix of ``gz``; else ``None``."""
    matches = True
    total = 0
    for expected in _complete_zstd_stream_chunks(raw):
        total += len(expected)
        if matches and _read_exact(gz, len(expected)) != expected:
            matches = False
    return total if matches else None


def zstd_stream_is_prefix_of_gzip(gz: gzip.GzipFile, raw: IO[bytes]) -> bool:
    """Compare open streams without closing them, validating all zstd frames."""
    return zstd_stream_prefix_len_of_gzip(gz, raw) is not None


def zstd_is_prefix_of_gzip(gzip_path: Path, zstd_path: Path) -> bool:
    """Whether the decompressed ``zstd_path`` content is a leading prefix of the decompressed ``gzip_path``.

    Both files present for one hour means either an interrupted format switch
    (the gzip holds everything the zstd holds, so the zstd is a prefix of it) or
    late appends that recreated the gzip after sealing (disjoint content that
    must be kept as well). Raises ``zstandard.ZstdError`` / gzip errors when a
    file is unreadable; callers then keep both files.
    """
    with gzip.open(gzip_path, "rb") as gz, zstd_path.open("rb") as raw:
        return zstd_stream_is_prefix_of_gzip(gz, raw)


def seal_gzip_archive(path: Path) -> bool:
    """Seal one hour, excluding other sealers in the same archive directory."""
    sealed, _retry_in = _seal_gzip_archive_locked(path, quiet_seconds=0)
    return sealed


def _seal_gzip_archive_locked(
    path: Path, *, quiet_seconds: float, require_opt_in: bool = False
) -> tuple[bool, float | None]:
    try:
        with _archive_file_lock(path.parent / _SEAL_LOCK_NAME):
            return _seal_gzip_archive(path, quiet_seconds=quiet_seconds, require_opt_in=require_opt_in)
    except FileNotFoundError:
        return False, None
    except OSError:
        logger.warning("Failed to seal conversation archive file", extra={"archive_file": str(path)}, exc_info=True)
        return False, None


def _quiet_time_remaining(signature: tuple[int, int, int, int], quiet_seconds: float) -> float:
    return max(0.0, quiet_seconds - (time.time() - signature[3] / 1_000_000_000))


def _seal_gzip_archive(path: Path, *, quiet_seconds: float, require_opt_in: bool = False) -> tuple[bool, float | None]:
    target = _zstd_path(path)
    staging_prefix = f".{target.name}.seal-"
    partial: Path | None = None
    write_lock = path.parent / _APPEND_LOCK_NAME
    source_signature: tuple[int, int, int, int] | None = None
    published_offset: int | None = None
    try:
        with _archive_file_lock(write_lock):
            if require_opt_in and not _runtime_sealing_enabled(path.parent):
                return False, None
            source_signature = _file_signature(path)
            remaining = _quiet_time_remaining(source_signature, quiet_seconds)
            if remaining > 0:
                return False, remaining
            if require_opt_in and not _runtime_sealing_enabled(path.parent):
                return False, None
            if _recover_published_gzip(path, target, require_opt_in=require_opt_in):
                return True, None
            published_offset = published_gzip_offset(path, target, source_signature=source_signature)
        # Only the process holding the sealer lock can own a staging file here.
        for abandoned in path.parent.glob(f"{staging_prefix}*.partial"):
            abandoned.unlink(missing_ok=True)
        target_signature: tuple[int, int, int, int] | None = None
        keep_target_content = False
        if target.exists():
            if published_offset is not None:
                keep_target_content = True
            else:
                try:
                    keep_target_content = not zstd_is_prefix_of_gzip(path, target)
                except zstandard.ZstdError:
                    logger.warning(
                        "Cannot reconcile conversation archive gzip with existing zstd; keeping both",
                        extra={"archive_file": str(path)},
                    )
                    return False, None
            target_signature = _file_signature(target)
        source_digest = hashlib.sha256()
        params = zstandard.ZstdCompressionParameters.from_level(
            _ZSTD_LEVEL, window_log=_ZSTD_WINDOW_LOG, enable_ldm=True, threads=_ZSTD_THREADS
        )
        compressor = zstandard.ZstdCompressor(compression_params=params)
        fd, staging_name = tempfile.mkstemp(prefix=staging_prefix, suffix=".partial", dir=path.parent)
        partial = Path(staging_name)
        with os.fdopen(fd, "wb") as out:
            if keep_target_content:
                with target.open("rb") as existing:
                    shutil.copyfileobj(existing, out, _ZSTD_CHUNK_BYTES)
                with (
                    target.open("rb") as existing,
                    zstandard.ZstdDecompressor().stream_reader(existing, read_across_frames=True) as reader,
                ):
                    for chunk in iter(lambda: reader.read(_ZSTD_CHUNK_BYTES), b""):
                        source_digest.update(chunk)
            with contextlib.ExitStack() as source_stack:
                if published_offset:
                    raw_source = source_stack.enter_context(path.open("rb"))
                    raw_source.seek(published_offset)
                    source: Any = source_stack.enter_context(gzip.GzipFile(fileobj=raw_source, mode="rb"))
                else:
                    source = source_stack.enter_context(gzip.open(path, "rb"))
                with compressor.stream_writer(out, closefd=False) as writer:
                    for chunk in iter(lambda: source.read(_ZSTD_CHUNK_BYTES), b""):
                        source_digest.update(chunk)
                        writer.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if _zstd_content_digest(partial) != source_digest.hexdigest():
            logger.warning(
                "Sealed conversation archive failed verification; keeping gzip file", extra={"archive_file": str(path)}
            )
            return False, None
        with _archive_file_lock(write_lock):
            current_signature = _file_signature(path)
            unchanged = current_signature == source_signature and (
                _file_signature(target) == target_signature if target_signature is not None else not target.exists()
            )
            if not unchanged:
                logger.info(
                    "Conversation archive changed while sealing; keeping gzip file", extra={"archive_file": str(path)}
                )
                if current_signature != source_signature:
                    return False, _quiet_time_remaining(current_signature, quiet_seconds)
                return False, None
            if require_opt_in and not _runtime_sealing_enabled(path.parent):
                return False, None
            if keep_target_content:
                # If the process exits after replace but before unlink, do not merge the same gzip again.
                with path.open("rb") as raw_source:
                    source_prefix_sha256 = _stream_sha256(raw_source, limit=source_signature[2])
                _publish_marker(path).write_text(
                    json.dumps([list(source_signature[1:]), list(_file_signature(partial)[1:]), source_prefix_sha256]),
                    encoding="utf-8",
                )
            partial.replace(target)
            path.unlink()
            if keep_target_content:
                _publish_marker(path).unlink()
        return True, None
    except (EOFError, gzip.BadGzipFile, zlib.error):
        # Encoding can observe a peer's unfinished member before the final signature check.
        with _archive_file_lock(write_lock):
            try:
                current_signature = _file_signature(path)
            except FileNotFoundError:
                return False, None
            if current_signature != source_signature:
                return False, _quiet_time_remaining(current_signature, quiet_seconds)
            _UNSEALABLE[path] = current_signature
        logger.warning("Cannot seal unreadable conversation archive file", extra={"archive_file": str(path)})
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("Failed to seal conversation archive file", extra={"archive_file": str(path)}, exc_info=True)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
    return False, None


def _zstd_content_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for chunk in _complete_zstd_chunks(path):
        digest.update(chunk)
    return digest.hexdigest()


def _stop_writer() -> None:
    thread = _WRITER_THREAD
    if thread is None:
        return
    _WRITE_QUEUE.join()
    _WRITE_QUEUE.put(None)
    thread.join()


def _redact_header_value(key: str, value: object) -> str:
    lowered = key.lower()
    normalized = lowered.replace("_", "-")
    if normalized in _SENSITIVE_HEADER_NAMES or normalized.endswith("-api-key") or "token" in normalized:
        return _REDACTED
    return str(value)


atexit.register(_stop_writer)
