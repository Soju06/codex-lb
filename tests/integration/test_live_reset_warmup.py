from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.usage import refresh_scheduler
from app.core.usage.live_snapshots import LiveUsageWindow
from app.core.usage.models import UsagePayload
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.limit_warmup import service as limit_warmup_service
from app.modules.limit_warmup.repository import LimitWarmupRepository
from app.modules.limit_warmup.reset_evidence import recover_current_reset_evidence
from app.modules.settings.repository import SettingsRepository
from app.modules.usage import live_ingest, updater
from app.modules.usage import repository as usage_repository
from app.modules.usage.live_ingest import LiveUsageIngestor
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from tests.integration.live_reset_helpers import (
    prepare_live_reset,
    publish_and_wait,
    record_warmup_sends,
    run_scheduler_ticks,
    usage_payload,
)

pytestmark = [pytest.mark.integration, pytest.mark.usage_refresh_request_path]


def _advance_reset_clocks(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    monkeypatch.setattr(updater, "utcnow", lambda: now)
    monkeypatch.setattr(
        refresh_scheduler,
        "time",
        SimpleNamespace(time=lambda: naive_utc_to_epoch(now), monotonic=time.monotonic),
    )
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["primary", "secondary", "monthly"])
@pytest.mark.parametrize("prior_status", [None, "pending", "succeeded", "failed", "skipped"])
async def test_live_reset_survives_freshness_skip_and_scheduler_restart(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, window: str, prior_status: str | None
) -> None:
    account, snapshot, reset_at = await prepare_live_reset(window, prior_status=prior_status)

    sends = record_warmup_sends(monkeypatch)
    polls: list[str] = []

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        polls.append("poll")
        return usage_payload(snapshot, account.plan_type)

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, window)
        # More writes must not erase the earlier consecutive reset pair.
        count = 240 if window == "secondary" and prior_status is None else 2
        for index in range(count):
            target = snapshot.secondary if window == "secondary" else snapshot.primary
            assert target is not None
            updated = replace(target, used_percent=(index + 1) / 100)
            snapshot = replace(snapshot, **{"secondary" if window == "secondary" else "primary": updated})
            await publish_and_wait(ingestor, snapshot, account.id, window)
        await run_scheduler_ticks(monkeypatch, workers=2)
        expected_sends = [account.id] if prior_status is None else []
        assert polls == []
        assert sends == expected_sends

        await publish_and_wait(ingestor, snapshot, account.id, window)
        await run_scheduler_ticks(monkeypatch)
        assert sends == expected_sends
        async with SessionLocal() as session:
            original_attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]

        # Expire only the updater's freshness clock, then exercise a real poll.
        poll_time = utcnow() + timedelta(seconds=61)
        monkeypatch.setattr(updater, "utcnow", lambda: poll_time)
        await run_scheduler_ticks(monkeypatch)
        assert polls == ["poll"]
        assert sends == expected_sends
        async with SessionLocal() as session:
            attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]
        assert attempt.id == original_attempt.id
        assert (attempt.window, attempt.reset_at, attempt.status) == (window, reset_at, prior_status or "succeeded")
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_predecessor_reset", [False, True])
async def test_live_reset_uses_consecutive_rows_through_snapshot(
    db_setup: bool, missing_predecessor_reset: bool
) -> None:
    account, _, _ = await prepare_live_reset("primary", baseline="missing")
    now = utcnow().replace(microsecond=0)
    prior_reset_at = int(naive_utc_to_epoch(now))
    reset_at = prior_reset_at + 300 * 60

    def sample(recorded_at: datetime, reset: int | None, used_percent: float, window: str | None) -> UsageHistory:
        return UsageHistory(
            account_id=account.id, recorded_at=recorded_at, window=window, used_percent=used_percent, reset_at=reset
        )

    async with SessionLocal() as session:
        earlier = now - timedelta(seconds=1)
        predecessor = sample(earlier, None if missing_predecessor_reset else prior_reset_at, 90, None)
        latest = sample(now, reset_at, 10, "primary")
        session.add_all(
            [
                sample(earlier, prior_reset_at, 100, "primary"),
                predecessor,
                latest,
                # These rows tie on time but came in after the scheduler snapshot.
                sample(now, prior_reset_at, 100, "primary"),
                sample(now, reset_at, 1, "primary"),
            ]
        )
        await session.flush()
        settings = await SettingsRepository(session).get_or_create()
        evidence = await recover_current_reset_evidence(
            accounts=[account],
            settings=settings,
            primary={account.id: latest},
            secondary={},
            usage_repo=UsageRepository(session),
            warmup_repo=LimitWarmupRepository(session),
            now=now,
        )
        if missing_predecessor_reset:
            assert not evidence
        else:
            pair = evidence[account.id, "primary"]
            assert (pair.before.id, pair.after.id) == (predecessor.id, latest.id)


