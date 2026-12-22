"""Two-replica cache-invalidation bus tests.

Replica A is either the real app (async_client) or a standalone poller; replica B is a
second set of cache/poller instances sharing the same database, following the
tests/integration/test_multi_replica.py pattern. Pollers are driven via _poll_once()
directly for determinism (no sleeps).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy import delete as sa_delete
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth.api_key_cache import ApiKeyCache, get_api_key_cache
from app.core.cache.invalidation import (
    _NAMESPACE_LOG_LABELS,
    NAMESPACE_ACCOUNT_ROUTING,
    NAMESPACE_ACCOUNT_SELECTION,
    NAMESPACE_API_KEY,
    NAMESPACE_DASHBOARD_USERS,
    NAMESPACE_FIREWALL,
    NAMESPACE_MODEL_REGISTRY,
    NAMESPACE_RESET_CREDITS,
    NAMESPACE_SETTINGS,
    NAMESPACE_UPSTREAM_ROUTE,
    CacheInvalidationPoller,
    get_cache_invalidation_poller,
    set_cache_invalidation_poller,
)
from app.core.config.settings_cache import SettingsCache, get_settings_cache
from app.core.metrics.prometheus import (
    PROMETHEUS_AVAILABLE,
    cache_invalidation_bump_failures_total,
    cache_invalidation_poll_failures_total,
)
from app.db.models import Account, AccountStatus, CacheInvalidation
from app.db.session import SessionLocal, engine
from app.modules.proxy._service.http_bridge.helpers import _http_bridge_session_account_active
from app.modules.proxy.account_cache import (
    AccountSelectionCache,
    RoutingAvailabilityCache,
    get_routing_availability_cache,
    is_account_routing_unavailable,
    mark_account_routing_unavailable,
)
from app.modules.settings.repository import SettingsRepository

if TYPE_CHECKING:
    from app.modules.proxy._service.http_bridge.helpers import _HTTPBridgeSession
    from app.modules.proxy.load_balancer import SelectionInputs

pytestmark = pytest.mark.integration

_INVALIDATION_LOGGER = "app.core.cache.invalidation"


@pytest.fixture
def poller_slot():
    """Save/restore the process-global poller around a test that replaces it."""
    previous = get_cache_invalidation_poller()
    yield
    set_cache_invalidation_poller(previous)


def _make_account(account_id: str, status: AccountStatus = AccountStatus.ACTIVE) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=datetime.now(timezone.utc).replace(tzinfo=None),
        status=status,
        deactivation_reason=None,
    )


async def _insert_account(account_id: str, status: AccountStatus = AccountStatus.ACTIVE) -> None:
    async with SessionLocal() as session:
        session.add(_make_account(account_id, status))
        await session.commit()


async def _set_account_status(account_id: str, status: AccountStatus, reason: str | None = None) -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(Account).where(Account.id == account_id).values(status=status, deactivation_reason=reason)
        )
        await session.commit()


async def _delete_account_row(account_id: str) -> None:
    async with SessionLocal() as session:
        await session.execute(sa_delete(Account).where(Account.id == account_id))
        await session.commit()


async def _namespace_version(namespace: str) -> int | None:
    async with SessionLocal() as session:
        return await session.scalar(select(CacheInvalidation.version).where(CacheInvalidation.namespace == namespace))


def _fake_bridge_session(account: Account) -> "_HTTPBridgeSession":
    return cast("_HTTPBridgeSession", SimpleNamespace(account=account, access_token_expires_at=None))


def _make_replica_b_routing() -> tuple[RoutingAvailabilityCache, CacheInvalidationPoller]:
    cache = RoutingAvailabilityCache(SessionLocal)
    poller = CacheInvalidationPoller(SessionLocal)
    poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, cache.refresh_from_db)
    return cache, poller


@pytest.mark.asyncio
async def test_pause_via_api_marks_peer_routing_unavailable(async_client, db_setup) -> None:
    """Pausing an account through the API on replica A converges on replica B."""
    account_id = "acct-bus-pause"
    await _insert_account(account_id)

    b_cache, b_poller = _make_replica_b_routing()
    await b_cache.refresh_from_db()
    await b_poller._poll_once()
    assert b_cache.is_unavailable(account_id) is False

    response = await async_client.post(f"/api/accounts/{account_id}/pause")
    assert response.status_code == 200

    # The pause endpoint awaits a durable account_routing bump before returning,
    # so a single peer poll converges.
    await b_poller._poll_once()
    assert b_cache.is_unavailable(account_id) is True


@pytest.mark.asyncio
async def test_remote_pause_stops_stale_bridge_session_reuse(db_setup, poller_slot) -> None:
    """A warm bridge session pinned to a stale ACTIVE account snapshot is refused
    once a peer's pause converges over the bus (product path: helpers.py reuse gate)."""
    account_id = "acct-bus-bridge-pause"
    await _insert_account(account_id)

    local_poller = CacheInvalidationPoller(SessionLocal)
    routing_cache = get_routing_availability_cache()
    local_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, routing_cache.refresh_from_db)
    set_cache_invalidation_poller(local_poller)
    await routing_cache.refresh_from_db()
    await local_poller._poll_once()

    stale_session = _fake_bridge_session(_make_account(account_id, AccountStatus.ACTIVE))
    assert _http_bridge_session_account_active(stale_session) is True

    # Replica A pauses the account: committed status write + durable bump.
    await _set_account_status(account_id, AccountStatus.PAUSED)
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True

    await local_poller._poll_once()
    assert _http_bridge_session_account_active(stale_session) is False


