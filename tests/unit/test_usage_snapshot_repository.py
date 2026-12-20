from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Account, AccountStatus, Base, UsageHistory
from app.modules.usage import background_repository as background_repository_module
from app.modules.usage import repository as usage_repository_module
from app.modules.usage.authorization import OwnerAuthorizationKind, load_owner_authorization
from app.modules.usage.background_repository import BackgroundUsageRepository
from app.modules.usage.repository import UsageRepository, UsageWindowWrite

pytestmark = pytest.mark.unit


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_postgresql_settlement_lookups_compile_for_no_key_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = MagicMock()
    session.get_bind.return_value.dialect.name = "postgresql"
    observed_result = MagicMock()
    observed_result.one_or_none.return_value = MagicMock(
        id="acc_current",
        chatgpt_account_id="workspace-current",
        usage_limit_enabled=True,
    )
    locked_result = MagicMock()
    locked_result.one_or_none.return_value = MagicMock(
        id="acc_current",
        chatgpt_account_id="workspace-current",
        usage_limit_enabled=True,
    )
    session.execute = AsyncMock(side_effect=[observed_result, locked_result])
    session.add_all = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    monkeypatch.setattr(usage_repository_module, "lock_postgresql_account_identities", AsyncMock())
    monkeypatch.setattr(usage_repository_module, "relax_commit_durability", AsyncMock())

    resolved = await UsageRepository(session).settle_live_account_snapshot(
        account_id="acc_stale",
        chatgpt_account_id="workspace-current",
        windows=[UsageWindowWrite(window="primary", used_percent=25.0)],
        should_skip=lambda _account_id, _usage_limit_enabled: False,
    )

    assert resolved is not None
    assert resolved.account_id == "acc_current"
    assert resolved.usage_limit_enabled is True
    observed_stmt = session.execute.await_args_list[0].args[0]
    locked_stmt = session.execute.await_args_list[1].args[0]
    assert "FOR NO KEY UPDATE" not in str(observed_stmt.compile(dialect=postgresql.dialect()))
    assert "FOR NO KEY UPDATE" in str(locked_stmt.compile(dialect=postgresql.dialect()))


def _account(account_id: str) -> Account:
    return Account(
        id=account_id,
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=datetime(2026, 7, 22, tzinfo=timezone.utc),
        status=AccountStatus.ACTIVE,
    )


@pytest.mark.asyncio
async def test_live_snapshot_without_observation_time_cannot_bypass_coalescing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    account_id = "acc_snapshot"
    previous_at = datetime(2026, 7, 22)
    windows = [UsageWindowWrite(window="primary", used_percent=100.0)]
    async with session_factory() as session:
        session.add(_account(account_id))
        await session.commit()

        repo = UsageRepository(session)
        await repo.add_account_snapshot(account_id, windows, recorded_at=previous_at)
        resolved = await repo.settle_live_account_snapshot(
            account_id=account_id,
            chatgpt_account_id=None,
            windows=windows,
            coalesce_since=lambda _: previous_at,
        )

        assert resolved is None
        assert await session.scalar(select(func.count()).select_from(UsageHistory)) == 1


