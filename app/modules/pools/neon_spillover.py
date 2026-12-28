from __future__ import annotations

from typing import Any

from app.core.providers import normalize_provider_name
from app.core.utils.task_class import normalize_task_class
from app.modules.accounts.schemas import AccountSummary
from app.modules.pools.account_rows import agent_windows, headroom_usable

NEON_FIVE_HOUR_SPILLOVER_PCT = 15.0
_NEON_WEEKLY_DRAIN_FLOOR_PCT = 10.0
_OPUS_SPILLOVER_MIN_SEATS = 2
_OPUS_SPILLOVER_MIN_FIVE_HOUR_PCT = 25.0
_OPUS_SPILLOVER_MIN_WEEKLY_PCT = 15.0
OPUS_FORBIDDEN_TASK_CLASSES: frozenset[str] = frozenset(
    {
        "e2e_browser_cua",
        "browser_cua_multimodal_qa",
        "tight_spec_worker",
        "lightweight_meta",
        "lightweight_readonly_meta",
        "high_volume_batch_fallback",
    }
)


def is_opus_allowed(task_class: str | None = None, allow_opus: bool | None = None) -> tuple[bool, str | None]:
    normalized = normalize_task_class(task_class)
    if allow_opus is False or normalized in OPUS_FORBIDDEN_TASK_CLASSES:
        return False, normalized
    return True, normalized


def anthropic_health(summaries: list[AccountSummary]) -> dict[str, Any]:
    rows = [summary for summary in summaries if normalize_provider_name(summary.provider) == "anthropic"]
    usable = [summary for summary in rows if headroom_usable(summary)]
    fable_usable = sum(1 for summary in usable if summary.fable_eligible is True)
    five_hour_vals = [
        remaining
        for summary in usable
        for kind, remaining, _ in agent_windows(summary)
        if kind == "5h" and remaining is not None
    ]
    weekly_vals = [
        remaining
        for summary in usable
        for kind, remaining, _ in agent_windows(summary)
        if kind == "weekly" and remaining is not None
    ]
    five_hour_avg = round(sum(five_hour_vals) / len(five_hour_vals), 2) if five_hour_vals else None
    weekly_avg = round(sum(weekly_vals) / len(weekly_vals), 2) if weekly_vals else None
    opus_spillover_eligible = (
        len(usable) >= _OPUS_SPILLOVER_MIN_SEATS
        and (five_hour_avg is None or five_hour_avg >= _OPUS_SPILLOVER_MIN_FIVE_HOUR_PCT)
        and (weekly_avg is None or weekly_avg >= _OPUS_SPILLOVER_MIN_WEEKLY_PCT)
    )
    return {
        "total_seats": len(rows),
        "opus_usable_seats": len(usable),
        "fable_usable_seats": fable_usable,
        "five_hour_remaining_pct": five_hour_avg,
        "weekly_remaining_pct": weekly_avg,
        "opus_spillover_eligible": opus_spillover_eligible,
    }


def effective_five_hour_remaining_pct(logins: Any, fallback_pct: float | None) -> float | None:
    strong = [
        seat.five_hour_remaining_pct
        for seat in logins.seats
        if seat.usable
        and seat.five_hour_remaining_pct is not None
        and (seat.weekly_remaining_pct is None or seat.weekly_remaining_pct > _NEON_WEEKLY_DRAIN_FLOOR_PCT)
    ]
    if strong:
        return round(max(strong), 2)
    bounded = [
        min(seat.five_hour_remaining_pct, seat.weekly_remaining_pct)
        if seat.weekly_remaining_pct is not None
        else seat.five_hour_remaining_pct
        for seat in logins.seats
        if seat.usable and seat.five_hour_remaining_pct is not None
    ]
    if bounded:
        return round(max(bounded), 2)
    return fallback_pct
