"""Export each account's remaining quota and reset time as Prometheus gauges."""

from __future__ import annotations

import math
import time

from app.core.crypto import TokenEncryptor
from app.core.metrics.prometheus import (
    MULTIPROCESS_MODE,
    GaugeLike,
    account_quota_remaining_percent,
    account_quota_reset_timestamp_seconds,
)
from app.db.models import AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.mappers import build_account_summaries
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.schemas import AccountSummary
from app.modules.usage.repository import UsageRepository

# Usage refresh skips every other status, so their samples would be stale.
_REFRESHED_STATUSES = frozenset({AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED})

_Series = dict[tuple[str, str], float]
_published_remaining: set[tuple[str, str]] = set()
_published_resets: set[tuple[str, str]] = set()


async def publish_account_quota_metrics() -> None:
    """Set the quota gauges from the latest stored usage of each refreshed account."""
    if account_quota_remaining_percent is None or account_quota_reset_timestamp_seconds is None:
        return
    async with get_background_session() as session:
        accounts = [
            account
            for account in await AccountsRepository(session).list_accounts()
            if account.status in _REFRESHED_STATUSES
        ]
        account_ids = [account.id for account in accounts]
        usage = UsageRepository(session)
        # The dashboard's own mapping decides which windows apply to a plan.
        summaries = build_account_summaries(
            accounts=accounts,
            primary_usage=await usage.latest_by_account(window="primary", account_ids=account_ids),
            secondary_usage=await usage.latest_by_account(window="secondary", account_ids=account_ids),
            monthly_usage=await usage.latest_by_account(window="monthly", account_ids=account_ids),
            encryptor=TokenEncryptor(),
            include_auth=False,
        )
    remaining, resets = _quota_series(summaries, now=time.time())
    _replace_series(account_quota_remaining_percent, remaining, _published_remaining)
    _replace_series(account_quota_reset_timestamp_seconds, resets, _published_resets)


def _quota_series(summaries: list[AccountSummary], *, now: float) -> tuple[_Series, _Series]:
    remaining: _Series = {}
    resets: _Series = {}
    for summary in summaries:
        if summary.usage is None:
            continue
        for window, percent, reset_at in (
            ("primary", summary.usage.primary_remaining_percent, summary.reset_at_primary),
            ("secondary", summary.usage.secondary_remaining_percent, summary.reset_at_secondary),
            ("monthly", summary.usage.monthly_remaining_percent, summary.reset_at_monthly),
        ):
            # A sample whose reset has passed says nothing about the current window.
            if percent is None or (reset_at is not None and reset_at.timestamp() <= now):
                continue
            key = (summary.account_id, window)
            remaining[key] = percent
            if reset_at is not None:
                resets[key] = reset_at.timestamp()
    return remaining, resets


def _replace_series(gauge: GaugeLike, values: _Series, published: set[tuple[str, str]]) -> None:
    for account_id, window in published - values.keys():
        if MULTIPROCESS_MODE:
            # prometheus_client cannot remove a series from the shared files.
            gauge.labels(account_id=account_id, window=window).set(math.nan)
        else:
            gauge.remove(account_id, window)
    for (account_id, window), value in values.items():
        gauge.labels(account_id=account_id, window=window).set(value)
    published.clear()
    published.update(values)