@pytest.mark.asyncio
async def test_auth_cooldown_does_not_consume_live_reset_warmup(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    account, snapshot, reset_at = await prepare_live_reset("secondary")
    sends = record_warmup_sends(monkeypatch)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        pytest.fail("Both the auth cooldown and the subsequent fresh usage must skip the poll")

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, "secondary")
        with monkeypatch.context() as cooldown:
            cooldown.setitem(updater._usage_refresh_auth_cooldowns, account.id, float("inf"))
            await run_scheduler_ticks(monkeypatch)
        assert sends == []
        async with SessionLocal() as session:
            assert await LimitWarmupRepository(session).latest_by_account([account.id]) == {}

        await run_scheduler_ticks(monkeypatch)
        assert sends == [account.id]
        async with SessionLocal() as session:
            attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]
        assert attempt.reset_at == reset_at
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition",
    [
        "missing",
        "jitter",
        "superseded",
        "exhausted",
        "below_availability",
        "opted_out",
        "disabled",
        "other_window",
        "expired",
    ],
)
async def test_live_reset_recovery_respects_current_eligibility(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, condition: str
) -> None:
    account, snapshot, reset_at = await prepare_live_reset("secondary", baseline=condition)
    sends = record_warmup_sends(monkeypatch)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        return usage_payload(snapshot, account.plan_type)

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, "secondary")
        secondary = snapshot.secondary
        assert secondary is not None
        if condition == "superseded":
            secondary = replace(secondary, reset_at=reset_at + 3600, used_percent=2.0)
        elif condition in {"exhausted", "below_availability"}:
            secondary = replace(secondary, used_percent=100.0 if condition == "exhausted" else 21.0)
        snapshot = replace(snapshot, secondary=secondary)
        await publish_and_wait(ingestor, snapshot, account.id, "secondary")
        async with SessionLocal() as session:
            await SettingsRepository(session).update(
                limit_warmup_enabled=condition != "disabled",
                limit_warmup_windows="primary" if condition == "other_window" else "secondary",
                limit_warmup_min_available_percent=80.0,
            )
            if condition == "opted_out":
                await AccountsRepository(session).update_limit_warmup_enabled(account.id, False)
        if condition == "expired":
            expired_now = utcnow() + timedelta(days=8)
            _advance_reset_clocks(monkeypatch, expired_now)
        await run_scheduler_ticks(monkeypatch)
        assert sends == []
        async with SessionLocal() as session:
            assert await LimitWarmupRepository(session).latest_by_account([account.id]) == {}
        assert "Usage refresh loop failed" not in caplog.text
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("used_percent,min_available_percent", [(100.0, 100.0), (21.0, 80.0)])
async def test_ineligible_primary_skips_history_until_current_quota_qualifies(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, used_percent: float, min_available_percent: float
) -> None:
    account, snapshot, reset_at = await prepare_live_reset("primary")
    assert snapshot.primary is not None
    primary = snapshot.primary
    sends = record_warmup_sends(monkeypatch)
    looked_up: list[int] = []
    original_lookup = UsageRepository.reset_transition_candidates

    async def capture_lookup(
        self: UsageRepository, latest: UsageHistory, *, tolerance_seconds: int, minimum_reset_jump_seconds: int
    ) -> list[tuple[UsageHistory, UsageHistory]]:
        looked_up.append(latest.id)
        return await original_lookup(
            self, latest, tolerance_seconds=tolerance_seconds, minimum_reset_jump_seconds=minimum_reset_jump_seconds
        )

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        pytest.fail("Fresh live quota must skip polling")

    monkeypatch.setattr(UsageRepository, "reset_transition_candidates", capture_lookup)
    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    async with SessionLocal() as session:
        await SettingsRepository(session).update(limit_warmup_min_available_percent=min_available_percent)

    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, "primary")
        ineligible = replace(snapshot, primary=replace(primary, used_percent=used_percent))
        await publish_and_wait(ingestor, ineligible, account.id, "primary")
        await run_scheduler_ticks(monkeypatch)
        assert sends == []
        assert looked_up == []
        async with SessionLocal() as session:
            assert await LimitWarmupRepository(session).latest_by_account([account.id]) == {}

        eligible = replace(snapshot, primary=replace(primary, used_percent=20.0))
        await publish_and_wait(ingestor, eligible, account.id, "primary")
        await run_scheduler_ticks(monkeypatch)
        assert sends == [account.id]
        assert len(looked_up) == 1
        async with SessionLocal() as session:
            attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]
            assert (attempt.window, attempt.reset_at) == ("primary", reset_at)
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("historical_used,current_used,send", [(21.0, 20.0, True), (0.0, 21.0, False)])
async def test_anchored_monthly_reset_uses_current_availability(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, historical_used: float, current_used: float, send: bool
) -> None:
    account, _, _ = await prepare_live_reset("monthly", baseline="missing")
    now = utcnow().replace(microsecond=0)
    now_epoch = int(naive_utc_to_epoch(now))
    block_reset_at = now_epoch + 3_600
    reset_at = now_epoch - 50 + 43_200 * 60
    _advance_reset_clocks(monkeypatch, now)
    sends = record_warmup_sends(monkeypatch)

    class WrittenRefresh:
        async def refresh_accounts(
            self, accounts: list[Account], latest_usage: dict[str, UsageHistory]
        ) -> updater.AccountRefreshResult:
            async with SessionLocal() as session:
                await UsageRepository(session).add_entry(
                    account.id,
                    current_used,
                    window="monthly",
                    recorded_at=now - timedelta(seconds=10),
                    reset_at=reset_at,
                    window_minutes=43_200,
                )
            return updater.AccountRefreshResult(usage_written=True)

    async def no_persisted_evidence(**kwargs: object) -> dict[tuple[str, str], limit_warmup_service.UsageResetEvidence]:
        return {}

    monkeypatch.setattr(refresh_scheduler, "build_background_usage_updater", WrittenRefresh)
    monkeypatch.setattr(refresh_scheduler, "recover_current_reset_evidence", no_persisted_evidence)
    async with SessionLocal() as session:
        assert await AccountsRepository(session).update_status(
            account.id, AccountStatus.RATE_LIMITED, reset_at=block_reset_at, blocked_at=now_epoch - 120
        )
        await SettingsRepository(session).update(limit_warmup_min_available_percent=80.0)
        usage_repo = UsageRepository(session)
        for seconds_ago, deadline, used in ((90, block_reset_at, 100.0), (50, reset_at, historical_used)):
            await usage_repo.add_entry(
                account.id,
                used,
                window="monthly",
                recorded_at=now - timedelta(seconds=seconds_ago),
                reset_at=deadline,
                window_minutes=43_200,
            )
    await run_scheduler_ticks(monkeypatch)
    assert sends == ([account.id] if send else [])
    async with SessionLocal() as session:
        stored_account = await session.get(Account, account.id)
        assert stored_account is not None and stored_account.status == AccountStatus.ACTIVE
        attempts = await LimitWarmupRepository(session).latest_by_account([account.id])
        if send:
            assert (attempts[account.id].window, attempts[account.id].reset_at) == ("monthly", reset_at)
        else:
            assert attempts == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("window_minutes,deadline_offset", [(None, 0), (10_080, 120)])
