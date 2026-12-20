from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.balancer import reauth_reason_blocks_routing
from app.core.cache.invalidation import (
    NAMESPACE_ACCOUNT_ROUTING,
    NAMESPACE_ACCOUNT_SELECTION,
    get_cache_invalidation_poller,
)
from app.core.clock import REAL_SCHEDULER, Scheduler, scheduler_for
from app.core.metrics.prometheus import PROMETHEUS_AVAILABLE, accounts_total
from app.core.shutdown import wait_for_tasks_to_drain
from app.core.utils.shared_future import wait_on_shared_future
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal, close_session

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.modules.proxy.load_balancer import SelectionInputs

logger = logging.getLogger(__name__)

_AssignedAccountsKey = tuple[str, ...] | None
_CacheKey = tuple[str | None, str | None, str | None, str, _AssignedAccountsKey]


@dataclass(slots=True)
class _CachedSelectionInputs:
    data: SelectionInputs
    expires_at: float


class AccountSelectionCache:
    def __init__(self, ttl_seconds: int | None = None) -> None:
        if ttl_seconds is None:
            import sys

            ttl_seconds = 0 if "pytest" in sys.modules else 5
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must be non-negative")
        self._ttl_seconds = ttl_seconds
        self._cache: dict[_CacheKey, _CachedSelectionInputs] = {}
        self._lock = anyio.Lock()
        self._generation: int = 0

    @property
    def generation(self) -> int:
        return self._generation

    async def get(self, key: _CacheKey = (None, None, None, "", None)) -> SelectionInputs | None:
        if self._ttl_seconds == 0:
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        if time.monotonic() >= entry.expires_at:
            return None
        return entry.data

    async def set(
        self,
        data: SelectionInputs,
        key: _CacheKey = (None, None, None, "", None),
        *,
        generation: int | None = None,
    ) -> None:
        async with self._lock:
            if generation is not None and generation != self._generation:
                return
            self._cache[key] = _CachedSelectionInputs(
                data=data,
                expires_at=time.monotonic() + self._ttl_seconds,
            )

    def invalidate(self, *, propagate: bool = True) -> None:
        """Invalidate the local cache and, unless ``propagate`` is False, enqueue a
        coalesced cross-replica ``account_selection`` bump.

        The cache-invalidation poller callback registers ``propagate=False`` so a
        remote bump never re-bumps (feedback-loop prevention).
        """
        self._generation += 1
        self._cache.clear()
        if propagate:
            poller = get_cache_invalidation_poller()
            if poller is not None:
                request_bump = getattr(poller, "request_bump_local", poller.request_bump)
                request_bump(NAMESPACE_ACCOUNT_SELECTION)


_ROUTING_UNAVAILABLE_STATUSES = frozenset(
    {
        AccountStatus.PAUSED,
        AccountStatus.DEACTIVATED,
    }
)
_OBSERVE_MISSING_STATUS_TIMEOUT_SECONDS = 1.0


