from __future__ import annotations

import errno
import gzip
import json
import os
from pathlib import Path

import pytest

from app.core import conversation_archive
from app.core.cache.invalidation import NAMESPACE_SETTINGS, CacheInvalidationPoller
from app.core.config.settings_cache import SettingsCache, get_settings_cache
from app.db.session import SessionLocal
from app.modules.conversation_archive import service as conversation_archive_service

pytestmark = pytest.mark.integration


class _ArchiveEnvironment:
    """Startup ``Settings`` double: the deprecated env alias, and a temp archive shard."""

    def __init__(self, directory: Path, *, enabled: bool = False) -> None:
        self.conversation_archive_enabled = enabled
        self.conversation_archive_dir = directory
        self.conversation_archive_queue_max_bytes = 8 * 1024 * 1024


def _records(directory: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in sorted(directory.glob("*.jsonl.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            records.extend(json.loads(line) for line in fh.read().splitlines())
    return records


def _archive_one(request_id: str) -> None:
    conversation_archive.archive_json(
        direction="codex_to_server",
        kind="responses",
        transport="http",
        payload={"input": request_id},
        extra={"marker": request_id},
    )
    conversation_archive.flush_archive_writer()


@pytest.mark.asyncio
async def test_dashboard_toggle_starts_and_stops_archiving_without_a_restart(async_client, monkeypatch, tmp_path):
    """M5 conversation archive: enable -> the next request is archived; disable -> new requests are not.

    Drives the single ``archive_enabled()`` gate every upstream-client call site
    goes through, with the real settings cache: the dashboard PUT invalidates the
    cache, the next snapshot load carries the new column value, and no restart
    or environment change is involved.
    """
    cache = get_settings_cache()
    monkeypatch.setattr(conversation_archive, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    try:
        await cache.get()
        _archive_one("before-enable")
        assert _records(tmp_path) == []

        enabled = await async_client.put("/api/settings", json={"conversationArchiveEnabled": True})
        assert enabled.status_code == 200
        await cache.get()  # the PUT invalidated the cache; load the new snapshot
        _archive_one("while-enabled")
        assert [record["extra"] for record in _records(tmp_path)] == [{"marker": "while-enabled"}]

        disabled = await async_client.put("/api/settings", json={"conversationArchiveEnabled": False})
        assert disabled.status_code == 200
        await cache.get()
        _archive_one("after-disable")
        assert [record["extra"] for record in _records(tmp_path)] == [{"marker": "while-enabled"}]
    finally:
        await cache.invalidate(propagate=False)


@pytest.mark.asyncio
async def test_dashboard_off_survives_a_cache_invalidation_with_the_env_alias_on(async_client, monkeypatch, tmp_path):
    """A settings mutation must not let the deprecated env alias resume recording.

    Every ``PUT /api/settings`` invalidates the settings cache, and a replica
    serving only long-lived WebSocket traffic may not load a fresh snapshot for
    a long time. The gate therefore reads the last loaded row rather than
    forgetting it, or an operator who turned the archive off on a host that
    still sets ``CODEX_LB_CONVERSATION_ARCHIVE_ENABLED=true`` would silently
    start recording again.
    """
    cache = get_settings_cache()
    monkeypatch.setattr(conversation_archive, "get_settings", lambda: _ArchiveEnvironment(tmp_path, enabled=True))
    try:
        turned_off = await async_client.put("/api/settings", json={"conversationArchiveEnabled": False})
        assert turned_off.status_code == 200
        await cache.get()
        assert conversation_archive.archive_enabled() is False

        unrelated = await async_client.put("/api/settings", json={"warmupModel": "gpt-5.6-sol"})
        assert unrelated.status_code == 200
        await cache.invalidate(propagate=False)  # the state right after any mutation

        assert cache.cached_row() is not None
        assert conversation_archive.archive_enabled() is False
        _archive_one("after-invalidate")
        assert _records(tmp_path) == []
    finally:
        await cache.invalidate(propagate=False)


@pytest.mark.asyncio
async def test_open_stream_replica_stops_recording_after_a_peer_disables_it(
    async_client, db_setup, monkeypatch, tmp_path
):
    """A replica carrying only an already-open stream must follow a peer's disable.

    The gate cannot await, so a replica that receives no new request would keep
    the snapshot it loaded when the stream opened. The settings cache is
    refreshed off the cache-invalidation bus for exactly this reason: one poll
    cycle after the peer's ``PUT``, frames of the open stream stop being
    archived — no new request, no restart.
    """
    replica_b = SettingsCache()
    poller_b = CacheInvalidationPoller(SessionLocal)
    poller_b.on_invalidation(NAMESPACE_SETTINGS, lambda: replica_b.invalidate(propagate=False))
    poller_b.on_invalidation(NAMESPACE_SETTINGS, replica_b.refresh)
    await poller_b._poll_once()

    # The env alias is on, so a gate that fell back to it would keep recording.
    monkeypatch.setattr(conversation_archive, "get_settings", lambda: _ArchiveEnvironment(tmp_path, enabled=True))
    monkeypatch.setattr(conversation_archive, "get_settings_cache", lambda: replica_b)

    enabled = await async_client.put("/api/settings", json={"conversationArchiveEnabled": True})
    assert enabled.status_code == 200
    await poller_b._poll_once()
    assert conversation_archive.archive_enabled() is True
    _archive_one("open-stream-frame")
    assert [record["extra"] for record in _records(tmp_path)] == [{"marker": "open-stream-frame"}]

    # The peer turns it off. Replica B serves no request in between.
    disabled = await async_client.put("/api/settings", json={"conversationArchiveEnabled": False})
    assert disabled.status_code == 200
    await poller_b._poll_once()

    assert conversation_archive.archive_enabled() is False
    _archive_one("frame-after-disable")
    assert [record["extra"] for record in _records(tmp_path)] == [{"marker": "open-stream-frame"}]


@pytest.mark.asyncio
async def test_review_records_endpoint_survives_archive_publication(async_client, monkeypatch, tmp_path):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"sealed-during-lookup"}\n'))
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    select = conversation_archive_service._archive_paths_for_lookup

    def select_then_seal(**kwargs):
        paths = select(**kwargs)
        if source.exists():
            assert source in paths
            assert conversation_archive.seal_gzip_archive(source)
        return paths

    monkeypatch.setattr(conversation_archive_service, "_archive_paths_for_lookup", select_then_seal)
    response = await async_client.get("/api/conversation-archive/records", params={"file": source.name})

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["records"][0]["requestId"] == "sealed-during-lookup"


@pytest.mark.asyncio
async def test_review_records_reconciles_recreated_gzip_after_discovery(async_client, monkeypatch, tmp_path):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"shared","extra":{"marker":"original"}}\n'))
    assert conversation_archive.seal_gzip_archive(source)
    source.write_bytes(gzip.compress(b'{"request_id":"shared","extra":{"marker":"original"}}\n'))
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    select = conversation_archive_service._archive_paths_for_lookup

    def select_then_publish(**kwargs):
        paths = select(**kwargs)
        assert conversation_archive.seal_gzip_archive(source)
        source.write_bytes(gzip.compress(b'{"request_id":"shared","extra":{"marker":"late"}}\n'))
        return paths

    monkeypatch.setattr(conversation_archive_service, "_archive_paths_for_lookup", select_then_publish)
    response = await async_client.get("/api/conversation-archive/records", params={"requestId": "shared"})

    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert [record["extra"]["marker"] for record in response.json()["records"]] == ["original", "late"]


@pytest.mark.asyncio
async def test_review_records_resolves_gzip_filename_after_sealing(async_client, monkeypatch, tmp_path):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"first"}\n{"request_id":"second"}\n'))
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    url = "/api/conversation-archive/records"

    first = await async_client.get(url, params={"file": source.name, "limit": 1})
    assert first.status_code == 200
    assert first.json()["records"][0]["fileName"] == source.name
    assert first.json()["records"][0]["requestId"] == "first"
    assert first.json()["hasMore"] is True

    assert conversation_archive.seal_gzip_archive(source)
    assert not source.exists()
    second = await async_client.get(url, params={"file": source.name, "limit": 1, "offset": 1})
    assert second.status_code == 200
    assert second.json()["records"][0]["fileName"] == "2026-04-29T10.jsonl.zst"
    assert second.json()["records"][0]["requestId"] == "second"
    assert second.json()["total"] == 2

    source.write_bytes(gzip.compress(b'{"request_id":"late"}\n'))
    explicit = await async_client.get(url, params={"file": source.name})
    assert explicit.status_code == 200
    assert [record["requestId"] for record in explicit.json()["records"]] == ["first", "second", "late"]

    missing = await async_client.get(url, params={"file": "2026-04-29T09.jsonl.gz"})
    assert missing.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_lock", [False, True])
async def test_review_records_searches_mixed_formats_on_read_only_storage(
    async_client, monkeypatch, tmp_path, existing_lock
):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"mixed","extra":{"marker":"original"}}\n'))
    assert conversation_archive.seal_gzip_archive(source)
    source.write_bytes(gzip.compress(b'{"request_id":"mixed","extra":{"marker":"late"}}\n'))
    later = tmp_path / "2026-04-29T11.jsonl.gz"
    later.write_bytes(gzip.compress(b'{"request_id":"other-hour"}\n'))
    lock = tmp_path / ".archive-write.lock"
    if not existing_lock:
        lock.unlink()

    open_fd = os.open

    def open_read_only(path, flags, *args, **kwargs):
        if not isinstance(path, int) and Path(os.fsdecode(path)).parent == tmp_path:
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                raise OSError(errno.EROFS, "Read-only archive", path)
        return open_fd(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_read_only)
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    url = "/api/conversation-archive/records"

    response = await async_client.get(url, params={"requestId": "other-hour"})
    assert response.status_code == 200
    assert [record["requestId"] for record in response.json()["records"]] == ["other-hour"]

    mixed = await async_client.get(url, params={"requestId": "mixed"})
    assert mixed.status_code == 200
    assert [record["extra"]["marker"] for record in mixed.json()["records"]] == ["original", "late"]
    assert lock.exists() is existing_lock


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Atomic replacement of an open archive requires POSIX file semantics")
async def test_review_records_reopens_snapshot_when_first_writer_publishes(async_client, monkeypatch, tmp_path):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"mixed","extra":{"marker":"original"}}\n'))
    assert conversation_archive.seal_gzip_archive(source)
    source.write_bytes(gzip.compress(b'{"request_id":"mixed","extra":{"marker":"late"}}\n'))
    lock = tmp_path / ".archive-write.lock"
    lock.unlink()
    open_archive = conversation_archive_service._open_regular_archive
    published = False

    def open_after_publication(stack, path):
        nonlocal published
        if path == source and not published:
            published = True
            assert not lock.exists()
            assert conversation_archive.seal_gzip_archive(source)
        return open_archive(stack, path)

    monkeypatch.setattr(conversation_archive_service, "_open_regular_archive", open_after_publication)
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    response = await async_client.get("/api/conversation-archive/records", params={"requestId": "mixed"})

    assert published
    assert response.status_code == 200
    assert [record["extra"]["marker"] for record in response.json()["records"]] == ["original", "late"]


