from __future__ import annotations

import errno
import gzip
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
import zstandard

from app.core import conversation_archive
from app.modules.conversation_archive import service as conversation_archive_service

pytestmark = pytest.mark.unit


def _write_gzip_members(path: Path, requests: list[str]) -> bytes:
    """Write one gzip member per record, as the batched writer does."""
    content = b""
    for request_id in requests:
        line = (
            json.dumps({"request_id": request_id, "direction": "codex_to_server", "payload": "x" * 200}) + "\n"
        ).encode()
        with gzip.open(path, "ab") as fh:
            fh.write(line)
        content += line
    return content


def _age(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _zstd_bytes(path: Path) -> bytes:
    with path.open("rb") as fh:
        return zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True).read()


def test_seal_reencodes_closed_hour_and_removes_gzip(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    content = _write_gzip_members(source, ["req_1", "req_2", "req_3"])
    _age(source, 3600)

    sealed = conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11")

    assert sealed == 1
    assert not source.exists()
    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == content
    assert list(tmp_path.glob(".*partial")) == []


def test_seal_skips_active_recent_and_future_hours(tmp_path: Path) -> None:
    active = tmp_path / "2026-04-29T11.jsonl.gz"
    recent = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(active, ["a"])
    _write_gzip_members(recent, ["b"])
    _age(active, 3600)

    sealed = conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11")

    assert sealed == 0
    assert active.exists()
    assert recent.exists()
    assert list(tmp_path.glob("*.zst")) == []


def test_seal_keeps_gzip_when_verification_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_1"])
    monkeypatch.setattr(conversation_archive, "_zstd_content_digest", lambda _path: "0" * 64)

    assert conversation_archive.seal_gzip_archive(source) is False

    assert source.exists()
    assert list(tmp_path.glob("*.zst")) == []
    assert list(tmp_path.glob(".*partial")) == []


def test_seal_keeps_corrupt_gzip_untouched(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_1"])
    with source.open("ab") as fh:
        fh.write(b"\x1f\x8b\x08truncated-member")
    original = source.read_bytes()
    _age(source, 3600)

    assert conversation_archive.seal_gzip_archive(source) is False

    assert source.read_bytes() == original
    assert list(tmp_path.glob("*.zst")) == []
    assert list(tmp_path.glob(".*partial")) == []
    assert source in conversation_archive._UNSEALABLE
    assert conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11") == 0
    conversation_archive._UNSEALABLE.pop(source)


def test_seal_does_not_overwrite_existing_zstd_file(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_late"])
    existing = tmp_path / "2026-04-29T10.jsonl.zst"
    existing.write_bytes(b"sealed")

    assert conversation_archive.seal_gzip_archive(source) is False

    assert source.exists()
    assert existing.read_bytes() == b"sealed"


def test_hour_rollover_schedules_one_background_seal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    calls: list[tuple[Path, str]] = []
    scheduled: list[Callable[[], None]] = []
    marker = tmp_path / ".enable-zstd-sealing"
    active = tmp_path / "2026-04-29T11.jsonl.gz"
    monkeypatch.setattr(
        conversation_archive.threading,
        "Thread",
        lambda *, target, **_kwargs: SimpleNamespace(start=lambda: scheduled.append(target)),
    )

    def record_pass(
        directory: Path, *, active_stem: str, quiet_seconds: float, require_opt_in: bool
    ) -> tuple[int, None]:
        assert require_opt_in
        calls.append((directory, active_stem))
        return 0, None

    monkeypatch.setattr(conversation_archive, "_seal_pass", record_pass)
    monkeypatch.setattr(conversation_archive, "_SEALED_UP_TO", {})

    conversation_archive._schedule_seal_of_closed_hours(active)
    assert not marker.exists()
    assert not scheduled
    marker.mkdir()
    conversation_archive._schedule_seal_of_closed_hours(active)
    assert not scheduled
    marker.rmdir()

    marker.touch()
    conversation_archive._schedule_seal_of_closed_hours(active)
    assert len(scheduled) == 1
    scheduled.pop()()
    conversation_archive._schedule_seal_of_closed_hours(active)
    assert not scheduled

    assert calls == [(tmp_path, "2026-04-29T11")]


def test_runtime_seal_does_not_publish_after_opt_in_is_revoked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    content = _write_gzip_members(source, ["original"])
    _age(source, 3600)
    marker = tmp_path / ".enable-zstd-sealing"
    marker.touch()
    digest = conversation_archive._zstd_content_digest

    def revoke_before_switch(path: Path) -> str:
        result = digest(path)
        marker.unlink()
        return result

    monkeypatch.setattr(conversation_archive, "_zstd_content_digest", revoke_before_switch)
    monkeypatch.setattr(
        conversation_archive.threading, "Thread", lambda *, target, **_kwargs: SimpleNamespace(start=target)
    )
    conversation_archive._schedule_seal_of_closed_hours(tmp_path / "2026-04-29T11.jsonl.gz")

    assert not marker.exists()
    assert gzip.decompress(source.read_bytes()) == content
    assert not list(tmp_path.glob("*.zst"))
    assert not list(tmp_path.glob(".*partial"))


def test_reader_reads_gzip_and_zstd_hours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        conversation_archive_service,
        "get_settings",
        lambda: SimpleNamespace(conversation_archive_dir=tmp_path),
    )
    gzip_path = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(gzip_path, ["req_gz"])
    sealed_path = tmp_path / "2026-04-29T09.jsonl.gz"
    _write_gzip_members(sealed_path, ["req_zst_1", "req_zst_2"])
    assert conversation_archive.seal_gzip_archive(sealed_path)

    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert [(r["request_id"], r["_archive_file"]) for r in page.records] == [
        ("req_zst_1", "2026-04-29T09.jsonl.zst"),
        ("req_zst_2", "2026-04-29T09.jsonl.zst"),
        ("req_gz", "2026-04-29T10.jsonl.gz"),
    ]

    by_name = conversation_archive_service.read_archive_records(
        filename="2026-04-29T09.jsonl.zst", limit=10, offset=0, request_id="req_zst_2"
    )
    assert by_name.total == 1

    by_time = conversation_archive_service.read_archive_records(
        filename=None,
        limit=10,
        offset=0,
        requested_at=datetime(2026, 4, 29, 9, 30, tzinfo=UTC),
    )
    assert {r["request_id"] for r in by_time.records} == {"req_zst_1", "req_zst_2", "req_gz"}


def test_reader_skips_truncated_zstd_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        conversation_archive_service,
        "get_settings",
        lambda: SimpleNamespace(conversation_archive_dir=tmp_path),
    )
    (tmp_path / "2026-04-29T09.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd not a frame")

    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)

    assert page.records == []