async def test_live_scheduled_reset_does_not_require_an_exact_new_window_start(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, window_minutes: int | None, deadline_offset: int
) -> None:
    account, snapshot, reset_at = await prepare_live_reset("secondary")
    secondary = snapshot.secondary
    assert secondary is not None
    snapshot = replace(
        snapshot, secondary=replace(secondary, window_minutes=window_minutes, reset_at=reset_at + deadline_offset)
    )
    sends = record_warmup_sends(monkeypatch)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        pytest.fail("Fresh live quota must skip polling")

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, "secondary")
        await run_scheduler_ticks(monkeypatch)
        assert sends == [account.id]
        async with SessionLocal() as session:
            attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]
        assert attempt.reset_at == reset_at + deadline_offset
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
async def test_live_reset_survives_a_late_restart_before_its_delayed_deadline(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    account, snapshot, reset_at = await prepare_live_reset("secondary")
    secondary = snapshot.secondary
    assert secondary is not None
    snapshot = replace(snapshot, secondary=replace(secondary, reset_at=reset_at + 120))
    sends = record_warmup_sends(monkeypatch)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        pytest.fail("The newly ingested snapshot must keep the restarted scheduler's poll fresh")

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, "secondary")
        late_now = utcnow() + timedelta(seconds=604_810)
        _advance_reset_clocks(monkeypatch, late_now)
        # Advance the persistence clock as well, so this is an actual fresh live write.
        monkeypatch.setattr(live_ingest, "utcnow", lambda: late_now)
        monkeypatch.setattr(usage_repository, "utcnow", lambda: late_now)
        snapshot = replace(snapshot, primary=LiveUsageWindow(0.0, 300, int(naive_utc_to_epoch(late_now)) + 18_000))
        await publish_and_wait(ingestor, snapshot, account.id, "secondary")
        async with SessionLocal() as session:
            await AdditionalUsageRepository(session).add_entry(
                account.id,
                "codex",
                "codex",
                "secondary",
                0.0,
                reset_at=reset_at + 120,
                window_minutes=10_080,
                recorded_at=late_now,
                quota_key="codex",
            )
        await run_scheduler_ticks(monkeypatch)
        assert sends == [account.id]
        async with SessionLocal() as session:
            attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]
        assert attempt.reset_at == reset_at + 120
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["primary", "monthly"])
async def test_live_snapshot_during_skipped_poll_does_not_enable_non_reset_triggers(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, window: str
) -> None:
    account, snapshot, _ = await prepare_live_reset(window, baseline="missing")
    sends = record_warmup_sends(monkeypatch)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        pytest.fail("The real updater must skip fresh live usage")

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    original_refresh = updater.UsageUpdater.refresh_accounts

    async def refresh_then_ingest(
        self: updater.UsageUpdater, accounts: list[Account], latest_usage: Mapping[str, UsageHistory]
    ) -> updater.AccountRefreshResult:
        written = await original_refresh(self, accounts, latest_usage)
        assert written.usage_written is False
        await publish_and_wait(ingestor, snapshot, account.id, window)
        return written

    monkeypatch.setattr(updater.UsageUpdater, "refresh_accounts", refresh_then_ingest)
    async with SessionLocal() as session:
        await SettingsRepository(session).update(
            limit_warmup_windows="secondary", limit_warmup_staggered_idle_enabled=window == "primary"
        )
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, window)
        await run_scheduler_ticks(monkeypatch)
        assert sends == []
        async with SessionLocal() as session:
            assert await LimitWarmupRepository(session).latest_by_account([account.id]) == {}
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("jitter_seconds", [6, 30, 59])
async def test_live_reset_survives_same_window_jitter_and_deduplicates_claims(
    db_setup: bool, monkeypatch: pytest.MonkeyPatch, jitter_seconds: int
) -> None:
    account, snapshot, reset_at = await prepare_live_reset("primary")
    sends = record_warmup_sends(monkeypatch)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        pytest.fail("Fresh live quota must skip polling")

    monkeypatch.setattr(updater, "fetch_usage", fetch_usage)
    ingestor = LiveUsageIngestor(queue_size=8, write_min_interval_seconds=0)
    ingestor.start()
    try:
        await publish_and_wait(ingestor, snapshot, account.id, "primary")
        assert snapshot.primary is not None
        jittered = replace(
            snapshot,
            primary=replace(snapshot.primary, reset_at=reset_at + jitter_seconds, used_percent=2.0),
        )
        await publish_and_wait(ingestor, jittered, account.id, "primary")
        await run_scheduler_ticks(monkeypatch)
        assert sends == [account.id]

        # A further same-window jitter write under 60s must reuse the existing claim.
        further = replace(
            snapshot,
            primary=replace(snapshot.primary, reset_at=reset_at + jitter_seconds, used_percent=3.0),
        )
        await publish_and_wait(ingestor, further, account.id, "primary")
        await run_scheduler_ticks(monkeypatch)
        assert sends == [account.id]

        async with SessionLocal() as session:
            attempt = (await LimitWarmupRepository(session).latest_by_account([account.id]))[account.id]
        assert (attempt.window, attempt.reset_at) == ("primary", reset_at)
    finally:
        await ingestor.stop()


