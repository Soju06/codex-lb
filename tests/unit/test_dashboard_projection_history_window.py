from __future__ import annotations

from datetime import datetime, timedelta
from typing import cast

import pytest

from app.db.models import UsageHistory
from app.modules.dashboard.repository import DashboardRepository
from app.modules.dashboard.service import (
    _load_projection_histories,
)

pytestmark = pytest.mark.unit


class _RecordingRepo:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def bulk_usage_history_since(
        self,
        account_ids,
        window,
        since,
        *,
        cutoffs=None,
        per_account_row_cap=None,
        uncapped_recent_floor=None,
    ):
        self.calls.append(
            {
                "account_ids": list(account_ids),
                "window": window,
                "since": since,
                "cutoffs": cutoffs,
                "per_account_row_cap": per_account_row_cap,
                "uncapped_recent_floor": uncapped_recent_floor,
            }
        )
        return {}


def _usage_entry(account_id: str, window: str, window_minutes: int, recorded_at: datetime) -> UsageHistory:
    return UsageHistory(
        id=1,
        account_id=account_id,
        used_percent=10.0,
        window=window,
        window_minutes=window_minutes,
        recorded_at=recorded_at,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("smoothing_window_minutes", "expected_floor_minutes"),
    [
        (240, 360),
        (30, 360),
    ],
)
async def test_projection_history_fetch_reads_every_sample_inside_each_account_cutoff(
    smoothing_window_minutes: int,
    expected_floor_minutes: int,
) -> None:
    now = datetime(2026, 8, 16, 12, 0, 0)
    repo = _RecordingRepo()
    primary_usage = {
        "acc1": _usage_entry("acc1", "primary", 300, now - timedelta(minutes=1)),
    }
    secondary_usage = {
        "acc1": _usage_entry("acc1", "secondary", 10080, now - timedelta(minutes=1)),
    }

    await _load_projection_histories(
        cast(DashboardRepository, repo),
        primary_usage,
        secondary_usage,
        now,
        smoothing_window_minutes=smoothing_window_minutes,
    )

    assert len(repo.calls) == 2
    assert {call["window"] for call in repo.calls} == {"primary", "secondary"}
    for call in repo.calls:
        assert call["per_account_row_cap"] == 0
        assert call["cutoffs"] is not None
        lookback = 300 if call["window"] == "primary" else expected_floor_minutes
        assert call["since"] == now - timedelta(minutes=lookback)
        assert call["cutoffs"] == {"acc1": call["since"]}
        assert call["uncapped_recent_floor"] == now - timedelta(minutes=expected_floor_minutes)


@pytest.mark.asyncio
@pytest.mark.parametrize("include_primary", [True, False])
async def test_weekly_only_primary_source_account_keeps_floor_on_primary_fetch(include_primary: bool) -> None:
    """Weekly-only accounts whose history source is the primary stream feed
    ``secondary_history`` (weekly pace) from the PRIMARY bulk fetch, so that
    fetch must cover the same six hours."""
    now = datetime(2026, 8, 16, 12, 0, 0)
    repo = _RecordingRepo()
    # A weekly-only account: the primary stream carries the 7-day window and
    # there is no secondary row at all.
    primary_usage = {
        "weekly": _usage_entry("weekly", "primary", 10080, now - timedelta(minutes=1)),
    }
    secondary_usage: dict[str, UsageHistory] = {}

    await _load_projection_histories(
        cast(DashboardRepository, repo),
        primary_usage,
        secondary_usage,
        now,
        smoothing_window_minutes=30,
        include_primary=include_primary,
    )

    assert [call["window"] for call in repo.calls] == ["primary"]
    (call,) = repo.calls
    assert call["account_ids"] == ["weekly"]
    assert call["cutoffs"] == {"weekly": now - timedelta(hours=6)}
    assert call["per_account_row_cap"] == 0
    assert call["uncapped_recent_floor"] == now - timedelta(hours=6)