@pytest.mark.asyncio
async def test_failed_prime_recovery_stops_stale_bridge_session_reuse(db_setup, poller_slot, monkeypatch) -> None:
    """A failed startup version read must not let the first recovered poll
    acknowledge a later peer pause without refreshing the warmed routing state."""
    account_id = "acct-bus-prime-recovery"
    await _insert_account(account_id)

    # A namespace row already exists before this replica starts, but its
    # baseline read fails transiently.
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    flaky_versions = _FlakySessionFactory(failures=1)
    local_poller = CacheInvalidationPoller(flaky_versions)
    routing_cache = RoutingAvailabilityCache(SessionLocal)
    monkeypatch.setattr("app.modules.proxy.account_cache._routing_availability_cache", routing_cache)
    set_cache_invalidation_poller(local_poller)

    callback_calls = 0

    async def refresh_routing_snapshot() -> None:
        nonlocal callback_calls
        callback_calls += 1
        await routing_cache.refresh_from_db()

    local_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, refresh_routing_snapshot)

    with pytest.raises(RuntimeError, match="baseline version read did not complete"):
        await local_poller.prime()

    # Startup continues and warms an ACTIVE snapshot after the failed prime.
    await routing_cache.refresh_from_db()
    stale_session = _fake_bridge_session(_make_account(account_id, AccountStatus.ACTIVE))
    assert _http_bridge_session_account_active(stale_session) is True

    # A peer pauses the account and advances the version before this replica's
    # first successful background read.
    await _set_account_status(account_id, AccountStatus.PAUSED)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True

    parked = asyncio.Event()

    async def park_background_loop() -> None:
        await parked.wait()

    monkeypatch.setattr(local_poller, "_run", park_background_loop)
    await local_poller.start()
    try:
        await local_poller._poll_once()
        assert callback_calls == 1
        assert _http_bridge_session_account_active(stale_session) is False
    finally:
        await local_poller.stop()


@pytest.mark.asyncio
async def test_reauth_status_clears_legacy_local_routing_marker(db_setup, poller_slot) -> None:
    """A converged REAUTH_REQUIRED snapshot is request-routable and clears any
    stale local overlay left by an older replica's hard-blocking behavior."""
    account_id = "acct-bus-reauth"
    await _insert_account(account_id)

    local_poller = CacheInvalidationPoller(SessionLocal)
    routing_cache = get_routing_availability_cache()
    local_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, routing_cache.refresh_from_db)
    set_cache_invalidation_poller(local_poller)
    await routing_cache.refresh_from_db()
    await local_poller._poll_once()

    # Simulate an old replica committing REAUTH_REQUIRED and adding the former
    # routing-unavailable overlay.
    await _set_account_status(account_id, AccountStatus.REAUTH_REQUIRED)
    mark_account_routing_unavailable(account_id)
    assert is_account_routing_unavailable(account_id) is True

    # A current replica publishes the committed status. REAUTH_REQUIRED itself
    # is now routable, so convergence clears the stale overlay.
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True

    await local_poller._poll_once()
    assert is_account_routing_unavailable(account_id) is False
    reauth_session = _fake_bridge_session(_make_account(account_id, AccountStatus.REAUTH_REQUIRED))
    assert _http_bridge_session_account_active(reauth_session) is True


@pytest.mark.asyncio
async def test_active_snapshot_does_not_clear_revoked_token_routing_mark(db_setup) -> None:
    account_id = "acct-bus-revoked-settlement"
    await _insert_account(account_id)
    routing_cache = RoutingAvailabilityCache(SessionLocal)
    await routing_cache.refresh_from_db()

    routing_cache.mark_unavailable_pending_persist(account_id)
    await routing_cache.refresh_from_db()

    assert routing_cache.is_unavailable(account_id) is True

    await _set_account_status(
        account_id,
        AccountStatus.REAUTH_REQUIRED,
        "Authentication token revoked - re-login required",
    )
    await routing_cache.refresh_from_db()
    assert routing_cache.is_unavailable(account_id) is True

    await _set_account_status(account_id, AccountStatus.ACTIVE)
    await routing_cache.refresh_from_db()
    assert routing_cache.is_unavailable(account_id) is False

    await _set_account_status(account_id, AccountStatus.ACTIVE, "Authentication token revoked - re-login required")
    await routing_cache.refresh_from_db()
    assert routing_cache.is_unavailable(account_id) is True


@pytest.mark.asyncio
async def test_remote_reauth_clears_pending_persist_mark_before_blocking_row_observed(db_setup) -> None:
    account_id = "acct-bus-remote-reauth-pending"
    await _insert_account(account_id)
    routing_cache = RoutingAvailabilityCache(SessionLocal)
    await routing_cache.refresh_from_db()

    # Pre-quarantine snapshot with unchanged credentials keeps the quarantine active.
    routing_cache.mark_unavailable_pending_persist(
        account_id,
        refresh_token_encrypted=b"refresh",
        access_token_encrypted=b"access",
    )
    await routing_cache.refresh_from_db()
    assert routing_cache.is_unavailable(account_id) is True

    # Remote reauthentication rotates credentials while status remains ACTIVE;
    # this replica must clear the completed quarantine without ever seeing REAUTH_REQUIRED.
    async with SessionLocal() as session:
        await session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(
                status=AccountStatus.ACTIVE,
                deactivation_reason=None,
                refresh_token_encrypted=b"reauth-refresh",
                access_token_encrypted=b"reauth-access",
            )
        )
        await session.commit()

    await routing_cache.refresh_from_db()
    assert routing_cache.is_unavailable(account_id) is False