def test_seal_keeps_gzip_appended_while_sealing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_1"])
    original_digest = conversation_archive._zstd_content_digest

    def append_during_seal(path: Path) -> str:
        # A queued append lands after the sealer read the source, before the swap.
        _write_gzip_members(source, ["req_late"])
        return original_digest(path)

    monkeypatch.setattr(conversation_archive, "_zstd_content_digest", append_during_seal)

    assert conversation_archive.seal_gzip_archive(source) is False

    assert source.exists()
    with gzip.open(source, "rb") as fh:
        assert b"req_late" in fh.read()
    assert not (tmp_path / "2026-04-29T10.jsonl.zst").exists()
    assert list(tmp_path.glob(".*partial")) == []

    monkeypatch.setattr(conversation_archive, "_zstd_content_digest", original_digest)
    assert conversation_archive.seal_gzip_archive(source) is True
    assert b"req_late" in _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst")


def test_interrupted_switch_reader_reads_one_and_recovery_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        conversation_archive_service,
        "get_settings",
        lambda: SimpleNamespace(conversation_archive_dir=tmp_path),
    )
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    content = _write_gzip_members(source, ["req_1", "req_2"])
    # Crash between replace(target) and unlink(source): both formats hold the same records.
    (tmp_path / "2026-04-29T10.jsonl.zst").write_bytes(zstandard.ZstdCompressor().compress(content))
    _age(source, 3600)

    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert [r["request_id"] for r in page.records] == ["req_1", "req_2"]

    assert conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11") == 1

    assert not source.exists()
    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == content
    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert [r["request_id"] for r in page.records] == ["req_1", "req_2"]


def test_late_gzip_after_seal_is_read_and_merged_not_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        conversation_archive_service,
        "get_settings",
        lambda: SimpleNamespace(conversation_archive_dir=tmp_path),
    )
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    sealed = _write_gzip_members(source, ["req_1"])
    assert conversation_archive.seal_gzip_archive(source)
    late = _write_gzip_members(source, ["req_late"])

    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert sorted(r["request_id"] for r in page.records) == ["req_1", "req_late"]

    assert conversation_archive.seal_gzip_archive(source) is True
    assert not source.exists()
    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == sealed + late


