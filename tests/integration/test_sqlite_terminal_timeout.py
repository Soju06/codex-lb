from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.scheduling import leader_election
from app.db.models import Base, HttpBridgeOperationRecord, HttpBridgeSessionRecord
from app.db.session import _configure_sqlite_engine, _sqlite_file_async_engine_kwargs, close_session
from app.db.sqlite_utils import sqlalchemy_sqlite_url
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator
from app.modules.proxy.durable_bridge_repository import DurableBridgeRepository
from app.modules.proxy.http_bridge_event_batcher import (
    HttpBridgeOperationEventBatcher,
    TerminalOperationEventAppendResult,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize("spool_format", ["rows_v1", "chunks_v2"])
@pytest.mark.parametrize("cancel_append", [False, True], ids=["retained-append", "explicit-cancellation"])
async def test_terminal_timeout_releases_writer_for_bridge_and_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spool_format: str, cancel_append: bool
) -> None:
    """A real transcript timeout releases SQLite writes and preserves settlement fences."""
    path = tmp_path / "bridge%20test.db"
    url = sqlalchemy_sqlite_url(f"sqlite+aiosqlite:///{path}")
    engine = create_async_engine(url, **_sqlite_file_async_engine_kwargs())
    _configure_sqlite_engine(engine.sync_engine, enable_wal=True)
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    retained_errors: list[BaseException] = []
    returning_inserts: list[str] = []

    def pause_write() -> int:
        """Keep the transcript INSERT executing until its persistence deadline expires."""
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return 1

    @event.listens_for(engine.sync_engine, "connect")
    def register_pause(connection, _record) -> None:
        """Register the trigger's blocking function on each SQLite connection."""
        connection.create_function("pause_write", 0, pause_write)

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_returning(_connection, _cursor, statement, _parameters, _context, _executemany) -> None:
        """Verify the regression exercises the driver's unfinished RETURNING path."""
        if statement.startswith("INSERT INTO http_bridge_operation_event") and "RETURNING" in statement:
            returning_inserts.append(statement)

    class RetainingSession(AsyncSession):
        async def commit(self) -> None:
            """Retain cancellation frames independently of the batcher's task ownership."""
            try:
                await super().commit()
            except asyncio.CancelledError as exc:
                retained_errors.append(exc)
                raise

    sessions = async_sessionmaker(engine, class_=RetainingSession, expire_on_commit=False)
    coordinator = DurableBridgeSessionCoordinator(sessions)
    batcher = HttpBridgeOperationEventBatcher(
        coordinator, max_bytes=4096, spool_format=spool_format, terminal_append_timeout_seconds=0.2
    )

    @asynccontextmanager
    async def background_session():
        """Run leader writes against the same file with independently owned sessions."""
        session = sessions()
        try:
            yield session
        finally:
            await close_session(session)

    monkeypatch.setattr(leader_election, "get_background_session", background_session)
    settings = leader_election.get_settings().model_copy(update={"leader_election_enabled": True})
    monkeypatch.setattr(leader_election, "get_settings", lambda: settings)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        session.add(
            HttpBridgeSessionRecord(
                id="session",
                session_key_kind="thread_header",
                session_key_value="thread",
                session_key_hash="hash",
                api_key_scope="__anonymous__",
                owner_instance_id="instance",
                owner_epoch=1,
            )
        )
        await session.commit()
        session.add(
            HttpBridgeOperationRecord(
                operation_id="operation",
                session_id="session",
                request_fingerprint="fingerprint",
                state="completed",
                spool_format=spool_format,
            )
        )
        await session.commit()
    table = "http_bridge_operation_events" if spool_format == "rows_v1" else "http_bridge_operation_event_chunks"
    async with engine.begin() as connection:
        await connection.execute(text(f"CREATE TRIGGER stall BEFORE INSERT ON {table} BEGIN SELECT pause_write(); END"))
    retained_tasks: list[asyncio.Task[TerminalOperationEventAppendResult]] = []
    wait = asyncio.wait

    async def wait_for_terminal_insert(tasks, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
        if len(tasks) == 1 and next(iter(tasks)).get_name() == "http-bridge-terminal-spool-operation":
            # Expire the batcher's wait only after SQLite starts the INSERT.
            await asyncio.wait_for(entered.wait(), 5)
            retained_tasks.extend(tasks)
            timeout = 0
        return await wait(tasks, timeout=timeout, return_when=return_when)

    try:
        with monkeypatch.context() as timeout_patch:
            timeout_patch.setattr(asyncio, "wait", wait_for_terminal_insert)
            result = await asyncio.wait_for(
                batcher.append_terminal_event(
                    operation_id="operation",
                    session_id="session",
                    instance_id="instance",
                    owner_epoch=1,
                    event_text='data: {"type":"response.completed"}\n\n',
                    max_bytes=4096,
                    state="completed",
                ),
                timeout=8,
            )
        assert not result.persisted
        assert result.settlement_required
        (append_task,) = retained_tasks
        assert not append_task.done()
        assert not append_task.cancelling()
        # The delivery deadline leaves the write running. Independently
        # exercise actual driver cancellation while the INSERT is blocked.
        if cancel_append:
            append_task.cancel()
        release.set()
        (append_outcome,) = await asyncio.wait_for(asyncio.gather(append_task, return_exceptions=True), 3)
        if cancel_append:
            assert isinstance(append_outcome, asyncio.CancelledError)
            assert retained_errors[0].__traceback__ is not None
        else:
            assert append_outcome == TerminalOperationEventAppendResult(persisted=True, settlement_required=False)
            assert not retained_errors
        assert returning_inserts
        # Fail fast here if the writer lock is stranded, rather than waiting
        # through production's 30-second busy timeout on the next bridge write.
        with closing(sqlite3.connect(path, timeout=0.2)) as independent, independent:
            independent.execute("DROP TRIGGER stall")
            assert independent.execute(f"SELECT count(*) FROM {table}").fetchone() == (0 if cancel_append else 1,)
        assert await coordinator.settle_terminal_append_failure(
            operation_id="operation",
            session_id="session",
            instance_id="instance",
            owner_epoch=1,
            state="completed",
            expected_response_id=None,
        )
        operation = await coordinator.get_operation(operation_id="operation")
        assert operation is not None
        assert operation.state == "completed"
        assert not operation.event_spool_complete
        # Settlement prevents reopening the spool in either outcome.
        append_method = (
            coordinator.append_terminal_operation_event
            if spool_format == "rows_v1"
            else coordinator.append_terminal_operation_chunk
        )
        assert not await append_method(
            operation_id="operation",
            session_id="session",
            instance_id="instance",
            owner_epoch=1,
            event_text="late",
            max_bytes=4096,
            state="completed",
        )
        leader = leader_election.LeaderElection("after-timeout")
        assert await leader.try_acquire()
        with closing(sqlite3.connect(path)) as independent:
            assert independent.execute("SELECT leader_id FROM scheduler_leader").fetchall() == [("after-timeout",)]
        await leader.release()
    finally:
        release.set()
        await batcher.close()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("spool_format", ["rows_v1", "chunks_v2"])
async def test_retained_terminal_append_cannot_overwrite_rebound_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spool_format: str
) -> None:
    """A retained terminal write must be rejected after a failed operation is rebound."""
    path = tmp_path / "rebind-attempt-fence.db"
    url = sqlalchemy_sqlite_url(f"sqlite+aiosqlite:///{path}")
    engine = create_async_engine(url, **_sqlite_file_async_engine_kwargs())
    _configure_sqlite_engine(engine.sync_engine, enable_wal=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    coordinator = DurableBridgeSessionCoordinator(sessions)
    batcher = HttpBridgeOperationEventBatcher(
        coordinator,
        max_bytes=4096,
        spool_format=spool_format,
        terminal_append_timeout_seconds=0.01,
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        session.add(
            HttpBridgeSessionRecord(
                id="session",
                session_key_kind="thread_header",
                session_key_value="thread",
                session_key_hash="hash",
                api_key_scope="__anonymous__",
                owner_instance_id="instance",
                owner_epoch=1,
            )
        )
        await session.commit()
        session.add(
            HttpBridgeOperationRecord(
                operation_id="operation",
                session_id="session",
                request_fingerprint="fingerprint",
                state="submitted",
                spool_format=spool_format,
            )
        )
        await session.commit()

    entered = asyncio.Event()
    release = asyncio.Event()
    method_name = "append_terminal_operation_event" if spool_format == "rows_v1" else "append_terminal_operation_chunk"
    real_append = getattr(DurableBridgeRepository, method_name)
    calls = 0

    async def stall_first_durable_write(self, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return await real_append(self, **kwargs)

    monkeypatch.setattr(DurableBridgeRepository, method_name, stall_first_durable_write)
    try:
        attempt_a = await asyncio.wait_for(
            batcher.append_terminal_event(
                operation_id="operation",
                session_id="session",
                instance_id="instance",
                owner_epoch=1,
                event_text='data: {"type":"response.failed"}\n\n',
                max_bytes=4096,
                state="failed",
            ),
            timeout=2.0,
        )
        assert not attempt_a.persisted
        assert attempt_a.settlement_required
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        retained_tasks = tuple(batcher._terminal_append_tasks)
        assert len(retained_tasks) == 1
        assert not retained_tasks[0].cancelled()

        # Settle Attempt A as failed, then rebind the operation for Retry B on the same session.
        assert await coordinator.update_operation(
            operation_id="operation",
            session_id="session",
            instance_id="instance",
            owner_epoch=1,
            state="failed",
        )
        assert await coordinator.settle_terminal_append_failure(
            operation_id="operation",
            session_id="session",
            instance_id="instance",
            owner_epoch=1,
            state="failed",
            expected_response_id=None,
        )
        rebound = await coordinator.record_operation(
            operation_id="operation",
            session_id="session",
            instance_id="instance",
            owner_epoch=1,
            request_fingerprint="fingerprint",
            account_id=None,
            model=None,
            parent_response_id=None,
        )
        assert rebound is not None
        assert rebound.rebound is True
        assert rebound.state == "submitted"

        # Let Attempt A's uncancelled in-flight durable write proceed; it must be rejected.
        release.set()
        retained_outcome = await asyncio.wait_for(retained_tasks[0], timeout=2.0)
        assert not retained_tasks[0].cancelled()
        assert retained_outcome == TerminalOperationEventAppendResult(persisted=False, settlement_required=True)
        in_flight = await coordinator.get_operation(operation_id="operation")
        assert in_flight is not None
        assert in_flight.state == "submitted"
        assert await coordinator.get_operation_events(operation_id="operation") == []

        # Retry B completes normally and records its own transcript.
        batcher._terminal_append_timeout_seconds = 2.0
        attempt_b = await asyncio.wait_for(
            batcher.append_terminal_event(
                operation_id="operation",
                session_id="session",
                instance_id="instance",
                owner_epoch=1,
                event_text='data: {"type":"response.completed"}\n\n',
                max_bytes=4096,
                state="completed",
                response_id="resp-b",
            ),
            timeout=2.0,
        )
        assert attempt_b == TerminalOperationEventAppendResult(persisted=True, settlement_required=False)
        for finalize_task in tuple(batcher._terminal_finalize_tasks):
            await asyncio.wait_for(finalize_task, timeout=2.0)
        completed = await coordinator.get_operation(operation_id="operation")
        assert completed is not None
        assert completed.state == "completed"
        assert completed.response_id == "resp-b"
        assert completed.event_spool_complete is True
        assert await coordinator.get_operation_events(operation_id="operation") == [
            'data: {"type":"response.completed"}\n\n'
        ]
    finally:
        release.set()
        await batcher.close()
        await engine.dispose()