@pytest.mark.asyncio
async def test_mark_unavailable_retires_pending_persist_mark_for_remote_repair(db_setup) -> None:
    account_id = "acct-bus-retire-pending-on-persist"
    await _insert_account(account_id)
    routing_cache = RoutingAvailabilityCache(SessionLocal)
    await routing_cache.refresh_from_db()

    routing_cache.mark_unavailable_pending_persist(
        account_id,
        refresh_token_encrypted=b"refresh",
        access_token_encrypted=b"access",
    )
    routing_cache.mark_unavailable(account_id)
    assert routing_cache.is_unavailable(account_id) is True

    await routing_cache.refresh_from_db()
    assert routing_cache.is_unavailable(account_id) is False


@pytest.mark.asyncio
async def test_reauth_reason_controls_peer_routing_availability(db_setup, poller_slot) -> None:
    account_id = "acct-bus-reauth-reason"
    await _insert_account(account_id)
    local_poller = CacheInvalidationPoller(SessionLocal)
    routing_cache = RoutingAvailabilityCache(SessionLocal)
    local_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, routing_cache.refresh_from_db)
    set_cache_invalidation_poller(local_poller)
    await routing_cache.refresh_from_db()
    await local_poller._poll_once()

    await _set_account_status(
        account_id,
        AccountStatus.REAUTH_REQUIRED,
        "Authentication token revoked - re-login required",
    )
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    await local_poller._poll_once()
    assert routing_cache.is_unavailable(account_id) is True

    await _set_account_status(
        account_id,
        AccountStatus.REAUTH_REQUIRED,
        "Authentication token expired - re-login required",
    )
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    await local_poller._poll_once()
    assert routing_cache.is_unavailable(account_id) is True

    await _set_account_status(
        account_id,
        AccountStatus.REAUTH_REQUIRED,
        "Refresh token was revoked - re-login required",
    )
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    await local_poller._poll_once()
    assert routing_cache.is_unavailable(account_id) is False


@pytest.mark.asyncio
async def test_deleted_account_unroutable_on_peer_despite_stale_active_snapshot(db_setup, poller_slot) -> None:
    account_id = "acct-bus-delete"
    await _insert_account(account_id)

    local_poller = CacheInvalidationPoller(SessionLocal)
    routing_cache = get_routing_availability_cache()
    local_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, routing_cache.refresh_from_db)
    set_cache_invalidation_poller(local_poller)
    await routing_cache.refresh_from_db()
    await local_poller._poll_once()

    stale_session = _fake_bridge_session(_make_account(account_id, AccountStatus.ACTIVE))
    assert _http_bridge_session_account_active(stale_session) is True

    await _delete_account_row(account_id)
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True

    await local_poller._poll_once()
    assert _http_bridge_session_account_active(stale_session) is False


@pytest.mark.asyncio
async def test_selection_cache_invalidation_propagates_to_peer(db_setup, poller_slot) -> None:
    """Replica A's selection-cache invalidation clears replica B's cache via the bus
    instead of waiting out the 5s TTL, and converged pollers do not re-bump."""
    a_cache = AccountSelectionCache(ttl_seconds=5)
    b_cache = AccountSelectionCache(ttl_seconds=5)

    poller_a = CacheInvalidationPoller(SessionLocal)
    set_cache_invalidation_poller(poller_a)
    poller_b = CacheInvalidationPoller(SessionLocal)
    poller_b.on_invalidation(NAMESPACE_ACCOUNT_SELECTION, lambda: b_cache.invalidate(propagate=False))

    await poller_a._poll_once()
    await poller_b._poll_once()

    sentinel = cast("SelectionInputs", object())
    await b_cache.set(sentinel)
    assert await b_cache.get() is sentinel

    # Replica A invalidates with propagation (the default for all call sites).
    a_cache.invalidate()

    # Before replica B polls, it still serves the stale entry (the defect window).
    assert await b_cache.get() is sentinel

    await poller_a._poll_once()  # flushes the coalesced bump
    await poller_b._poll_once()  # runs replica B's callback
    assert await b_cache.get() is None

    # No feedback loop: converged pollers must not keep bumping the version.
    version = await _namespace_version(NAMESPACE_ACCOUNT_SELECTION)
    assert version is not None
    for _ in range(3):
        await poller_a._poll_once()
        await poller_b._poll_once()
    assert await _namespace_version(NAMESPACE_ACCOUNT_SELECTION) == version


@pytest.mark.asyncio
async def test_selection_cache_invalidation_does_not_self_echo_on_source_poller(db_setup, poller_slot) -> None:
    """Coalesced selection-cache invalidation must propagate to peers without self-echoing locally."""
    a_cache = AccountSelectionCache(ttl_seconds=5)
    b_cache = AccountSelectionCache(ttl_seconds=5)

    poller_a = CacheInvalidationPoller(SessionLocal)
    poller_a.on_invalidation(NAMESPACE_ACCOUNT_SELECTION, lambda: a_cache.invalidate(propagate=False))
    set_cache_invalidation_poller(poller_a)
    poller_b = CacheInvalidationPoller(SessionLocal)
    poller_b.on_invalidation(NAMESPACE_ACCOUNT_SELECTION, lambda: b_cache.invalidate(propagate=False))

    await poller_a._poll_once()
    await poller_b._poll_once()

    sentinel_b = cast("SelectionInputs", object())
    await b_cache.set(sentinel_b)
    gen_after_local = a_cache.generation
    a_cache.invalidate()
    assert a_cache.generation == gen_after_local + 1
    gen_before_poll = a_cache.generation

    await poller_a._poll_once()
    assert a_cache.generation == gen_before_poll

    await poller_b._poll_once()
    assert await b_cache.get() is None