def test_quiet_period_file_is_sealed_on_a_later_pass_without_new_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    (tmp_path / ".enable-zstd-sealing").touch()
    content = _write_gzip_members(source, ["req_1"])
    callbacks: list[Callable[[], None]] = []
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    monkeypatch.setattr(conversation_archive, "_SEALED_UP_TO", {})
    monkeypatch.setattr(conversation_archive, "_PENDING_SEAL_RETRIES", set())
    monkeypatch.setattr(conversation_archive, "_SEAL_QUIET_SECONDS", 300.0)
    monkeypatch.setattr(
        conversation_archive.threading, "Thread", lambda *, target, **_kwargs: SimpleNamespace(start=target)
    )
    monkeypatch.setattr(
        conversation_archive.threading,
        "Timer",
        lambda _, callback: SimpleNamespace(start=lambda: callbacks.append(callback)),
    )
    target = tmp_path / "2026-04-29T10.jsonl.zst"
    conversation_archive._schedule_seal_of_closed_hours(tmp_path / "2026-04-29T11.jsonl.gz")
    assert len(callbacks) == 1
    assert source.exists() and not target.exists()

    _age(source, 3600)
    callbacks.pop()()
    assert not source.exists()
    assert _zstd_bytes(target) == content


_CHILD = """
import os
import sys
from pathlib import Path
from app.core import conversation_archive as archive

action, name, *ready = sys.argv[1:]
path = Path(name)
archive._schedule_seal_of_closed_hours = lambda *_: None
if action == 'crash':
    archive._zstd_content_digest = lambda _: os._exit(73)
elif action == 'crash_after_publish':
    unlink = Path.unlink
    def exit_before_unlink(self, *args, **kwargs):
        if self == path:
            os._exit(73)
        return unlink(self, *args, **kwargs)
    Path.unlink = exit_before_unlink

if ready:
    Path(ready[0]).touch()
if action == 'append':
    archive._append_record(path, {'request_id': 'req_late'})
else:
    assert archive.seal_gzip_archive(path)
"""


def _wait_child(child: subprocess.Popen[bytes], timeout: float = 15) -> int:
    try:
        return child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Only stop the PID emitted by the fixture.
        if child.poll() is None:
            os.kill(child.pid, signal.SIGTERM)
        child.wait(timeout=5)
        raise


@pytest.mark.parametrize("action", ["seal", "append"])
def test_archive_switch_excludes_other_processes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    (tmp_path / ".enable-zstd-sealing").touch()
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    content = _write_gzip_members(source, ["req_1"])
    other = tmp_path / "2026-04-29T09.jsonl.gz" if action == "seal" else source
    if action == "seal":
        _write_gzip_members(other, ["req_other"])
    replace = Path.replace
    children: list[subprocess.Popen[bytes]] = []

    def check_competing_process(self: Path, target: Path) -> Path:
        ready = tmp_path / "child.ready"
        child = subprocess.Popen([sys.executable, "-c", _CHILD, action, str(other), str(ready)])
        children.append(child)
        print(f"archive {action} process PID {child.pid}")
        deadline = time.monotonic() + 10
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if not ready.exists():
            _wait_child(child, timeout=0)
            pytest.fail("Archive child exited before signaling readiness")
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0.5)
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", check_competing_process)
    try:
        assert conversation_archive.seal_gzip_archive(source)
    finally:
        for child in children:
            assert _wait_child(child) == 0

    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == content
    if action == "seal":
        assert not other.exists()
        assert b"req_other" in _zstd_bytes(tmp_path / "2026-04-29T09.jsonl.zst")
    else:
        assert gzip.decompress(source.read_bytes()) == b'{"request_id":"req_late"}\n'


def _crash_sealer(action: str, source: Path) -> None:
    with subprocess.Popen([sys.executable, "-c", _CHILD, action, str(source)]) as child:
        print(f"archive {action} process PID {child.pid}")
        assert _wait_child(child) == 73


