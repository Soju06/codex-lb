from __future__ import annotations

import re
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace

from app.core.balancer.tiers import reserve_floors
from app.core.config.settings import get_settings
from app.core.utils.time import naive_utc_to_epoch
from app.db.models import AdditionalUsageHistory, StickySessionKind, UsageHistory
from app.modules.proxy.load_balancer_policy import AccountSelection
from app.modules.proxy.quota_eligibility_cache import AnthropicQuotaEligibility

UsageReading = UsageHistory | AdditionalUsageHistory

MAX_READING_AGE_SECONDS = 1800
_LONG_WINDOW_MINUTES = 1440
_ENTRYPOINT = re.compile(r"^claude-cli/\S+ \(external, ([A-Za-z0-9_-]+)[,)]")


@dataclass(frozen=True, slots=True)
class FloorBlock:
    until: int | None


def is_owner_traffic(useragent: str | None) -> bool:
    match = _ENTRYPOINT.match(useragent or "")
    if match is None:
        return False
    return match.group(1) in {part.strip() for part in get_settings().pool_reserve_owner_entrypoints.split(",")}


def over_floor(account_id: str, reading: UsageReading | None, *, now: float) -> FloorBlock | None:
    floor = reserve_floors().get(account_id)
    if floor is None or reading is None or reading.used_percent is None:
        return None
    if reading.reset_at is not None and reading.reset_at <= now:
        return None
    return FloorBlock(reading.reset_at) if float(reading.used_percent) >= 100.0 - floor else None


def floor_block(
    account_id: str,
    readings: Iterable[UsageReading | None],
    *,
    now: float | None = None,
) -> FloorBlock | None:
    if account_id not in reserve_floors():
        return None
    current = time.time() if now is None else now
    resets: list[int] = []
    blocked = False
    long_window_known = False
    for reading in readings:
        if reading is None or reading.used_percent is None:
            continue
        fresh = current - naive_utc_to_epoch(reading.recorded_at) <= MAX_READING_AGE_SECONDS
        if fresh and (reading.window_minutes or 0) >= _LONG_WINDOW_MINUTES:
            long_window_known = True
        block = over_floor(account_id, reading, now=current)
        if block is not None and (fresh or block.until is not None):
            blocked = True
            if block.until is not None:
                resets.append(block.until)
        elif not fresh and reading.reset_at is not None and reading.reset_at > current:
            blocked = True
    if not blocked and long_window_known:
        return None
    return FloorBlock(max(resets) if resets else None)


def agent_eligibility(eligibility: AnthropicQuotaEligibility) -> AnthropicQuotaEligibility:
    blocks = {
        account_id: until
        for account_id, until in eligibility.reserve_floor_blocks.items()
        if account_id in eligibility.account_ids
    }
    if not blocks:
        return eligibility
    remaining = [account_id for account_id in eligibility.account_ids if account_id not in blocks]
    floor_resets = () if remaining else blocks.values()
    resets = [reset for reset in (eligibility.next_reset_at, *floor_resets) if reset is not None]
    return replace(
        eligibility,
        account_ids=remaining,
        preferred_account_ids=tuple(
            account_id for account_id in eligibility.preferred_account_ids if account_id not in blocks
        ),
        paid_fallback_account_ids=eligibility.paid_fallback_account_ids - blocks.keys(),
        burn_first_account_ids=eligibility.burn_first_account_ids - blocks.keys(),
        blocked_count=eligibility.blocked_count + len(blocks),
        next_reset_at=min(resets) if resets else None,
        reserve_floor_count=len(blocks),
    )


def is_hard_sticky(kind: StickySessionKind | None, account_id: object, candidates: Collection[str]) -> bool:
    if kind != StickySessionKind.CODEX_SESSION or not isinstance(account_id, str):
        return False
    return account_id in candidates or not reserve_floors()


def selection_passes(*candidates: list[str]) -> list[list[str]]:
    floored = reserve_floors()
    passes: list[list[str]] = []
    for last_resort in (False, True):
        for account_ids in candidates:
            pool = [account_id for account_id in account_ids if (account_id in floored) is last_resort]
            if pool and pool not in passes:
                passes.append(pool)
    return passes


def refusal_to_report(failures: list[AccountSelection]) -> AccountSelection:
    if not reserve_floors():
        return failures[-1]
    timed = [failure for failure in failures if failure.retry_at is not None]
    return min(timed, key=lambda failure: failure.retry_at) if timed else failures[0]