@pytest.mark.asyncio
async def test_password_setup_propagates_settings_to_peer(async_client, db_setup) -> None:
    """First-run setup clears the bootstrap token, and replica B sees that after one poll.

    The credential itself no longer lives in ``dashboard_settings``; the token
    that setup invalidates does, and it is the settings fact that setup changes.
    """

    async with SessionLocal() as session:
        row = await SettingsRepository(session).get_or_create()
        row.bootstrap_token_encrypted, row.bootstrap_token_hash = b"token", b"token-hash"
        await session.commit()
    await get_settings_cache().invalidate()

    b_settings = SettingsCache()
    poller_b = CacheInvalidationPoller(SessionLocal)
    poller_b.on_invalidation(NAMESPACE_SETTINGS, lambda: b_settings.invalidate(propagate=False))
    await poller_b._poll_once()

    assert (await b_settings.get()).bootstrap_token_hash is not None

    response = await async_client.post("/api/dashboard-auth/password/setup", json={"password": "password123"})
    assert response.status_code == 200

    # Replica B still serves the stale row until its next poll (the defect window).
    assert (await b_settings.get()).bootstrap_token_hash is not None

    await poller_b._poll_once()
    assert (await b_settings.get()).bootstrap_token_hash is None


class _FlakySessionFactory:
    """Session factory that raises a lock error for the first N calls."""

    def __init__(self, failures: int) -> None:
        self.remaining = failures

    def __call__(self) -> AsyncSession:
        if self.remaining > 0:
            self.remaining -= 1
            raise OperationalError("stmt", {}, Exception("database is locked"))
        return SessionLocal()


@pytest.mark.asyncio
async def test_api_key_disable_retries_failed_notification_and_revokes_peer_auth(
    async_client, db_setup, poller_slot, monkeypatch
) -> None:
    created = await async_client.post("/api/api-keys/", json={"name": "retrying-revocation"})
    assert created.status_code == 200
    key_id = created.json()["id"]
    token = created.json()["key"]
    key_hash = hashlib.sha256(token.encode()).hexdigest()
    headers = {"Authorization": f"Bearer {token}"}
    assert (await async_client.get("/v1/usage", headers=headers)).status_code == 200

    local_cache = get_api_key_cache()
    cached_auth = await local_cache.get(key_hash)
    assert cached_auth is not None
    peer_cache: ApiKeyCache[object] = ApiKeyCache(ttl_seconds=60)
    peer = CacheInvalidationPoller(SessionLocal)
    peer.on_invalidation(NAMESPACE_API_KEY, peer_cache.clear)
    await peer.initialize()
    await peer_cache.set(key_hash, cached_auth)

    source = CacheInvalidationPoller(_FlakySessionFactory(failures=3))
    set_cache_invalidation_poller(source)
    updated = await async_client.patch(f"/api/api-keys/{key_id}", json={"isActive": False})
    assert updated.status_code == 200
    assert updated.json()["isActive"] is False
    assert await local_cache.get(key_hash) is None
    assert await peer_cache.get(key_hash) is cached_auth

    # Drive the real usage route with the independent peer's auth cache. The
    # stale cache still accepts the revoked key before notification recovery.
    monkeypatch.setattr("app.core.auth.dependencies.get_api_key_cache", lambda: peer_cache)
    assert (await async_client.get("/v1/usage", headers=headers)).status_code == 200

    await source._poll_once()
    await peer._poll_once()
    assert await peer_cache.get(key_hash) is None
    denied = await async_client.get("/v1/usage", headers=headers)
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "invalid_api_key"
    assert NAMESPACE_API_KEY not in source._pending_bumps


@pytest.mark.asyncio
@pytest.mark.parametrize("publication", ["immediate", "coalesced"])
@pytest.mark.parametrize("cancelled", [False, True], ids=["driver-error", "cancellation"])
async def test_publication_interrupted_after_real_commit_retries_safely(
    db_setup, monkeypatch, publication: str, cancelled: bool
) -> None:
    namespace = "test_ambiguous_commit"
    poller = CacheInvalidationPoller(SessionLocal)
    real_write = poller._bump_once

    async def commit_then_interrupt(ns: str) -> None:
        await real_write(ns)
        if cancelled:
            raise asyncio.CancelledError
        raise RuntimeError("commit accepted but completion interrupted")

    monkeypatch.setattr(poller, "_bump_once", commit_then_interrupt)
    if publication == "coalesced":
        poller.request_bump(namespace)
    operation = poller.bump(namespace) if publication == "immediate" else poller._flush_pending_bumps()
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await operation
    else:
        result = await operation
        if publication == "immediate":
            assert result is False

    assert await _namespace_version(namespace) == 1
    assert namespace in poller._pending_bumps
    monkeypatch.setattr(poller, "_bump_once", real_write)
    await poller._poll_once()
    assert await _namespace_version(namespace) == 2
    assert namespace not in poller._pending_bumps


@pytest.mark.asyncio
async def test_pause_api_retries_failed_routing_notification_on_peer(async_client, db_setup, poller_slot) -> None:
    account_id = "acct-bus-pause-retry"
    await _insert_account(account_id)
    peer_routing, peer = _make_replica_b_routing()
    await peer.initialize()
    await peer_routing.refresh_from_db()
    assert peer_routing.is_unavailable(account_id) is False

    source = CacheInvalidationPoller(_FlakySessionFactory(failures=3))
    set_cache_invalidation_poller(source)
    paused = await async_client.post(f"/api/accounts/{account_id}/pause")
    assert paused.status_code == 200
    async with SessionLocal() as session:
        assert await session.scalar(select(Account.status).where(Account.id == account_id)) == AccountStatus.PAUSED
    assert peer_routing.is_unavailable(account_id) is False

    await source._poll_once()
    await peer._poll_once()
    assert peer_routing.is_unavailable(account_id) is True
    assert NAMESPACE_ACCOUNT_ROUTING not in source._pending_bumps