def test_crashed_sealers_use_distinct_staging_files(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    target = tmp_path / "2026-04-29T10.jsonl.zst"
    content = _write_gzip_members(source, ["req_1"])
    staging_names = []
    for _ in range(2):
        _crash_sealer("crash", source)
        (staging,) = tmp_path.glob(".*partial")
        staging_names.append(staging.name)
        assert gzip.decompress(source.read_bytes()) == content
        assert not target.exists()
    assert staging_names[0] != staging_names[1]
    assert conversation_archive.seal_gzip_archive(source)
    assert _zstd_bytes(target) == content
    assert not source.exists()
    assert list(tmp_path.glob(".*partial")) == []


@pytest.mark.parametrize("opted_in", [True, False])
def test_merge_crash_after_publish_does_not_duplicate_late_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opted_in: bool
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    target = tmp_path / "2026-04-29T10.jsonl.zst"
    expected = _write_gzip_members(source, ["req_1"])
    assert conversation_archive.seal_gzip_archive(source)
    late = _write_gzip_members(source, ["req_late"])
    expected += late
    _crash_sealer("crash_after_publish", source)
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )
    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert [record["request_id"] for record in page.records] == ["req_1", "req_late"]

    if opted_in:
        (tmp_path / ".enable-zstd-sealing").touch()
    original_inode = source.stat().st_ino
    published_marker = conversation_archive._publish_marker(source)
    monkeypatch.setattr(conversation_archive, "_schedule_seal_of_closed_hours", lambda *_: None)
    conversation_archive._append_record(source, {"request_id": "req_after_crash"})
    if not opted_in:
        assert source.stat().st_ino == original_inode
        assert published_marker.is_file()
        assert gzip.decompress(source.read_bytes()) == late + b'{"request_id":"req_after_crash"}\n'
        assert _zstd_bytes(target) == expected
        page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
        assert [record["request_id"] for record in page.records] == ["req_1", "req_late", "req_after_crash"]
        by_gz = conversation_archive_service.read_archive_records(filename=source.name, limit=10, offset=0)
        assert [record["request_id"] for record in by_gz.records] == ["req_1", "req_late", "req_after_crash"]
        by_zst = conversation_archive_service.read_archive_records(filename=target.name, limit=10, offset=0)
        assert [record["request_id"] for record in by_zst.records] == ["req_1", "req_late", "req_after_crash"]
        assert conversation_archive.seal_gzip_archive(source)
        assert _zstd_bytes(target) == expected + b'{"request_id":"req_after_crash"}\n'
        assert not source.exists()
        assert not published_marker.exists()
        return
    assert conversation_archive.seal_gzip_archive(source)
    assert _zstd_bytes(target) == expected + b'{"request_id":"req_after_crash"}\n'
    assert not source.exists()


def test_seal_caps_compression_threads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_1"])
    from_level = zstandard.ZstdCompressionParameters.from_level
    threads_used: list[int] = []

    def record_thread_count(
        level: int, *, window_log: int, enable_ldm: bool, threads: int
    ) -> zstandard.ZstdCompressionParameters:
        threads_used.append(threads)
        return from_level(level, window_log=window_log, enable_ldm=enable_ldm, threads=threads)

    monkeypatch.setattr(zstandard, "ZstdCompressionParameters", SimpleNamespace(from_level=record_thread_count))
    assert conversation_archive.seal_gzip_archive(source)
    assert threads_used and all(0 <= threads <= 2 for threads in threads_used)


def test_rollover_during_an_active_seal_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    source = tmp_path / "2026-04-29T11.jsonl.gz"
    (tmp_path / ".enable-zstd-sealing").touch()
    content = _write_gzip_members(source, ["req_1"])
    _age(source, 3600)
    monkeypatch.setattr(conversation_archive, "_SEALED_UP_TO", {})
    monkeypatch.setattr(conversation_archive, "_SEAL_RETRY_SLACK_SECONDS", 0.05)
    sealed = Event()
    seal_pass = conversation_archive._seal_pass

    def notify_after_pass(
        directory: Path, *, active_stem: str, quiet_seconds: float, require_opt_in: bool
    ) -> tuple[int, float | None]:
        result = seal_pass(
            directory, active_stem=active_stem, quiet_seconds=quiet_seconds, require_opt_in=require_opt_in
        )
        sealed.set()
        return result

    monkeypatch.setattr(conversation_archive, "_seal_pass", notify_after_pass)
    with conversation_archive._SEAL_LOCK:
        conversation_archive._schedule_seal_of_closed_hours(tmp_path / "2026-04-29T12.jsonl.gz")
    assert sealed.wait(timeout=2)
    assert not source.exists()
    assert _zstd_bytes(tmp_path / "2026-04-29T11.jsonl.zst") == content