class RoutingAvailabilityCache:
    """Cluster-coherent view of which accounts are unavailable for routing.

    The cache keeps a snapshot of committed account statuses (``{account_id: status}``)
    along with deactivation reasons and credential fingerprints,
    seeded at poller start and rebuilt on every ``account_routing`` bump. An account is
    routing-unavailable when its committed status is PAUSED / DEACTIVATED, its
    deactivation reason blocks routing, the id is absent from the snapshot, or a local mark
    overlay entry exists (covering the same-replica window between a mark and the
    snapshot rebuild). RATE_LIMITED and QUOTA_EXCEEDED deliberately do NOT map to
    unavailable, preserving cooldown-state bridge-session reuse.

    When the snapshot is unseeded (unit tests, poller not running) the cache degrades
    to the historical process-local set semantics.
    """

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession] | None = None,
        *,
        scheduler: Scheduler | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._scheduler = scheduler or REAL_SCHEDULER
        self._snapshot: dict[str, AccountStatus] | None = None
        self._snapshot_reasons: dict[str, str | None] = {}
        self._snapshot_credentials: dict[str, tuple[bytes | None, bytes | None]] = {}
        self._local_marks: dict[str, object] = {}
        self._local_clears: dict[str, object] = {}
        self._repair_generations: dict[str, int] = {}
        self._block_generations: dict[str, int] = {}
        self._pending_persist_marks: dict[str, tuple[bytes | None, bytes | None] | None] = {}
        self._refresh_lock = anyio.Lock()
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

    @property
    def seeded(self) -> bool:
        return self._snapshot is not None

    @staticmethod
    def _is_state_blocking(status: AccountStatus | None, reason: str | None) -> bool:
        return status is None or status in _ROUTING_UNAVAILABLE_STATUSES or reauth_reason_blocks_routing(reason)

    def _advance_repair_generation(self, account_id: str) -> None:
        self._repair_generations[account_id] = self._repair_generations.get(account_id, 0) + 1

    def _advance_block_generation(self, account_id: str) -> None:
        self._block_generations[account_id] = self._block_generations.get(account_id, 0) + 1

    def mark_unavailable(self, account_id: str) -> None:
        self._local_clears.pop(account_id, None)
        self._local_marks[account_id] = object()
        self._advance_block_generation(account_id)
        # Durable persistence has landed; retire any pending quarantine marker so
        # a subsequent remote repair cannot stay masked by it.
        self._pending_persist_marks.pop(account_id, None)
        _request_account_routing_bump()

    def mark_unavailable_pending_persist(
        self,
        account_id: str,
        *,
        refresh_token_encrypted: bytes | None = None,
        access_token_encrypted: bytes | None = None,
    ) -> None:
        """Keep a local routing block until its durable status or repair is observed."""
        self._local_clears.pop(account_id, None)
        self._local_marks[account_id] = object()
        self._advance_block_generation(account_id)
        if refresh_token_encrypted is not None or access_token_encrypted is not None:
            expected_credentials: tuple[bytes | None, bytes | None] | None = (
                refresh_token_encrypted,
                access_token_encrypted,
            )
        else:
            expected_credentials = self._snapshot_credentials.get(account_id)
        self._pending_persist_marks[account_id] = expected_credentials
        _request_account_routing_bump()

    def repair_generation(self, account_id: str) -> int:
        return self._repair_generations.get(account_id, 0)

    def block_generation(self, account_id: str) -> int:
        return self._block_generations.get(account_id, 0)

    def mark_unavailable_if_unrepaired(
        self,
        account_id: str,
        expected_repair_generation: int,
        *,
        notify_on_mismatch: bool = False,
    ) -> bool:
        if self._repair_generations.get(account_id, 0) != expected_repair_generation:
            if notify_on_mismatch:
                _request_account_routing_bump()
            return False
        self.mark_unavailable(account_id)
        return True

    def clear_unavailable_if_unblocked(self, account_id: str, expected_block_generation: int) -> bool:
        if self._block_generations.get(account_id, 0) != expected_block_generation:
            return False
        if not self.is_unavailable(account_id):
            return False
        self.clear_unavailable(account_id)
        return True

    def clear_unavailable(self, account_id: str) -> None:
        self._local_marks.pop(account_id, None)
        self._pending_persist_marks.pop(account_id, None)
        self._local_clears[account_id] = object()
        self._advance_repair_generation(account_id)
        if self._snapshot is not None:
            self._snapshot[account_id] = AccountStatus.ACTIVE
            self._snapshot_reasons.pop(account_id, None)
        _request_account_routing_bump()

    def is_unavailable(self, account_id: str) -> bool:
        if account_id in self._local_marks:
            return True
        snapshot = self._snapshot
        if snapshot is None:
            return False
        status = snapshot.get(account_id)
        if status is None:
            return True
        reason = self._snapshot_reasons.get(account_id)
        return status in _ROUTING_UNAVAILABLE_STATUSES or reauth_reason_blocks_routing(reason)

    def is_locally_unavailable(self, account_id: str) -> bool:
        return account_id in self._local_marks

    def _start_session_close(
        self,
        session: AsyncSession,
        *,
        scheduler: Scheduler,
    ) -> asyncio.Task[None]:
        task = scheduler.create_task(
            self._close_session(session),
            name="routing-availability-cache-session-close",
        )
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._finish_cleanup_task)
        return task

    async def _close_session(self, session: AsyncSession) -> None:
        await close_session(session)

    def _finish_cleanup_task(self, task: asyncio.Task[None]) -> None:
        try:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.warning("Routing availability cache session cleanup failed", exc_info=exc)
        finally:
            self._cleanup_tasks.discard(task)

    async def drain_cleanup_tasks(self, timeout_seconds: float) -> bool:
        """Wait for deferred session cleanup tasks to finish before shutdown."""
        pending = await wait_for_tasks_to_drain(self._cleanup_tasks, timeout_seconds)
        for task in sorted(pending, key=lambda pending_task: pending_task.get_name()):
            logger.warning(
                "Routing availability cache cleanup task did not drain before shutdown: %s",
                task.get_name(),
            )
        return not pending

    async def observe_missing_status(self, account_id: str) -> None:
        """Fill a seeded snapshot miss for a newly connected WebSocket."""
        snapshot = self._snapshot
        if snapshot is None or account_id in snapshot or account_id in self._local_marks:
            return
        scheduler = scheduler_for(self)
        try:
            with scheduler.fail_after(_OBSERVE_MISSING_STATUS_TIMEOUT_SECONDS):
                sql_error: SQLAlchemyError | None = None
                async with self._refresh_lock:
                    snapshot = self._snapshot
                    if snapshot is None or account_id in snapshot or account_id in self._local_marks:
                        return
                    factory = self._session_factory or SessionLocal
                    session = factory()
                    status: AccountStatus | None = None
                    reason: str | None = None
                    try:
                        status = await session.scalar(select(Account.status).where(Account.id == account_id))
                        if status == AccountStatus.REAUTH_REQUIRED:
                            reason = await session.scalar(
                                select(Account.deactivation_reason).where(Account.id == account_id)
                            )
                    except SQLAlchemyError as exc:
                        sql_error = exc
                    finally:
                        close_task = self._start_session_close(session, scheduler=scheduler)
                    if sql_error is None:
                        await wait_on_shared_future(close_task)
                        # A pause or deletion may have been marked while the read
                        # was in flight. The local mark stays authoritative.
                        if (
                            status is not None
                            and snapshot is self._snapshot
                            and account_id not in snapshot
                            and account_id not in self._local_marks
                        ):
                            snapshot[account_id] = status
                            self._snapshot_reasons[account_id] = reason
                            if self._is_state_blocking(status, reason):
                                self._advance_block_generation(account_id)
                            elif status != AccountStatus.REAUTH_REQUIRED:
                                self._advance_repair_generation(account_id)
                            _publish_account_status_counts(snapshot)
                if sql_error is not None:
                    await wait_on_shared_future(close_task)
                    raise sql_error
        except (SQLAlchemyError, TimeoutError):
            logger.warning("Could not observe missing WebSocket account status", exc_info=True)

    async def refresh_from_db(self) -> None:
        """Rebuild the snapshot from committed account statuses.

        Local overlay marks whose committed status became routable again are dropped —
        this is what lets a reactivation or re-authentication served by another replica
        clear this replica's marker without a restart. Only marks that already existed
        when this refresh started are eligible to be dropped. A mark added or renewed
        while the SELECT is in flight may reflect a status committed after the read.
        Such marks are preserved and re-evaluated by the next refresh,
        which the mark's own queued ``account_routing`` bump guarantees. Marks created
        while a keyed stream's durable health write is pending remain until a refresh
        observes the committed blocking status or rotated credentials.

        Database errors propagate to the caller: when invoked as an
        ``account_routing`` invalidation callback the poller then leaves the
        namespace version unacknowledged and retries on the next poll cycle, so
        a transient failure cannot make a replica permanently miss a pause,
        deletion, or deactivation.
        """
        # A full refresh and a point observation publish in read order.
        async with self._refresh_lock:
            marks_before_refresh = self._local_marks.copy()
            clears_before_refresh = self._local_clears.copy()
            factory = self._session_factory or SessionLocal
            session = factory()
            try:
                result = await session.execute(
                    select(
                        Account.id,
                        Account.status,
                        Account.deactivation_reason,
                        Account.refresh_token_encrypted,
                        Account.access_token_encrypted,
                    )
                )
                snapshot: dict[str, AccountStatus] = {}
                snapshot_reasons: dict[str, str | None] = {}
                snapshot_credentials: dict[str, tuple[bytes | None, bytes | None]] = {}
                for row in result.all():
                    if len(row) == 2:
                        account_id, status = row[0], row[1]
                        reason = None
                        refresh_token_encrypted = None
                        access_token_encrypted = None
                    else:
                        account_id, status, reason, refresh_token_encrypted, access_token_encrypted = row
                    snapshot[account_id] = status
                    snapshot_reasons[account_id] = reason
                    snapshot_credentials[account_id] = (refresh_token_encrypted, access_token_encrypted)
            finally:
                await close_session(session)
            # Preserve local reactivations/clears made after this refresh began so an
            # older PAUSED/DEACTIVATED read cannot overwrite an intervening reactivation.
            for account_id, clear in self._local_clears.items():
                if clear is not clears_before_refresh.get(account_id):
                    snapshot[account_id] = AccountStatus.ACTIVE
                    snapshot_reasons.pop(account_id, None)
            self._local_clears.clear()
            prev_snapshot = self._snapshot
            prev_snapshot_reasons = self._snapshot_reasons
            prev_snapshot_credentials = self._snapshot_credentials
            prev_local_marks = set(self._local_marks)
            self._snapshot = snapshot
            self._snapshot_reasons = snapshot_reasons
            self._snapshot_credentials = snapshot_credentials
            next_pending_persist_marks: dict[str, tuple[bytes | None, bytes | None] | None] = {}
            for account_id, expected_credentials in self._pending_persist_marks.items():
                if self._local_marks.get(account_id) is not marks_before_refresh.get(account_id):
                    next_pending_persist_marks[account_id] = expected_credentials
                    continue
                status = snapshot.get(account_id)
                if status is None:
                    continue
                reason = snapshot_reasons.get(account_id)
                if status in _ROUTING_UNAVAILABLE_STATUSES or reauth_reason_blocks_routing(reason):
                    continue
                observed_credentials = snapshot_credentials.get(account_id)
                if expected_credentials is None:
                    next_pending_persist_marks[account_id] = observed_credentials
                elif observed_credentials == expected_credentials:
                    next_pending_persist_marks[account_id] = expected_credentials
            self._pending_persist_marks = next_pending_persist_marks
            self._local_marks = {
                account_id: mark
                for account_id, mark in self._local_marks.items()
                if account_id in self._pending_persist_marks
                or mark is not marks_before_refresh.get(account_id)
                or (status := snapshot.get(account_id)) is None
                or status in _ROUTING_UNAVAILABLE_STATUSES
                or reauth_reason_blocks_routing(snapshot_reasons.get(account_id))
            }
            affected_ids = set(snapshot) | prev_local_marks
            if prev_snapshot is not None:
                affected_ids.update(prev_snapshot)
            for account_id in affected_ids:
                mark_dropped = account_id in prev_local_marks and account_id not in self._local_marks
                new_status = snapshot.get(account_id)
                new_reason = snapshot_reasons.get(account_id)
                is_blocking = self._is_state_blocking(new_status, new_reason)
                if prev_snapshot is None:
                    if mark_dropped and not is_blocking:
                        self._advance_repair_generation(account_id)
                    elif is_blocking:
                        self._advance_block_generation(account_id)
                    continue
                old_status = prev_snapshot.get(account_id)
                old_reason = prev_snapshot_reasons.get(account_id)
                was_blocking = self._is_state_blocking(old_status, old_reason)
                creds_changed = account_id in prev_snapshot_credentials and prev_snapshot_credentials.get(
                    account_id
                ) != snapshot_credentials.get(account_id)
                repaired_from_reauth = (
                    old_status == AccountStatus.REAUTH_REQUIRED and new_status != AccountStatus.REAUTH_REQUIRED
                )
                if not is_blocking and (mark_dropped or was_blocking or creds_changed or repaired_from_reauth):
                    self._advance_repair_generation(account_id)
                elif is_blocking and (
                    not was_blocking or old_status != new_status or old_reason != new_reason or creds_changed
                ):
                    self._advance_block_generation(account_id)
            _publish_account_status_counts(snapshot)

    def reset(self) -> None:
        """Drop all state (snapshot back to unseeded). Test isolation helper."""
        self._snapshot = None
        self._snapshot_reasons.clear()
        self._snapshot_credentials.clear()
        self._local_marks.clear()
        self._local_clears.clear()
        self._repair_generations.clear()
        self._block_generations.clear()
        self._pending_persist_marks.clear()