def _counter_value(counter, *label_values: str) -> float:
    metric = counter.labels(*label_values) if label_values else counter
    return metric._value.get()


@pytest.mark.asyncio
async def test_bump_failure_is_observable_and_does_not_raise(db_setup, caplog) -> None:
    namespace = "test_bump_failure"
    poller = CacheInvalidationPoller(_FlakySessionFactory(failures=100))

    before = (
        _counter_value(cache_invalidation_bump_failures_total, namespace)
        if PROMETHEUS_AVAILABLE and cache_invalidation_bump_failures_total is not None
        else None
    )
    with caplog.at_level(logging.ERROR, logger=_INVALIDATION_LOGGER):
        assert await poller.bump(namespace) is False

    # Unregistered namespaces are logged with a log-safe fallback label.
    assert any(
        record.levelno == logging.ERROR
        and "cache_invalidation bump failed for namespace unknown" in record.getMessage()
        for record in caplog.records
    )
    if before is not None:
        assert _counter_value(cache_invalidation_bump_failures_total, namespace) == before + 1
    assert await _namespace_version(namespace) is None
    assert namespace in poller._pending_bumps


def test_namespace_log_labels_cover_all_namespaces() -> None:
    """_NAMESPACE_LOG_LABELS uses literal keys/values (analyzer-safe); keep in sync."""
    assert _NAMESPACE_LOG_LABELS == {
        namespace: namespace
        for namespace in (
            NAMESPACE_API_KEY,
            NAMESPACE_FIREWALL,
            NAMESPACE_ACCOUNT_ROUTING,
            NAMESPACE_ACCOUNT_SELECTION,
            NAMESPACE_SETTINGS,
            NAMESPACE_RESET_CREDITS,
            NAMESPACE_MODEL_REGISTRY,
            NAMESPACE_UPSTREAM_ROUTE,
            NAMESPACE_DASHBOARD_USERS,
        )
    }


@pytest.mark.asyncio
async def test_pending_bump_survives_a_cancelled_flush(db_setup, monkeypatch) -> None:
    """The marker is cleared before the write is awaited, so a cancelled write
    must restore it — otherwise the namespace is neither written nor pending
    and no later cycle can retry it. (At process stop no cycle remains either
    way; shutdown delivery is explicitly out of scope, and the restore there
    only keeps the pending set honest.)"""
    namespace = "test_flush_cancelled"
    started = asyncio.Event()

    async def never_finishes(_namespace: str) -> None:
        started.set()
        await asyncio.Event().wait()

    poller = CacheInvalidationPoller(SessionLocal)
    monkeypatch.setattr(poller, "_bump_once", never_finishes)
    poller.request_bump(namespace)

    flush_task = asyncio.create_task(poller._flush_pending_bumps())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert namespace not in poller._pending_bumps, "marker is cleared before the write, by design"

    flush_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flush_task

    assert namespace in poller._pending_bumps
    assert await _namespace_version(namespace) is None


@pytest.mark.asyncio
async def test_pending_bump_survives_a_raising_flush_and_does_not_starve_others(db_setup, monkeypatch) -> None:
    """A raise is abnormal (bump() reports failure by returning False), so it
    must not abort the flush: the loop is sorted, and a persistently raising
    namespace sorting first would otherwise starve every namespace after it
    on every cycle. The raiser stays pending; the rest still land."""
    raising_namespace = "test_flush_raised_a"
    healthy_namespace = "test_flush_raised_b"
    real_bump = CacheInvalidationPoller.bump

    poller = CacheInvalidationPoller(SessionLocal)

    async def raising_for_one(ns: str) -> bool:
        if ns == raising_namespace:
            raise RuntimeError("driver exploded")
        return await real_bump(poller, ns)

    monkeypatch.setattr(poller, "bump", raising_for_one)
    poller.request_bump(raising_namespace)
    poller.request_bump(healthy_namespace)

    await poller._flush_pending_bumps()

    assert raising_namespace in poller._pending_bumps
    assert await _namespace_version(raising_namespace) is None
    assert healthy_namespace not in poller._pending_bumps
    assert await _namespace_version(healthy_namespace) == 1


@pytest.mark.asyncio
async def test_pending_coalesced_bump_flushes_after_recovery(db_setup) -> None:
    namespace = "test_pending_flush"
    # First cycle: bump retries (3 attempts) and the poll read both fail.
    factory = _FlakySessionFactory(failures=100)
    poller = CacheInvalidationPoller(factory)
    poller.request_bump(namespace)

    await poller._poll_once()
    assert namespace in poller._pending_bumps
    assert await _namespace_version(namespace) is None

    # Database becomes writable again: the next cycle flushes the pending namespace.
    factory.remaining = 0
    await poller._poll_once()
    assert namespace not in poller._pending_bumps
    assert await _namespace_version(namespace) == 1


@pytest.mark.asyncio
async def test_bump_requested_during_flush_survives(db_setup, monkeypatch) -> None:
    """A request_bump() landing while _flush_pending_bumps is awaiting the bump
    write must re-queue the namespace and produce a later bump; a mutation
    committing mid-flush must not be coalesced into the version already written."""
    namespace = "test_flush_race"
    poller = CacheInvalidationPoller(SessionLocal)
    real_bump = poller.bump

    async def bump_then_concurrent_request(ns: str) -> bool:
        ok = await real_bump(ns)
        # Another mutation commits and requests a bump while the flush loop is
        # still awaiting this bump.
        poller.request_bump(ns)
        return ok

    monkeypatch.setattr(poller, "bump", bump_then_concurrent_request)
    poller.request_bump(namespace)
    await poller._flush_pending_bumps()
    assert namespace in poller._pending_bumps  # re-queued, not lost
    assert await _namespace_version(namespace) == 1

    monkeypatch.setattr(poller, "bump", real_bump)
    await poller._flush_pending_bumps()
    assert namespace not in poller._pending_bumps
    assert await _namespace_version(namespace) == 2