def test_sealer_reconsiders_a_replaced_unreadable_gzip(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    damaged = _write_gzip_members(source, ["req_1"])
    source.write_bytes(gzip.compress(damaged)[:-5])
    assert not conversation_archive.seal_gzip_archive(source)

    replacement = tmp_path / "replacement"
    recovered = _write_gzip_members(replacement, ["req_recovered"])
    _age(replacement, 3600)
    replacement.replace(source)
    assert conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11") == 1
    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == recovered


def test_append_recovers_recreated_corrupt_gzip_and_caches_own_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    monkeypatch.setattr(conversation_archive, "_schedule_seal_of_closed_hours", lambda _path: None)
    checks: list[tuple[Path, int]] = []
    readable = conversation_archive._gzip_archive_is_readable

    def count_checks(path: Path, *, offset: int) -> bool:
        checks.append((path, offset))
        return readable(path, offset=offset)

    monkeypatch.setattr(conversation_archive, "_gzip_archive_is_readable", count_checks)
    _write_gzip_members(source, ["original"])
    conversation_archive._append_record(source, {"request_id": "first"})
    conversation_archive._append_record(source, {"request_id": "second"})
    assert checks == [(source, 0)]
    old_source = tmp_path / "old-inode"
    os.link(source, old_source)
    assert conversation_archive.seal_gzip_archive(source)
    recovered = _write_gzip_members(source, ["recreated"])
    assert source.stat().st_ino != old_source.stat().st_ino
    with source.open("ab") as fh:
        fh.write(b"\x1f\x8b\x08truncated-member")
    conversation_archive._append_record(source, {"request_id": "after-recovery"})
    assert checks == [(source, 0), (source, 0)]
    assert gzip.decompress(source.read_bytes()) == recovered + b'{"request_id":"after-recovery"}\n'
    assert list(tmp_path.glob("*.corrupt-*"))


@pytest.mark.parametrize("partial_read", [False, True])
def test_append_during_seal_arms_scheduler_retry_without_rollover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial_read: bool
) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    (tmp_path / ".enable-zstd-sealing").touch()
    original = _write_gzip_members(source, ["original"])
    _age(source, 3600)
    active = tmp_path / "2026-04-29T11.jsonl.gz"
    retries: list[tuple[float, Callable[[], None]]] = []
    digest = conversation_archive._zstd_content_digest
    late: list[bytes] = []
    late_record = b'{"request_id":"late"}\n'
    late_member = gzip.compress(late_record)
    open_gzip = conversation_archive.gzip.open

    def open_with_partial_append(path, *args, **kwargs):
        if path == source:
            with source.open("ab") as peer:
                peer.write(late_member[:10])
            monkeypatch.setattr(conversation_archive.gzip, "open", open_gzip)
        return open_gzip(path, *args, **kwargs)

    def append_during_encoding(path: Path) -> str:
        late.append(_write_gzip_members(source, ["late"]))
        monkeypatch.setattr(conversation_archive, "_zstd_content_digest", digest)
        return digest(path)

    class ImmediateThread:
        def __init__(self, *, target: Callable[[], None], **_kwargs: object) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    class CapturedTimer:
        def __init__(self, delay: float, callback: Callable[[], None]) -> None:
            self.delay = delay
            self.callback = callback
            self.daemon = False

        def start(self) -> None:
            retries.append((self.delay, self.callback))

    monkeypatch.setattr(conversation_archive.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(conversation_archive.threading, "Timer", CapturedTimer)
    monkeypatch.setattr(conversation_archive, "_SEALED_UP_TO", {})
    monkeypatch.setattr(conversation_archive, "_PENDING_SEAL_RETRIES", set())
    monkeypatch.setattr(conversation_archive, "_SEAL_QUIET_SECONDS", 300.0)
    if partial_read:
        monkeypatch.setattr(conversation_archive.gzip, "open", open_with_partial_append)
    else:
        monkeypatch.setattr(conversation_archive, "_zstd_content_digest", append_during_encoding)

    conversation_archive._schedule_seal_of_closed_hours(active)
    assert len(retries) == 1 and retries[0][0] > 0
    assert source.exists()
    if partial_read:
        with source.open("ab") as peer:
            peer.write(late_member[10:])
        late.append(late_record)
    _age(source, 3600)
    retries[0][1]()
    assert not source.exists()
    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == original + late[0]


def test_unchanged_corrupt_gzip_does_not_schedule_retry(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(b"\x1f\x8b\x08truncated-member")
    _age(source, 3600)
    assert conversation_archive._seal_pass(tmp_path, active_stem="2026-04-29T11", quiet_seconds=300) == (0, None)
    assert conversation_archive._seal_pass(tmp_path, active_stem="2026-04-29T11", quiet_seconds=300) == (0, None)
    conversation_archive._UNSEALABLE.pop(source)


def test_review_truncated_zstd_keeps_both_files(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    late = _write_gzip_members(source, ["late"])
    target = tmp_path / "2026-04-29T10.jsonl.zst"
    damaged = zstandard.ZstdCompressor().compress(b"original" * 100)[:-1]
    target.write_bytes(damaged)

    assert not conversation_archive.seal_gzip_archive(source)
    assert target.read_bytes() == damaged
    assert gzip.decompress(source.read_bytes()) == late


def test_review_recovers_publication_with_a_different_mount_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    target = tmp_path / "2026-04-29T10.jsonl.zst"
    content = _write_gzip_members(source, ["original"])
    assert conversation_archive.seal_gzip_archive(source)
    content += _write_gzip_members(source, ["late"])
    _crash_sealer("crash_after_publish", source)
    signature = conversation_archive._file_signature

    def remounted(path: Path) -> tuple[int, int, int, int]:
        device, inode, size, mtime = signature(path)
        return device + 1, inode, size, mtime

    monkeypatch.setattr(conversation_archive, "_file_signature", remounted)
    assert conversation_archive.seal_gzip_archive(source)
    assert not source.exists()
    assert _zstd_bytes(target) == content


def test_review_pagination_order_survives_late_gzip_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["original"])
    assert conversation_archive.seal_gzip_archive(source)
    _write_gzip_members(source, ["late"])
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )

    first = conversation_archive_service.read_archive_records(filename=None, limit=1, offset=0)
    assert conversation_archive.seal_gzip_archive(source)
    second = conversation_archive_service.read_archive_records(filename=None, limit=1, offset=1)
    assert [first.records[0]["request_id"], second.records[0]["request_id"]] == ["original", "late"]


def test_review_scan_leaves_legacy_daily_gzip(tmp_path: Path) -> None:
    daily = tmp_path / "2026-04-29.jsonl.gz"
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(daily, ["legacy"])
    _write_gzip_members(source, ["hourly"])
    _age(daily, 3600)
    _age(source, 3600)

    assert conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11") == 1
    assert daily.exists()
    assert not source.exists()


def test_review_seals_after_conflicting_zstd_is_repaired(tmp_path: Path) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    late = _write_gzip_members(source, ["late"])
    _age(source, 3600)
    target = tmp_path / "2026-04-29T10.jsonl.zst"
    target.write_bytes(b"invalid zstd")
    assert conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11") == 0

    original = b'{"request_id":"original"}\n'
    target.write_bytes(zstandard.ZstdCompressor().compress(original))
    assert conversation_archive.seal_closed_archive_hours(tmp_path, active_stem="2026-04-29T11") == 1
    assert _zstd_bytes(target) == original + late


@pytest.mark.skipif(os.name == "nt", reason="Requires flock")
def test_gzip_recording_without_opt_in_does_not_require_flock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"

    def unsupported_flock(*_args: object) -> None:
        raise OSError(errno.EOPNOTSUPP, "flock unavailable")

    monkeypatch.setattr(conversation_archive.fcntl, "flock", unsupported_flock)
    conversation_archive._append_record(source, {"request_id": "unlocked"})
    assert gzip.decompress(source.read_bytes()) == b'{"request_id":"unlocked"}\n'
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )
    page = conversation_archive_service.read_archive_records(filename=source.name, limit=10, offset=0)
    assert [record["request_id"] for record in page.records] == ["unlocked"]

    (tmp_path / ".enable-zstd-sealing").touch()
    conversation_archive._append_record(source, {"request_id": "lock-required"})
    assert gzip.decompress(source.read_bytes()) == b'{"request_id":"unlocked"}\n'


