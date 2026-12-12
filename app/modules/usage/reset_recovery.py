from __future__ import annotations

import math
import time
from collections.abc import Collection, Mapping, Sequence
from datetime import timezone

from app.core import usage as usage_core
from app.core.config.settings_cache import get_settings_cache
from app.core.openai.host_models import resolve_default_host_model
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import get_background_session
from app.modules.limit_warmup.repository import LimitWarmupRepository
from app.modules.usage.repository import UsageWindowWrite

BLOCK_RESET_MATCH_TOLERANCE_SECONDS = 5
RECOVERABLE_STATUSES = (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED)
HARD_BLOCKED_STATUSES = (AccountStatus.PAUSED, AccountStatus.REAUTH_REQUIRED, AccountStatus.DEACTIVATED)


def reset_confirmed(
    account: Account,
    before: Mapping[str, UsageHistory | None],
    after: Sequence[UsageWindowWrite],
    *,
    operator_reset: bool,
) -> bool:
    """Require a reopened corresponding window, never just a healthy reading."""
    if account.status not in RECOVERABLE_STATUSES or not after:
        return False
    if any(not math.isfinite(row.used_percent) or not 0 <= row.used_percent < 100 for row in after):
        return False
    reported = {row.window for row in after}
    # Match a moved weekly quota only when its old and new slots are
    # unambiguous. Other exhausted windows still need their own evidence.
    moved_weekly = None
    weekly = [row for row in after if usage_core.is_weekly_window_minutes(row.window_minutes)]
    if len(weekly) == 1 and weekly[0].window in ("primary", "secondary") and before.get(weekly[0].window) is None:
        current = weekly[0]
        matches = [(slot, row) for slot, row in before.items() if row and row.window_minutes == current.window_minutes]
        if len(matches) == 1:
            old_slot, previous = matches[0]
            if old_slot in ("primary", "secondary") and old_slot not in reported:
                moved_weekly = previous
                reported.add(old_slot)
    if any(
        row is not None
        and row.used_percent >= 100
        and (row.reset_at is None or row.reset_at > time.time())
        and window not in reported
        for window, row in before.items()
    ):
        return False
    for row in after:
        previous = moved_weekly if moved_weekly is not None and row is weekly[0] else before.get(row.window)
        if previous is None or previous.reset_at is None or row.reset_at is None:
            continue
        if previous.window_minutes != row.window_minutes or not row.window_minutes:
            continue
        if not math.isfinite(previous.used_percent) or row.used_percent >= previous.used_percent:
            continue
        if row.reset_at < previous.reset_at + 60 or row.reset_at <= time.time():
            continue
        if (
            not operator_reset
            and account.blocked_at is not None
            and naive_utc_to_epoch(previous.recorded_at) <= account.blocked_at
        ):
            continue
        if not operator_reset and (account.reset_at is None or abs(previous.reset_at - account.reset_at) > 5):
            continue
        return True
    return False


def reset_credit_cleared_block(
    account: Account,
    *,
    started_at: float,
    baseline: Collection[UsageHistory],
    fresh: Sequence[UsageWindowWrite],
) -> bool:
    """Tie early recovery to the blocked window and pre-consume snapshot."""
    if account.status not in RECOVERABLE_STATUSES or account.blocked_at is None or account.reset_at is None:
        return False
    if account.blocked_at >= math.floor(started_at):
        return False
    tolerance = BLOCK_RESET_MATCH_TOLERANCE_SECONDS
    if any(
        row.recorded_at is not None and row.recorded_at.replace(tzinfo=timezone.utc).timestamp() > started_at
        for row in baseline
    ):
        return False
    matching = [
        row for row in baseline if row.reset_at is not None and abs(row.reset_at - account.reset_at) <= tolerance
    ]
    if len(matching) != 1:
        return False
    previous = matching[0]
    duration = previous.window_minutes
    if previous.reset_at_is_absolute is not True or previous.reset_at is None or not duration:
        return False
    if sum(row.window_minutes == duration for row in baseline) != 1:
        return False
    if not any(row.window in ("primary", "monthly") for row in fresh) and (
        len(baseline) != 1 or not usage_core.is_weekly_window_minutes(duration)
    ):
        return False
    if any(not math.isfinite(row.used_percent) or not 0 <= row.used_percent < 100 for row in fresh):
        return False
    # Weekly observations can move between slots. Match their duration.
    fresh_matches = [row for row in fresh if row.window_minutes == duration]
    if len(fresh_matches) != 1:
        return False
    current = fresh_matches[0]
    if any(
        row.used_percent >= 100
        and (row.reset_at is None or row.reset_at > time.time())
        and not any(candidate.window_minutes == row.window_minutes for candidate in fresh)
        for row in baseline
    ):
        return False
    return (
        math.isfinite(previous.used_percent)
        and current.used_percent < previous.used_percent
        and current.reset_at_is_absolute is True
        and current.reset_at is not None
        and current.reset_at >= previous.reset_at + 60
        and current.reset_at > time.time()
    )


async def rollover_wake_enabled(account: Account) -> bool:
    # A scheduled model invocation uses the operator's warm-up opt-ins.
    return (
        account.status not in HARD_BLOCKED_STATUSES
        and bool(account.chatgpt_account_id)
        and account.limit_warmup_enabled
        and (await get_settings_cache().get()).limit_warmup_enabled
    )


async def claim_rollover_wake(account: Account, windows: Sequence[UsageWindowWrite]) -> int | None:
    """Persist the attempt before I/O, including failures and worker restarts."""
    if not await rollover_wake_enabled(account):
        return None
    for row in windows:
        if (
            not math.isfinite(row.used_percent)
            or row.used_percent < 100
            or row.reset_at_is_absolute is not True
            or row.reset_at is None
            or row.reset_at > time.time()
            or row.window_minutes is None
            or row.window_minutes <= 0
        ):
            continue
        async with get_background_session() as session:
            attempt = await LimitWarmupRepository(session).try_create_attempt(
                account_id=account.id,
                window=f"reset_recovery:{row.window_minutes}",
                reset_at=row.reset_at,
                model=resolve_default_host_model(),
                attempted_at=utcnow(),
                reset_at_tolerance_seconds=BLOCK_RESET_MATCH_TOLERANCE_SECONDS,
                # Old claims lack duration, so an overlapping deadline must
                # count even if the latest report uses a different slot.
                equivalent_windows=(
                    "reset_recovery:primary",
                    "reset_recovery:secondary",
                    "reset_recovery:monthly",
                ),
            )
            if attempt is not None:
                return attempt.id
    return None


async def complete_rollover_wake(attempt_id: int, *, succeeded: bool) -> None:
    async with get_background_session() as session:
        await LimitWarmupRepository(session).complete_attempt(
            attempt_id,
            status="success" if succeeded else "failed",
            completed_at=utcnow(),
            error_code=None if succeeded else "reset_not_confirmed",
        )