@pytest.mark.asyncio
async def test_transient_refresh_failure_does_not_ack_routing_bump(db_setup, caplog) -> None:
    """A transient DB error during the account_routing refresh callback must not
    acknowledge the bump; the next poll cycle retries and converges the pause."""
    account_id = "acct-bus-refresh-retry"
    await _insert_account(account_id)

    flaky = _FlakySessionFactory(failures=0)
    b_cache = RoutingAvailabilityCache(flaky)
    b_poller = CacheInvalidationPoller(SessionLocal)
    b_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, b_cache.refresh_from_db)
    await b_cache.refresh_from_db()
    await b_poller._poll_once()
    assert b_cache.is_unavailable(account_id) is False

    # Replica A pauses the account: committed status write + durable bump.
    await _set_account_status(account_id, AccountStatus.PAUSED)
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True

    # Replica B's refresh hits a transient DB error: the version must stay
    # unacknowledged (the stale ACTIVE snapshot is the defect window).
    flaky.remaining = 1
    with caplog.at_level(logging.WARNING, logger=_INVALIDATION_LOGGER):
        await b_poller._poll_once()
    assert b_cache.is_unavailable(account_id) is False
    assert any(
        "cache_invalidation callback failed for namespace account_routing" in record.getMessage()
        for record in caplog.records
    )

    # The next cycle retries the refresh and converges without another bump.
    await b_poller._poll_once()
    assert b_cache.is_unavailable(account_id) is True


class _MarkMidRefreshSessionFactory:
    """Session factory whose sessions add a local routing mark right after the
    status SELECT returns, while refresh_from_db is still in flight.

    This reproduces the lost-update race: the SELECT read a pre-pause ACTIVE
    row, then the pause commits and mark_unavailable() runs before the refresh
    finishes rebuilding the snapshot.
    """

    def __init__(self) -> None:
        self.cache: RoutingAvailabilityCache | None = None
        self.account_id = ""
        self.armed = False

    def __call__(self) -> AsyncSession:
        return cast(AsyncSession, _MarkMidRefreshSession(SessionLocal(), self))


class _MarkMidRefreshSession:
    def __init__(self, inner: AsyncSession, factory: _MarkMidRefreshSessionFactory) -> None:
        self._inner = inner
        self._factory = factory

    async def execute(self, *args, **kwargs):
        result = await self._inner.execute(*args, **kwargs)
        if self._factory.armed:
            self._factory.armed = False
            assert self._factory.cache is not None
            self._factory.cache.mark_unavailable(self._factory.account_id)
        return result

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


@pytest.mark.asyncio
async def test_local_mark_during_inflight_refresh_survives(db_setup, poller_slot, monkeypatch) -> None:
    """A local routing-unavailable mark added while a snapshot refresh is in
    flight must not be dropped by that refresh's stale ACTIVE snapshot; the
    bridge reuse gate must refuse the account immediately after the refresh."""
    account_id = "acct-bus-mark-race"
    await _insert_account(account_id)

    factory = _MarkMidRefreshSessionFactory()
    cache = RoutingAvailabilityCache(factory)
    factory.cache = cache
    factory.account_id = account_id
    monkeypatch.setattr("app.modules.proxy.account_cache._routing_availability_cache", cache)
    set_cache_invalidation_poller(CacheInvalidationPoller(SessionLocal))

    await cache.refresh_from_db()  # seed (unarmed)
    assert cache.is_unavailable(account_id) is False

    # A refresh whose SELECT read the pre-pause ACTIVE row is still in flight
    # when the permanent-failure mark lands; the stale snapshot must not
    # filter the fresh mark away.
    factory.armed = True
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id) is True

    stale_session = _fake_bridge_session(_make_account(account_id, AccountStatus.ACTIVE))
    assert _http_bridge_session_account_active(stale_session) is False

    # Once the paused status is committed, later refreshes keep the account
    # unavailable via the snapshot itself.
    await _set_account_status(account_id, AccountStatus.PAUSED)
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id) is True

    # Pre-existing marks are still cleared by a refresh that observes a
    # committed routable status (reactivation on a peer).
    await _set_account_status(account_id, AccountStatus.ACTIVE)
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id) is False


@pytest.mark.asyncio
async def test_account_import_observations_follow_an_older_routing_refresh(db_setup) -> None:
    account_id = "acct-bus-import-miss"
    refresh_read = asyncio.Event()
    release_refresh = asyncio.Event()
    observations_started = asyncio.Event()
    block_refresh = False
    attempts = 0
    point_reads = 0

    class OrderedSession:
        def __init__(self):
            self.session = SessionLocal()

        async def execute(self, statement):
            result = await self.session.execute(statement)
            if block_refresh:
                refresh_read.set()
                await release_refresh.wait()
            return result

        async def scalar(self, statement):
            nonlocal point_reads
            point_reads += 1
            return await self.session.scalar(statement)

        def __getattr__(self, name):
            return getattr(self.session, name)

    cache = RoutingAvailabilityCache(lambda: cast(AsyncSession, OrderedSession()))
    await cache.refresh_from_db()
    block_refresh = True

    async def observe():
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            observations_started.set()
        await cache.observe_missing_status(account_id)

    async with asyncio.TaskGroup() as group:
        group.create_task(cache.refresh_from_db())
        await refresh_read.wait()
        try:
            await _insert_account(account_id)
            group.create_task(observe())
            group.create_task(observe())
            await observations_started.wait()
            assert point_reads == 0
        finally:
            release_refresh.set()

    assert point_reads == 1
    assert not cache.is_unavailable(account_id)