@pytest.mark.asyncio
async def test_account_usage_limit_snapshot_is_one_account_scoped_statement(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        account = _account("acc_usage_limit")
        # A disabled policy still loads windows: warmups gate on them.
        account.usage_limit_enabled = False
        account.usage_limit_percent = 42.0
        older = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
        newer = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        session.add(account)
        session.add_all(
            [
                UsageHistory(
                    account_id=account.id,
                    used_percent=10.0,
                    window="primary",
                    window_minutes=300,
                    recorded_at=older,
                ),
                UsageHistory(
                    account_id=account.id,
                    used_percent=20.0,
                    window="primary",
                    window_minutes=300,
                    recorded_at=newer,
                ),
                UsageHistory(
                    account_id=account.id,
                    used_percent=30.0,
                    window="secondary",
                    window_minutes=10080,
                    recorded_at=newer,
                ),
            ]
        )
        await session.commit()
        statement_count = 0

        def record_statement(*_args: object) -> None:
            nonlocal statement_count
            statement_count += 1

        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", record_statement)
        try:
            snapshot = await UsageRepository(session).account_usage_limit_snapshot(account.id)
        finally:
            event.remove(engine, "before_cursor_execute", record_statement)

        assert statement_count == 1
        assert snapshot is not None
        assert snapshot.enabled is False
        assert snapshot.limit_percent == 42.0
        assert snapshot.primary is not None
        assert snapshot.primary.used_percent == 20.0
        assert snapshot.secondary is not None
        assert snapshot.secondary.used_percent == 30.0
        assert snapshot.monthly is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("used_percent", "expected_kind"),
    [
        (20.0, OwnerAuthorizationKind.ALLOWED),
        (80.0, OwnerAuthorizationKind.USAGE_POLICY_BLOCKED),
    ],
)
async def test_reauthentication_warning_owner_uses_fresh_usage_policy(
    session_factory: async_sessionmaker[AsyncSession],
    used_percent: float,
    expected_kind: OwnerAuthorizationKind,
) -> None:
    async with session_factory() as session:
        account = _account("acc_reauth_usage_limit")
        account.status = AccountStatus.REAUTH_REQUIRED
        account.usage_limit_enabled = True
        account.usage_limit_percent = 50.0
        session.add(account)
        session.add(
            UsageHistory(
                account_id=account.id,
                used_percent=used_percent,
                window="primary",
                window_minutes=300,
                recorded_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

        decision = await load_owner_authorization(UsageRepository(session), account.id, refresh_interval_seconds=60)

        assert decision.kind is expected_kind
        assert decision.owner_status is AccountStatus.REAUTH_REQUIRED
        assert decision.snapshot is not None
        assert decision.snapshot.primary is not None
        assert decision.snapshot.primary.used_percent == used_percent


@pytest.mark.asyncio
async def test_account_usage_limit_snapshot_projects_newer_metadata_less_usage_as_unknown(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        account = _account("acc_usage_limit_placeholder")
        session.add(account)
        session.add_all(
            [
                UsageHistory(
                    account_id=account.id,
                    used_percent=20.0,
                    window="primary",
                    window_minutes=300,
                    recorded_at=datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc),
                ),
                UsageHistory(
                    account_id=account.id,
                    used_percent=37.0,
                    window="primary",
                    recorded_at=datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc),
                ),
            ]
        )
        await session.commit()

        snapshot = await UsageRepository(session).account_usage_limit_snapshot(account.id)

        assert snapshot is not None
        assert snapshot.primary is not None
        assert snapshot.primary.used_percent is None
        assert snapshot.primary.recorded_at is not None


@pytest.mark.asyncio
async def test_add_account_snapshot_commits_all_windows_once_with_one_timestamp(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add(_account("acc_snapshot"))
        await session.commit()
        commit_count = 0

        def record_commit(_: object) -> None:
            nonlocal commit_count
            commit_count += 1

        event.listen(session.sync_session, "after_commit", record_commit)
        captured_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        try:
            rows = await UsageRepository(session).add_account_snapshot(
                "acc_snapshot",
                [
                    UsageWindowWrite(
                        window="primary",
                        used_percent=12.5,
                        reset_at=100,
                        window_minutes=300,
                        credits_has=True,
                        credits_balance=42.5,
                    ),
                    UsageWindowWrite(
                        window="secondary",
                        used_percent=55.0,
                        reset_at=200,
                        window_minutes=10080,
                    ),
                ],
                recorded_at=captured_at,
            )
        finally:
            event.remove(session.sync_session, "after_commit", record_commit)

        assert commit_count == 1
        assert [row.window for row in rows] == ["primary", "secondary"]
        assert {row.recorded_at for row in rows} == {captured_at}
        session.expunge_all()
        persisted_rows = list(
            (
                await session.scalars(
                    select(UsageHistory)
                    .where(UsageHistory.account_id == "acc_snapshot")
                    .order_by(UsageHistory.id.asc())
                )
            ).all()
        )
        assert [row.window for row in persisted_rows] == ["primary", "secondary"]
        assert {row.recorded_at for row in persisted_rows} == {captured_at.replace(tzinfo=None)}


@pytest.mark.asyncio
async def test_add_account_snapshot_rolls_back_partial_flush_and_keeps_caller_session_reusable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add(_account("acc_rollback"))
        await session.commit()
        inserted_windows: list[str | None] = []
        rollback_count = 0

        def reject_secondary(_: object, __: object, target: UsageHistory) -> None:
            inserted_windows.append(target.window)
            if target.window == "secondary":
                raise RuntimeError("injected secondary-row failure")

        def record_rollback(_: object) -> None:
            nonlocal rollback_count
            rollback_count += 1

        event.listen(UsageHistory, "before_insert", reject_secondary)
        event.listen(session.sync_session, "after_rollback", record_rollback)
        try:
            with pytest.raises(RuntimeError, match="injected secondary-row failure"):
                await UsageRepository(session).add_account_snapshot(
                    "acc_rollback",
                    [
                        UsageWindowWrite(window="primary", used_percent=10.0),
                        UsageWindowWrite(window="secondary", used_percent=20.0),
                    ],
                )
        finally:
            event.remove(UsageHistory, "before_insert", reject_secondary)
            event.remove(session.sync_session, "after_rollback", record_rollback)

        assert inserted_windows == ["primary", "secondary"]
        assert rollback_count == 1
        assert (
            await session.scalar(select(func.count(UsageHistory.id)).where(UsageHistory.account_id == "acc_rollback"))
            == 0
        )

        rows = await UsageRepository(session).add_account_snapshot(
            "acc_rollback",
            [UsageWindowWrite(window="primary", used_percent=30.0)],
        )
        assert len(rows) == 1
        assert (
            await session.scalar(select(func.count(UsageHistory.id)).where(UsageHistory.account_id == "acc_rollback"))
            == 1
        )


@pytest.mark.asyncio
async def test_background_snapshot_uses_one_owned_session_until_rows_are_detached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = object()
    events: list[str] = []
    persisted_rows = [
        UsageHistory(
            id=1,
            account_id="acc_background",
            window="primary",
            used_percent=10.0,
            recorded_at=datetime(2026, 7, 22, tzinfo=timezone.utc),
        )
    ]

    @asynccontextmanager
    async def recording_background_session() -> AsyncGenerator[object]:
        events.append("session_open")
        try:
            yield session
        finally:
            events.append("session_close")

    class RecordingUsageRepository:
        def __init__(self, provided_session: object) -> None:
            assert provided_session is session
            events.append("repository_created")

        async def add_account_snapshot(
            self,
            account_id: str,
            windows: Collection[UsageWindowWrite],
            *,
            recorded_at: datetime | None = None,
        ) -> list[UsageHistory]:
            assert account_id == "acc_background"
            assert [window.window for window in windows] == ["primary", "secondary"]
            assert recorded_at is not None
            events.append("snapshot_persisted")
            return persisted_rows

    def record_detach(provided_session: object) -> None:
        assert provided_session is session
        events.append("rows_detached")

    monkeypatch.setattr(background_repository_module, "get_background_session", recording_background_session)
    monkeypatch.setattr(background_repository_module, "UsageRepository", RecordingUsageRepository)
    monkeypatch.setattr(background_repository_module, "detach_session_objects", record_detach)

    rows = await BackgroundUsageRepository().add_account_snapshot(
        "acc_background",
        [
            UsageWindowWrite(window="primary", used_percent=10.0),
            UsageWindowWrite(window="secondary", used_percent=20.0),
        ],
        recorded_at=datetime(2026, 7, 22, tzinfo=timezone.utc),
    )

    assert rows is persisted_rows
    assert events == [
        "session_open",
        "repository_created",
        "snapshot_persisted",
        "rows_detached",
        "session_close",
    ]