def _publish_account_status_counts(snapshot: Mapping[str, AccountStatus]) -> None:
    """Set ``codex_lb_accounts_total{status}`` from a committed-status snapshot.

    Every ``AccountStatus`` gets a sample, so a status that empties reports 0
    instead of keeping its last value.
    """
    if not PROMETHEUS_AVAILABLE or accounts_total is None:
        return
    counts = Counter(snapshot.values())
    for status in AccountStatus:
        accounts_total.labels(status=status.value).set(counts.get(status, 0))


_account_selection_cache = AccountSelectionCache()
_routing_availability_cache = RoutingAvailabilityCache()


def get_account_selection_cache() -> AccountSelectionCache:
    return _account_selection_cache


def get_routing_availability_cache() -> RoutingAvailabilityCache:
    return _routing_availability_cache


def _request_account_routing_bump() -> None:
    poller = get_cache_invalidation_poller()
    if poller is not None:
        poller.request_bump(NAMESPACE_ACCOUNT_ROUTING)


def mark_account_routing_unavailable(account_id: str) -> None:
    _routing_availability_cache.mark_unavailable(account_id)


def account_routing_repair_generation(account_id: str) -> int:
    return _routing_availability_cache.repair_generation(account_id)


def account_routing_block_generation(account_id: str) -> int:
    return _routing_availability_cache.block_generation(account_id)