class _BrokenSession:
    def in_transaction(self) -> bool:
        return False

    async def execute(self, *args, **kwargs):
        raise OperationalError("stmt", {}, Exception("poll read failed"))

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_consecutive_poll_failures_escalate_to_warning(db_setup, caplog) -> None:
    poller = CacheInvalidationPoller(lambda: cast(AsyncSession, _BrokenSession()))

    before = (
        _counter_value(cache_invalidation_poll_failures_total)
        if PROMETHEUS_AVAILABLE and cache_invalidation_poll_failures_total is not None
        else None
    )
    with caplog.at_level(logging.DEBUG, logger=_INVALIDATION_LOGGER):
        await poller._poll_once()
        await poller._poll_once()
        assert not any(record.levelno >= logging.WARNING for record in caplog.records)
        await poller._poll_once()

    assert any(
        record.levelno == logging.WARNING and "3 consecutive" in record.getMessage() for record in caplog.records
    )
    if before is not None:
        assert _counter_value(cache_invalidation_poll_failures_total) == before + 3


@pytest.mark.asyncio
async def test_bridge_reuse_check_is_pure_in_memory(db_setup, poller_slot) -> None:
    """The bridge-session reuse gate must not issue database queries per request."""
    account_id = "acct-bus-hotpath"
    await _insert_account(account_id)

    local_poller = CacheInvalidationPoller(SessionLocal)
    routing_cache = get_routing_availability_cache()
    local_poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, routing_cache.refresh_from_db)
    set_cache_invalidation_poller(local_poller)
    await routing_cache.refresh_from_db()
    await local_poller._poll_once()

    stale_session = _fake_bridge_session(_make_account(account_id, AccountStatus.ACTIVE))

    statements: list[str] = []

    def _record_statement(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _record_statement)
    try:
        for _ in range(100):
            assert _http_bridge_session_account_active(stale_session) is True
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _record_statement)

    assert statements == []


@pytest.mark.asyncio
async def test_initialize_seeds_baseline_so_bump_before_first_poll_fires(db_setup) -> None:
    """A peer bump committed after baseline seeding but before the first poll must be
    observed as a change, not acknowledged as pre-existing state.

    Seeding the baseline at startup (before serving traffic) closes the window where
    a peer bump landing before the first poll would otherwise be treated as a baseline
    and silently dropped until the fallback TTL.
    """
    # A peer has already bumped the namespace at least once before this replica
    # starts, so a version row exists at some baseline version V.
    peer = CacheInvalidationPoller(SessionLocal)
    assert await peer.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    baseline = await _namespace_version(NAMESPACE_ACCOUNT_ROUTING)
    assert baseline is not None

    calls: list[str] = []
    poller = CacheInvalidationPoller(SessionLocal)
    poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, lambda: calls.append("routing"))

    # Seed baseline before loading local caches / serving traffic.
    await poller.initialize()
    assert poller._known_versions.get(NAMESPACE_ACCOUNT_ROUTING) == baseline

    # A peer commits a mutation and bumps AFTER the baseline seed but before this
    # replica's first poll cycle.
    assert await peer.bump(NAMESPACE_ACCOUNT_ROUTING) is True

    # The first poll observes the bump as a change and runs the callback.
    await poller._poll_once()
    assert calls == ["routing"]

    # Contrast: a poller that skips the baseline seed treats the already-bumped row
    # as a baseline on its first poll and never fires the callback (the defect).
    naive_calls: list[str] = []
    naive = CacheInvalidationPoller(SessionLocal)
    naive.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, lambda: naive_calls.append("routing"))
    await naive._poll_once()
    assert naive_calls == []


@pytest.mark.asyncio
async def test_initialize_failure_leaves_poller_uninitialized(db_setup) -> None:
    """A failed baseline seed raises with state unchanged so the caller can degrade
    to first-poll-baselines instead of half-seeding."""
    poller = CacheInvalidationPoller(_FlakySessionFactory(failures=100))
    with pytest.raises(OperationalError):
        await poller.initialize()
    assert poller._poll_initialized is False
    assert poller._known_versions == {}


@pytest.mark.asyncio
async def test_prime_retry_after_failure_remains_baseline_only(db_setup) -> None:
    """Retrying prime before background start records a baseline without
    callbacks; conservative recovery begins only when background polling starts."""
    remote_poller = CacheInvalidationPoller(SessionLocal)
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    expected_version = await _namespace_version(NAMESPACE_ACCOUNT_ROUTING)
    assert expected_version is not None

    calls: list[str] = []
    poller = CacheInvalidationPoller(_FlakySessionFactory(failures=1))
    poller.on_invalidation(NAMESPACE_ACCOUNT_ROUTING, lambda: calls.append("routing"))

    with pytest.raises(RuntimeError, match="baseline version read did not complete"):
        await poller.prime()
    await poller.prime()

    assert calls == []
    assert await remote_poller.bump(NAMESPACE_ACCOUNT_ROUTING) is True
    await poller._poll_once()
    assert calls == ["routing"]


