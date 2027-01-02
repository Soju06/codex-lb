"""Keep the account-pool gauges current between ``account_routing`` bumps."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from sqlalchemy import select

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.metrics.prometheus import PROMETHEUS_AVAILABLE, accounts_available
from app.core.scheduling.task_shutdown import stop_task_after_grace
from app.db.models import Account
from app.db.session import get_background_session
from app.modules.accounts.quota_metrics import publish_account_quota_metrics
from app.modules.proxy.account_cache import publish_account_status_counts
from app.modules.proxy.account_eligibility import account_is_routing_eligible

logger = logging.getLogger(__name__)

PUBLISH_INTERVAL_SECONDS = 15.0


@dataclass(slots=True)
class AccountPoolMetricsScheduler:
    """Publish the account-pool gauges from committed rows on a fixed interval.

    ``rate_limited`` and ``quota_exceeded`` writes do not bump ``account_routing``,
    and a token expires without any write, so neither reaches the gauges through
    the routing snapshot. This loop only reads accounts: it never touches the
    snapshot or its local marks. It is not leader-gated because every process
    serves its own registry.
    """

    interval_seconds: float
    enabled: bool
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> None:
        if not self.enabled or (self._task and not self._task.done()):
            return
        self._stop.clear()
        # An unset gauge scrapes as 0, which reads as an empty pool, so publish
        # once before the metrics server starts.
        await self._publish_once()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if not self._task:
            return
        self._stop.set()
        await stop_task_after_grace(self._task)
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                await self._publish_once()

    async def _publish_once(self) -> None:
        try:
            await publish_account_pool_metrics()
        except Exception:
            logger.warning("Account pool metrics update failed; gauges keep their last values", exc_info=True)
        try:
            await publish_account_quota_metrics()
        except Exception:
            logger.warning("Account quota metrics update failed; gauges keep their last values", exc_info=True)


async def publish_account_pool_metrics() -> None:
    """Set the account-pool gauges from the committed account rows."""
    async with get_background_session() as session:
        result = await session.execute(
            select(Account.id, Account.status, Account.deactivation_reason, Account.access_token_encrypted)
        )
        rows = result.all()
    # Count before setting either gauge, so a failure leaves both unchanged.
    encryptor = TokenEncryptor()
    now = time.time()
    available = sum(
        account_is_routing_eligible(status, reason, access_token, encryptor, now=now)
        for _, status, reason, access_token in rows
    )
    publish_account_status_counts({account_id: status for account_id, status, _, _ in rows})
    if accounts_available is not None:
        accounts_available.set(available)


def build_account_pool_metrics_scheduler() -> AccountPoolMetricsScheduler:
    return AccountPoolMetricsScheduler(
        interval_seconds=PUBLISH_INTERVAL_SECONDS,
        enabled=get_settings().metrics_enabled and PROMETHEUS_AVAILABLE,
    )