def mark_account_routing_unavailable_if_unrepaired(
    account_id: str,
    expected_repair_generation: int,
    *,
    notify_on_mismatch: bool = False,
) -> bool:
    return _routing_availability_cache.mark_unavailable_if_unrepaired(
        account_id,
        expected_repair_generation,
        notify_on_mismatch=notify_on_mismatch,
    )


def clear_account_routing_unavailable_if_unblocked(
    account_id: str,
    expected_block_generation: int,
) -> bool:
    return _routing_availability_cache.clear_unavailable_if_unblocked(account_id, expected_block_generation)


def mark_account_routing_unavailable_pending_persist(
    account_id: str,
    *,
    refresh_token_encrypted: bytes | None = None,
    access_token_encrypted: bytes | None = None,
) -> None:
    _routing_availability_cache.mark_unavailable_pending_persist(
        account_id,
        refresh_token_encrypted=refresh_token_encrypted,
        access_token_encrypted=access_token_encrypted,
    )


def clear_account_routing_unavailable(account_id: str) -> None:
    _routing_availability_cache.clear_unavailable(account_id)


def clear_all_account_routing_unavailable() -> None:
    _routing_availability_cache.reset()


def is_account_routing_unavailable(account_id: str) -> bool:
    return _routing_availability_cache.is_unavailable(account_id)


def is_account_locally_routing_unavailable(account_id: str) -> bool:
    return _routing_availability_cache.is_locally_unavailable(account_id)


async def propagate_account_routing_change() -> bool:
    """Durably bump the ``account_routing`` namespace before returning.

    Used by API-endpoint mutation paths (pause/reactivate/delete, OAuth re-auth,
    proxy-binding reactivation) so the cross-replica signal is written before the
    HTTP response returns. Returns False when no poller is wired or the bump failed
    after retries; the coalesced bump enqueued by ``mark_``/``clear_`` remains the
    fallback path.
    """
    poller = get_cache_invalidation_poller()
    if poller is None:
        return False
    return await poller.bump(NAMESPACE_ACCOUNT_ROUTING)