def test_legacy_append_between_write_and_stat_keeps_validated_gzip_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    original = _write_gzip_members(source, ["original"])
    legacy = b'{"request_id":"legacy"}\n'
    member = gzip.compress(legacy)
    write = conversation_archive._write_gzip_jsonl_record

    def write_with_legacy_peer(path, record):
        write(path, record)
        with path.open("ab") as peer:
            peer.write(member[:10])

    monkeypatch.setattr(conversation_archive, "_write_gzip_jsonl_record", write_with_legacy_peer)
    conversation_archive._append_record(source, {"request_id": "upgrade"})
    with source.open("ab") as peer:
        peer.write(member[10:])

    monkeypatch.setattr(conversation_archive, "_write_gzip_jsonl_record", write)
    (tmp_path / ".enable-zstd-sealing").touch()
    conversation_archive._append_record(source, {"request_id": "opted-in"})
    assert not list(tmp_path.glob("*.corrupt-*"))
    assert gzip.decompress(source.read_bytes()) == (
        original + b'{"request_id":"upgrade"}\n' + legacy + b'{"request_id":"opted-in"}\n'
    )


def test_late_append_to_older_hour_uses_latest_observed_hour_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    (tmp_path / ".enable-zstd-sealing").touch()
    hour10 = tmp_path / "2026-04-29T10.jsonl.gz"
    hour11 = tmp_path / "2026-04-29T11.jsonl.gz"
    original = _write_gzip_members(hour10, ["req_10"])
    _write_gzip_members(hour11, ["req_11"])
    _age(hour10, 3600)
    _age(hour11, 3600)

    retries: list[tuple[float, Callable[[], None]]] = []

    class ImmediateThread:
        def __init__(self, *, target: Callable[[], None], **_kwargs: object) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    class CapturedTimer:
        def __init__(self, delay: float, callback: Callable[[], None]) -> None:
            self.delay = delay
            self.callback = callback
            self.daemon = False

        def start(self) -> None:
            retries.append((self.delay, self.callback))

    monkeypatch.setattr(conversation_archive.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(conversation_archive.threading, "Timer", CapturedTimer)
    monkeypatch.setattr(conversation_archive, "_SEALED_UP_TO", {})
    monkeypatch.setattr(conversation_archive, "_PENDING_SEAL_RETRIES", set())
    monkeypatch.setattr(conversation_archive, "_SEAL_QUIET_SECONDS", 300.0)

    conversation_archive._schedule_seal_of_closed_hours(hour11)
    assert not hour10.exists()
    assert hour11.exists()
    assert not retries

    late = _write_gzip_members(hour10, ["req_10_late"])
    conversation_archive._schedule_seal_of_closed_hours(hour10)
    assert conversation_archive._SEALED_UP_TO[tmp_path] == hour11.name
    assert len(retries) == 1 and retries[0][0] > 0
    assert hour10.exists()
    assert hour11.exists()

    _age(hour10, 3600)
    retries.pop()[1]()
    assert not hour10.exists()
    assert hour11.exists()
    assert _zstd_bytes(tmp_path / "2026-04-29T10.jsonl.zst") == original + late


@pytest.mark.skipif(os.name == "nt", reason="POSIX read lock permissions")
def test_reader_allows_inaccessible_lock_file_but_propagates_archive_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_zst"])
    assert conversation_archive.seal_gzip_archive(source)
    _write_gzip_members(source, ["req_gz"])
    (tmp_path / ".archive-write.lock").touch()

    open_fd = os.open

    def deny_lock_open(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, *args, **kwargs):
        if Path(os.fsdecode(path)).name == ".archive-write.lock":
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return open_fd(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_lock_open)
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )

    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert [record["request_id"] for record in page.records] == ["req_zst", "req_gz"]

    def deny_archive_open(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, *args, **kwargs):
        if Path(os.fsdecode(path)) == source:
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return open_fd(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_archive_open)
    with pytest.raises(PermissionError):
        conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)