@pytest.mark.asyncio
async def test_bump_local_suppresses_source_callback_but_peer_still_fires(db_setup) -> None:
    """A replica that has already invalidated locally uses ``bump_local`` so its
    OWN poller does not re-fire the (whole-store) callback for the bump it just
    issued, while a peer replica still observes it and fires. This is the
    reset-credit self-clear regression: without ``bump_local`` the source poller
    would clear its entire reset-credit store on its own bump."""
    source_calls: list[str] = []
    peer_calls: list[str] = []

    source = CacheInvalidationPoller(SessionLocal)
    source.on_invalidation(NAMESPACE_RESET_CREDITS, lambda: source_calls.append("cleared"))
    peer = CacheInvalidationPoller(SessionLocal)
    peer.on_invalidation(NAMESPACE_RESET_CREDITS, lambda: peer_calls.append("cleared"))

    # Both replicas seed their baselines before anything is bumped.
    await source._poll_once()
    await peer._poll_once()

    # The source has already invalidated the affected account locally; it only
    # needs peers to react.
    assert await source.bump_local(NAMESPACE_RESET_CREDITS) is True

    # The source poll does NOT re-run its whole-store callback for its own bump.
    await source._poll_once()
    assert source_calls == []

    # The peer observes the bump and clears its store exactly once.
    await peer._poll_once()
    assert peer_calls == ["cleared"]

    # A genuine peer bump still fires on the source (self-suppression only
    # cancels the source's own contribution, never a peer's).
    assert await peer.bump(NAMESPACE_RESET_CREDITS) is True
    await source._poll_once()
    assert source_calls == ["cleared"]


class _BumpLocalMidPollSession:
    """Session wrapper that runs a one-shot ``bump_local`` on the owning poller
    right after that poller's snapshot SELECT returns.

    This reproduces the interleaving where ``bump_local()`` advances
    ``_known_versions`` (recording a local self-suppression) after ``_poll_once``
    has already read the pre-bump snapshot but before it processes that stale row.
    """

    def __init__(self, inner: AsyncSession, hook: _BumpLocalMidPollHook) -> None:
        self._inner = inner
        self._hook = hook

    async def execute(self, *args, **kwargs):
        result = await self._inner.execute(*args, **kwargs)
        if self._hook.armed:
            self._hook.armed = False
            assert self._hook.poller is not None
            await self._hook.poller.bump_local(NAMESPACE_RESET_CREDITS)
        return result

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class _BumpLocalMidPollHook:
    def __init__(self) -> None:
        self.poller: CacheInvalidationPoller | None = None
        self.armed = False

    def __call__(self) -> AsyncSession:
        return cast(AsyncSession, _BumpLocalMidPollSession(SessionLocal(), self))


@pytest.mark.asyncio
async def test_inflight_poll_does_not_clobber_concurrent_local_bump(db_setup) -> None:
    """A ``bump_local`` that advances ``_known_versions`` while a poll cycle is in
    flight (snapshot already read) must not be clobbered: the older in-flight poll
    observation must neither re-fire the whole-store callback nor rewind the
    acknowledged version back below the local ack."""
    source_calls: list[str] = []
    hook = _BumpLocalMidPollHook()
    source = CacheInvalidationPoller(hook)
    hook.poller = source
    source.on_invalidation(NAMESPACE_RESET_CREDITS, lambda: source_calls.append("cleared"))

    # Seed a baseline and acknowledge version 1 without the race in play.
    await source._poll_once()
    assert await source.bump(NAMESPACE_RESET_CREDITS) is True
    await source._poll_once()
    assert source._known_versions.get(NAMESPACE_RESET_CREDITS) == 1
    source_calls.clear()

    # Arm the race: the next poll's snapshot SELECT reads version 1, then a
    # concurrent bump_local advances the DB and _known_versions to 2 before the
    # poll processes its stale row.
    hook.armed = True
    await source._poll_once()

    # The stale (version 1) observation must NOT re-run the whole-store callback
    # for a bump the source already acknowledged locally as version 2.
    assert source_calls == []
    # The acknowledged version must not be rewound below the local ack.
    assert source._known_versions.get(NAMESPACE_RESET_CREDITS) == 2

    # A subsequent clean poll observes no new change and stays quiet.
    await source._poll_once()
    assert source_calls == []
    assert source._known_versions.get(NAMESPACE_RESET_CREDITS) == 2


@pytest.mark.asyncio
async def test_aborted_bump_is_retried_by_the_running_poller(db_setup, monkeypatch) -> None:
    """End-to-end: the point of restoring the marker is that the background
    poller actually retries. Without the restore the first raise loses the
    namespace and no later cycle ever writes its version."""
    namespace = "test_abort_retried_by_poller"
    attempts = 0
    real_bump = CacheInvalidationPoller.bump

    poller = CacheInvalidationPoller(SessionLocal, poll_interval_seconds=0.01)

    retry_settled = asyncio.Event()

    async def failing_then_real(ns: str) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("driver exploded")
        result = await real_bump(poller, ns)
        # Signal only after bump() fully returns: the committed row can become
        # visible while the shielded session cleanup is still running, and
        # stopping the poller at that instant would cancel the retry mid-flight.
        retry_settled.set()
        return result

    monkeypatch.setattr(poller, "bump", failing_then_real)
    poller.request_bump(namespace)
    await poller.start()
    try:
        await asyncio.wait_for(retry_settled.wait(), timeout=5.0)
    finally:
        await poller.stop()

    assert attempts >= 2, "the poller must retry the aborted namespace"
    assert await _namespace_version(namespace) == 1
    assert namespace not in poller._pending_bumps


@pytest.mark.asyncio
async def test_lifespan_registers_a_settings_refresh_on_the_bus(app_instance) -> None:
    """The settings namespace must both expire and reload the snapshot.

    Readers that cannot await the cache — the conversation archive gate runs
    per archived frame — otherwise keep the pre-change value on a replica that
    is only carrying already-open streams.
    """

    async with app_instance.router.lifespan_context(app_instance):
        poller = get_cache_invalidation_poller()
        assert poller is not None
        callbacks = poller._callbacks[NAMESPACE_SETTINGS]

    assert get_settings_cache().refresh in callbacks