@pytest.mark.asyncio
async def test_scheduler_staggered_idle_reaches_nonzero_slot_with_sliding_reset_and_mixed_weekly_cohort(
    db_setup: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del db_setup
    from app.core.crypto import TokenEncryptor
    from app.core.usage.models import RateLimitPayload, UsageWindow

    encryptor = TokenEncryptor()
    grid_start = 1_767_222_000  # divisible by 18_000 (5h)
    initial_now = datetime.fromtimestamp(grid_start, tz=timezone.utc).replace(tzinfo=None)
    _advance_reset_clocks(monkeypatch, initial_now)

    def _make_account(account_id: str) -> Account:
        return Account(
            id=account_id,
            chatgpt_account_id=f"workspace-{account_id}",
            email=f"{account_id}@example.com",
            plan_type="plus",
            access_token_encrypted=encryptor.encrypt("access"),
            refresh_token_encrypted=encryptor.encrypt("refresh"),
            id_token_encrypted=encryptor.encrypt("id"),
            last_refresh=initial_now,
            status=AccountStatus.ACTIVE,
            limit_warmup_enabled=True,
        )

    accounts = [
        _make_account("a-weekly"),
        _make_account("b-short"),
        _make_account("c-weekly"),
        _make_account("d-short"),
    ]
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        for account in accounts:
            await accounts_repo.upsert(account)
        await SettingsRepository(session).update(
            limit_warmup_enabled=True,
            limit_warmup_windows="secondary",
            limit_warmup_model="gpt-5.1-codex-mini",
            limit_warmup_staggered_idle_enabled=True,
            limit_warmup_idle_threshold_percent=1.0,
            limit_warmup_cooldown_seconds=3600,
        )

    sends = record_warmup_sends(monkeypatch)
    stabilized_reset_at: dict[str, int] = {}

    class _Leader:
        async def run_if_leader(self, fn):
            return await fn()

    current_fetch_account_id: list[str] = []
    original_refresh_accounts = updater.UsageUpdater.refresh_accounts

    async def tracked_refresh_accounts(self, target_accounts: list[Account], latest_usage):
        assert len(target_accounts) == 1
        current_fetch_account_id.append(target_accounts[0].id)
        try:
            return await original_refresh_accounts(self, target_accounts, latest_usage)
        finally:
            current_fetch_account_id.pop()

    async def fake_fetch_usage(**kwargs: object) -> UsagePayload:
        account_id = current_fetch_account_id[-1]
        if account_id in {"a-weekly", "c-weekly"}:
            return UsagePayload(
                plan_type="plus",
                rate_limit=RateLimitPayload(
                    primary_window=UsageWindow(
                        used_percent=0.0,
                        reset_after_seconds=604_800,
                        limit_window_seconds=604_800,
                    ),
                    secondary_window=None,
                ),
            )
        fixed_reset_at = stabilized_reset_at.get(account_id)
        return UsagePayload(
            plan_type="plus",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=0.0,
                    reset_at=fixed_reset_at,
                    reset_after_seconds=None if fixed_reset_at is not None else 18_000,
                    limit_window_seconds=18_000,
                ),
                secondary_window=UsageWindow(
                    used_percent=0.0,
                    reset_after_seconds=604_800,
                    limit_window_seconds=604_800,
                ),
            ),
        )

    monkeypatch.setattr(refresh_scheduler, "_get_leader_election", lambda: _Leader())
    monkeypatch.setattr(updater.UsageUpdater, "refresh_accounts", tracked_refresh_accounts)
    monkeypatch.setattr(updater, "fetch_usage", fake_fetch_usage)

    scheduler = refresh_scheduler.UsageRefreshScheduler(interval_seconds=60, enabled=True)

    # Cycle 1 at grid_start + 120s (after slot 0 grace, before slot 1 = 9_000s):
    # scheduler learns a-weekly and c-weekly are weekly-only.
    for slice_idx in range(4):
        tick_now = datetime.fromtimestamp(grid_start + 120 + slice_idx * 15, tz=timezone.utc).replace(tzinfo=None)
        _advance_reset_clocks(monkeypatch, tick_now)
        await scheduler._refresh_once()
    assert sends == []

    # At d-short's slot (9_000s for the 2-account short cohort [b-short, d-short],
    # rather than 13_500s for 4 accounts), sliding reset_after_seconds=18_000 still
    # triggers d-short's pre-start once.
    for slice_idx in range(4):
        tick_now = datetime.fromtimestamp(grid_start + 9_000 + slice_idx * 15, tz=timezone.utc).replace(tzinfo=None)
        _advance_reset_clocks(monkeypatch, tick_now)
        await scheduler._refresh_once()
    assert sends == ["d-short"]

    async with SessionLocal() as session:
        d_attempt = (await LimitWarmupRepository(session).latest_by_account(["d-short"]))["d-short"]
    assert d_attempt.window == "primary_idle"
    assert d_attempt.status == "succeeded"

    # Once upstream locks d-short's real 5h window at that reset deadline,
    # reaching d-short's slot inside the newly started window (past 3600s cooldown)
    # must remain deduplicated.
    stabilized_reset_at["d-short"] = d_attempt.reset_at
    slot_in_established_window = (d_attempt.reset_at - 18_000) + 9_000
    for slice_idx in range(4):
        tick_now = datetime.fromtimestamp(slot_in_established_window + slice_idx * 15, tz=timezone.utc).replace(
            tzinfo=None
        )
        _advance_reset_clocks(monkeypatch, tick_now)
        await scheduler._refresh_once()
    assert sends == ["d-short"]