def test_new_archive_recovers_stable_legacy_damage_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    monkeypatch.setattr(conversation_archive, "_schedule_seal_of_closed_hours", lambda *_: None)
    monkeypatch.setattr(conversation_archive, "_RECOVERY_CHECKED_PATHS", {})
    monkeypatch.setattr(conversation_archive, "_EXTERNAL_GROWTH_SEEN", {})
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )

    conversation_archive._append_record(source, {"request_id": "first"})
    with source.open("ab") as fh:
        fh.write(b"\x1f\x8b\x08truncated-member")

    # Immediate append while a legacy peer may still be writing avoids quarantining.
    conversation_archive._append_record(source, {"request_id": "while_live"})
    assert not list(tmp_path.glob("*.corrupt-*"))

    # Once damage has remained stable across the quiet period, opt-out appends recover it.
    future = time.time() + conversation_archive._SEAL_QUIET_SECONDS + 10.0
    monkeypatch.setattr(conversation_archive.time, "time", lambda: future)
    conversation_archive._append_record(source, {"request_id": "after_quiet"})
    assert len(list(tmp_path.glob("*.corrupt-*"))) == 1
    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert [record["request_id"] for record in page.records] == ["first", "after_quiet"]


def test_scheduler_releases_seal_lock_and_rolls_back_when_thread_start_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    (tmp_path / ".enable-zstd-sealing").touch()
    active = tmp_path / "2026-04-29T11.jsonl.gz"
    monkeypatch.setattr(conversation_archive, "_SEALED_UP_TO", {})
    passes: list[str] = []
    monkeypatch.setattr(
        conversation_archive,
        "_seal_pass",
        lambda _dir, *, active_stem, **_kwargs: (passes.append(active_stem) or 0, None),
    )

    class FailingThread:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(conversation_archive.threading, "Thread", FailingThread)
    conversation_archive._schedule_seal_of_closed_hours(active)

    assert tmp_path not in conversation_archive._SEALED_UP_TO
    assert conversation_archive._SEAL_LOCK.acquire(blocking=False)
    conversation_archive._SEAL_LOCK.release()

    monkeypatch.setattr(
        conversation_archive.threading, "Thread", lambda *, target, **_kwargs: SimpleNamespace(start=target)
    )
    conversation_archive._schedule_seal_of_closed_hours(active)
    assert passes == ["2026-04-29T11"]