@pytest.mark.asyncio
async def test_review_records_late_gzip_pagination_keeps_offsets(async_client, monkeypatch, tmp_path):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"first"}\n{"request_id":"second"}\n'))
    assert conversation_archive.seal_gzip_archive(source)
    source.write_bytes(gzip.compress(b'{"request_id":"late-one"}\n{"request_id":"late-two"}\n'))
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    url = "/api/conversation-archive/records"

    before = await async_client.get(url, params={"file": source.name, "limit": 1, "offset": 2})
    assert before.status_code == 200
    assert [record["requestId"] for record in before.json()["records"]] == ["late-one"]
    assert conversation_archive.seal_gzip_archive(source)
    after = await async_client.get(url, params={"file": source.name, "limit": 1, "offset": 3})
    assert after.status_code == 200
    assert [record["requestId"] for record in after.json()["records"]] == ["late-two"]


@pytest.mark.asyncio
async def test_review_records_embedded_nul_returns_not_found(async_client, monkeypatch, tmp_path):
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    response = await async_client.get("/api/conversation-archive/records", params={"file": "nul\0.jsonl.gz"})
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Requires a FIFO")
async def test_review_records_skips_nonregular_compressed_sibling(async_client, monkeypatch, tmp_path):
    source = tmp_path / "2026-04-29T10.jsonl.gz"
    source.write_bytes(gzip.compress(b'{"request_id":"original"}\n'))
    assert conversation_archive.seal_gzip_archive(source)
    os.mkfifo(source)
    open_path = Path.open

    def refuse_blocking_fifo_open(path, *args, **kwargs):
        assert path != source, "a normal open would block on the inactive FIFO"
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_blocking_fifo_open)
    monkeypatch.setattr(conversation_archive_service, "get_settings", lambda: _ArchiveEnvironment(tmp_path))
    response = await async_client.get("/api/conversation-archive/records", params={"requestId": "original"})
    assert response.status_code == 200
    assert [record["requestId"] for record in response.json()["records"]] == ["original"]