def test_retry_clears_pending_key_when_timer_start_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversation_archive, "archive_enabled", lambda: True)
    (tmp_path / ".enable-zstd-sealing").touch()
    active = tmp_path / "2026-04-29T11.jsonl.gz"
    monkeypatch.setattr(conversation_archive, "_PENDING_SEAL_RETRIES", set())
    started: list[Callable[[], None]] = []

    class FailingTimer:
        def __init__(self, _delay: float, _callback: Callable[[], None]) -> None:
            self.daemon = False

        def start(self) -> None:
            raise RuntimeError("cannot start timer")

    class RecordingTimer:
        def __init__(self, _delay: float, callback: Callable[[], None]) -> None:
            self.callback = callback
            self.daemon = False

        def start(self) -> None:
            started.append(self.callback)

    monkeypatch.setattr(conversation_archive.threading, "Timer", FailingTimer)
    conversation_archive._arm_seal_retry(active, 1.0)
    assert (active, True) not in conversation_archive._PENDING_SEAL_RETRIES

    monkeypatch.setattr(conversation_archive.threading, "Timer", RecordingTimer)
    conversation_archive._arm_seal_retry(active, 1.0)
    assert len(started) == 1


def test_explicit_hourly_zstd_filename_paginates_with_late_gzip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    _write_gzip_members(source, ["req_zst"])
    assert conversation_archive.seal_gzip_archive(source)
    _write_gzip_members(source, ["req_late"])

    page = conversation_archive_service.read_archive_records(filename="2026-04-29T10.jsonl.zst", limit=1, offset=1)
    assert page.total == 2
    assert [record["request_id"] for record in page.records] == ["req_late"]

    # Non-hourly zstd and plain jsonl filenames stay scoped to the named file.
    (tmp_path / "2026-04-29.jsonl.zst").write_bytes(zstandard.ZstdCompressor().compress(b'{"request_id":"zst_only"}\n'))
    _write_gzip_members(tmp_path / "2026-04-29.jsonl.gz", ["gz_daily"])
    daily_page = conversation_archive_service.read_archive_records(filename="2026-04-29.jsonl.zst", limit=10, offset=0)
    assert [record["request_id"] for record in daily_page.records] == ["zst_only"]

    plain = tmp_path / "2026-04-29T10.jsonl"
    plain.write_text('{"request_id":"plain_only"}\n', encoding="utf-8")
    plain_page = conversation_archive_service.read_archive_records(filename=plain.name, limit=10, offset=0)
    assert [record["request_id"] for record in plain_page.records] == ["plain_only"]


def test_reader_retains_zstd_when_matching_gzip_member_lacks_trailer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        conversation_archive_service, "get_settings", lambda: SimpleNamespace(conversation_archive_dir=tmp_path)
    )
    record_line = b'{"request_id":"req_1"}\n'
    (tmp_path / "2026-04-29T10.jsonl.zst").write_bytes(zstandard.ZstdCompressor().compress(record_line))
    gz = tmp_path / "2026-04-29T10.jsonl.gz"
    gz.write_bytes(gzip.compress(record_line)[:-8])

    page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert page.total == 1
    assert [record["request_id"] for record in page.records] == ["req_1"]

    # An intact redundant pair still returns its record only once.
    gz.write_bytes(gzip.compress(record_line))
    intact_page = conversation_archive_service.read_archive_records(filename=None, limit=10, offset=0)
    assert intact_page.total == 1
    assert [record["request_id"] for record in intact_page.records] == ["req_1"]
