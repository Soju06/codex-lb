"""Idle HTTP bridge sessions release their account stream lease between turns."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import anyio
import pytest

from app.core.clients.proxy import ProxyResponseError
from app.core.clients.proxy_websocket import UpstreamWebSocket
from app.core.errors import openai_error
from app.core.usage.account_limits import AccountUsageLimitState
from app.db.models import AccountStatus
from app.modules.api_keys.service import ApiKeyRequestUsageBudget
from app.modules.proxy import service as proxy_service
from app.modules.proxy._load_balancer.tunables import RoutingTunables
from app.modules.proxy._service.http_bridge import request_submit as http_bridge_request_submit_module
from app.modules.proxy.load_balancer import AccountConcurrencyCaps, LoadBalancer
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler

pytestmark = pytest.mark.unit


_ALLOWED = OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)


@pytest.fixture(autouse=True)
def _usage_policy_available(monkeypatch: pytest.MonkeyPatch) -> None:
    async def authorize_account_fresh(_self: LoadBalancer, _account_id: str) -> OwnerAuthorization:
        return _ALLOWED

    monkeypatch.setattr(LoadBalancer, "authorize_account_fresh", authorize_account_fresh)


@pytest.fixture(autouse=True)
def _stub_reacquire_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unkeyed reacquisition now resolves the same caps snapshot as keyed work.
    # These lifecycle unit tests use no database; failure tests override this.
    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_service_get_settings_cache",
        lambda: SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace())),
    )


class _RecordingVirtualScheduler(VirtualScheduler):
    def __init__(self, clock: VirtualClock) -> None:
        super().__init__(clock)
        self.task_names: list[str | None] = []
        self.task_coroutines: list[str] = []

    def create_task(self, coroutine: Any, *, name: str | None = None) -> asyncio.Task[Any]:
        self.task_names.append(name)
        self.task_coroutines.append(coroutine.cr_code.co_name)
        return super().create_task(coroutine, name=name)


def _make_bridge_session(
    *, queued_request_count: int = 0, api_key_id: str | None = None
) -> proxy_service._HTTPBridgeSession:
    session_key = proxy_service._HTTPBridgeSessionKey("session_header", "idle-lease-test", api_key_id)
    return proxy_service._HTTPBridgeSession(
        key=session_key,
        headers={"x-codex-session-id": "idle-lease-test"},
        affinity=proxy_service._AffinityPolicy(
            key="idle-lease-test",
            kind=proxy_service.StickySessionKind.CODEX_SESSION,
        ),
        request_model="gpt-5.2",
        account=cast(Any, SimpleNamespace(id="acc-bridge", status=AccountStatus.ACTIVE, plan_type="plus")),
        upstream=cast(UpstreamWebSocket, SimpleNamespace(close=AsyncMock())),
        upstream_control=proxy_service._WebSocketUpstreamControl(),
        pending_requests=deque(),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=queued_request_count,
        last_used_at=1.0,
        idle_ttl_seconds=120.0,
    )


def _make_lease(lease_id: str) -> proxy_service.AccountLease:
    return proxy_service.AccountLease(lease_id=lease_id, account_id="acc-bridge", kind="stream", acquired_at=0.0)


def _default_reacquire_snapshot() -> http_bridge_request_submit_module._HTTPBridgeReacquireSnapshot:
    return http_bridge_request_submit_module._HTTPBridgeReacquireSnapshot(
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        fair_share_threshold_pct=0,
        routing_tunables=RoutingTunables(),
    )


@pytest.mark.asyncio
async def test_idle_session_releases_stream_lease() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    lease = _make_lease("l1")
    session.account_lease = lease
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(release_account_lease=AsyncMock()))

    await mixin._maybe_release_idle_http_bridge_session_lease(fake_self, session)

    assert session.account_lease is None
    fake_self._load_balancer.release_account_lease.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_idle_session_release_defers_reader_cancellation() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    lease = _make_lease("l-idle-cancel")
    session.account_lease = lease
    release_started = asyncio.Event()
    finish_release = asyncio.Event()

    async def release_account_lease(released_lease: proxy_service.AccountLease) -> None:
        assert released_lease is lease
        release_started.set()
        await finish_release.wait()

    fake_self = SimpleNamespace(
        _load_balancer=SimpleNamespace(release_account_lease=AsyncMock(side_effect=release_account_lease))
    )
    release_task = asyncio.create_task(mixin._maybe_release_idle_http_bridge_session_lease(fake_self, session))
    await release_started.wait()
    release_task.cancel()
    release_task.cancel()
    await asyncio.sleep(0)
    assert not release_task.done()

    finish_release.set()
    with pytest.raises(asyncio.CancelledError):
        await release_task

    assert session.account_lease is None
    fake_self._load_balancer.release_account_lease.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_busy_or_closed_session_keeps_stream_lease() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    lease = _make_lease("l2")
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(release_account_lease=AsyncMock()))

    busy = _make_bridge_session(queued_request_count=1)
    busy.account_lease = lease
    await mixin._maybe_release_idle_http_bridge_session_lease(fake_self, busy)
    assert busy.account_lease is lease

    closed = _make_bridge_session()
    closed.account_lease = lease
    closed.closed = True
    await mixin._maybe_release_idle_http_bridge_session_lease(fake_self, closed)
    assert closed.account_lease is lease

    fake_self._load_balancer.release_account_lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_next_turn_reacquires_stream_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    assert session.account_lease is None
    lease = _make_lease("l3")
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(acquire_account_lease=AsyncMock(return_value=lease)))
    # A resolved snapshot keeps even an unkeyed reacquire settings-free while
    # holding pending_lock.
    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_service_get_settings_cache",
        lambda: SimpleNamespace(get=AsyncMock(side_effect=AssertionError("unkeyed reacquire must not read settings"))),
    )

    async with session.pending_lock:
        await mixin._ensure_http_bridge_session_stream_lease_locked(
            fake_self,
            session,
            snapshot=_default_reacquire_snapshot(),
            owner_authorization=_ALLOWED,
        )

    assert session.account_lease is lease
    fake_self._load_balancer.acquire_account_lease.assert_awaited_once_with(
        "acc-bridge",
        kind="stream",
        estimated_tokens=0.0,
        api_key_id=None,
        api_key_stream_fair_share_threshold_pct=0,
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        routing_tunables=RoutingTunables(),
    )


@pytest.mark.asyncio
async def test_reacquire_carries_turn_usage_budget_estimate() -> None:
    """Reacquisition passes the turn's usage-budget token estimate to the lease.

    Initial selection and reconnect feed the lease's estimated tokens into
    capacity-weighted routing pressure; the idle-reacquire path must do the
    same so large turns on reused warm sessions stay visible to it.
    """
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    lease = _make_lease("l10")
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(acquire_account_lease=AsyncMock(return_value=lease)))
    budget = ApiKeyRequestUsageBudget(input_tokens=1200, output_tokens=300)
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-budget-estimate",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        transport="http",
        skip_request_log=True,
        request_usage_budget=budget,
    )
    expected_tokens = proxy_service._estimated_lease_tokens_from_request_usage_budget(budget)
    assert expected_tokens > 0.0

    async with session.pending_lock:
        await mixin._ensure_http_bridge_session_stream_lease_locked(
            fake_self,
            session,
            request_state=request_state,
            snapshot=_default_reacquire_snapshot(),
            owner_authorization=_ALLOWED,
        )

    assert session.account_lease is lease
    fake_self._load_balancer.acquire_account_lease.assert_awaited_once_with(
        "acc-bridge",
        kind="stream",
        estimated_tokens=expected_tokens,
        api_key_id=None,
        api_key_stream_fair_share_threshold_pct=0,
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        routing_tunables=RoutingTunables(),
    )


@pytest.mark.asyncio
async def test_keyed_warm_session_reacquire_is_fair_share_gated_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warm bridge session reacquires join per-key accounting and the fair-share gate.

    Regression for the review P2: ``acquire_account_lease`` previously had no
    ``api_key_id`` parameter, so keyed turns on reused bridge sessions took
    uncounted stream capacity and bypassed the congestion gate entirely.
    """
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    balancer = LoadBalancer(cast(Any, None))
    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_service_get_settings_cache",
        lambda: SimpleNamespace(
            get=AsyncMock(
                return_value=SimpleNamespace(
                    proxy_api_key_fair_share_congestion_threshold_pct=50,
                    proxy_account_lease_ttl_seconds=120.0,
                )
            )
        ),
    )
    # The reacquire is pinned to the session's account, so the fair-share
    # pool is that single account: C = 8 (default stream cap). key-hot holds
    # 4 and key-other holds 1 -> T = 5, 500 >= 400 -> congested;
    # share = max(2, 8 // 2 active keys) = 4, so key-hot is at its share.
    async with balancer._runtime_lock:
        for _ in range(4):
            balancer._acquire_account_lease_locked(
                "acc-bridge", kind="stream", estimated_tokens=0.0, api_key_id="key-hot"
            )
        balancer._acquire_account_lease_locked(
            "acc-bridge", kind="stream", estimated_tokens=0.0, api_key_id="key-other"
        )
    fake_self = SimpleNamespace(_load_balancer=balancer)
    hot_session = _make_bridge_session(api_key_id="key-hot")
    snapshot = await mixin._http_bridge_reacquire_snapshot(fake_self, hot_session)
    with pytest.raises(ProxyResponseError) as exc_info:
        async with hot_session.pending_lock:
            await mixin._ensure_http_bridge_session_stream_lease_locked(
                fake_self,
                hot_session,
                snapshot=snapshot,
                owner_authorization=_ALLOWED,
            )

    assert exc_info.value.status_code == 429
    assert exc_info.value.payload["error"]["code"] == "api_key_stream_fair_share"
    assert hot_session.account_lease is None
    runtime = balancer._runtime["acc-bridge"]
    # The denial neither installed a lease nor perturbed the accounting.
    assert runtime.inflight_streams == 5
    assert runtime.stream_key_inflight == {"key-hot": 4, "key-other": 1}

    # A light key on the same congested pool is under the minimum guarantee:
    # its reacquire admits and is counted into the per-key map.
    light_session = _make_bridge_session(api_key_id="key-light")
    snapshot = await mixin._http_bridge_reacquire_snapshot(fake_self, light_session)
    async with light_session.pending_lock:
        await mixin._ensure_http_bridge_session_stream_lease_locked(
            fake_self,
            light_session,
            snapshot=snapshot,
            owner_authorization=_ALLOWED,
        )

    assert light_session.account_lease is not None
    assert light_session.account_lease.api_key_id == "key-light"
    assert runtime.inflight_streams == 6
    assert runtime.stream_key_inflight == {"key-hot": 4, "key-other": 1, "key-light": 1}
    # The keyed reacquire handed the balancer the dashboard lease TTL from the
    # same cached row as the fair-share threshold (C2-2 routing/overload).
    assert balancer.current_routing_tunables().lease_ttl_seconds == 120.0


@pytest.mark.asyncio
async def test_reacquire_with_snapshot_never_touches_settings_cache_under_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #1971: callers holding pending_lock pass the fair-share snapshot.

    The settings-cache refresh runs a DB query behind a process-global lock;
    resolving it inside the reacquire while holding ``pending_lock`` let one
    stalled query wedge every keyed submit process-wide."""

    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    settings_get = AsyncMock(side_effect=AssertionError("settings cache must not be read under pending_lock"))
    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_service_get_settings_cache",
        lambda: SimpleNamespace(get=settings_get),
    )
    acquire_account_lease = AsyncMock(return_value=_make_lease("l-snapshot"))
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(acquire_account_lease=acquire_account_lease))
    session = _make_bridge_session(api_key_id="key-snap")

    async with session.pending_lock:
        await mixin._ensure_http_bridge_session_stream_lease_locked(
            fake_self,
            session,
            snapshot=http_bridge_request_submit_module._HTTPBridgeReacquireSnapshot(
                concurrency_caps=AccountConcurrencyCaps(response_create_limit=32, stream_limit=128),
                fair_share_threshold_pct=37,
                routing_tunables=RoutingTunables(),
            ),
            owner_authorization=_ALLOWED,
        )

    settings_get.assert_not_awaited()
    assert session.account_lease is not None
    await_args = acquire_account_lease.await_args
    assert await_args is not None
    assert await_args.kwargs["api_key_stream_fair_share_threshold_pct"] == 37
    assert await_args.kwargs["concurrency_caps"].stream_limit == 128


@pytest.mark.asyncio
async def test_drain_retirement_defers_to_registered_admission_waiter() -> None:
    """A registered admission waiter owns a turn not yet counted into the
    queue (it may be suspended on the pre-lock fair-share resolve, issue
    #1971); drain retirement must not close the bridge under it, and must
    proceed once the waiter unwinds."""

    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    session.admission_waiter_count = 1
    close_bounded = AsyncMock()
    fake_self = SimpleNamespace(_close_http_bridge_session_bounded=close_bounded)

    retired = await mixin._retire_http_bridge_after_drain_if_ready(fake_self, session)

    assert retired is False
    close_bounded.assert_not_awaited()
    assert not session.upstream_close_attempted

    session.admission_waiter_count = 0
    retired = await mixin._retire_http_bridge_after_drain_if_ready(fake_self, session)

    assert retired is True
    close_bounded.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key_id", [None, "key-leased"])
async def test_submit_with_held_lease_never_reads_settings(
    monkeypatch: pytest.MonkeyPatch,
    api_key_id: str | None,
) -> None:
    """A keyed session already holding its stream lease admits turns without
    any settings-cache dependency — a stalled or unavailable settings DB must
    not block or fail requests that need no lease reacquisition."""

    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session(api_key_id=api_key_id)
    session.account_lease = _make_lease("l-held")
    monkeypatch.setattr(service._load_balancer, "release_account_lease", AsyncMock())

    settings_get = AsyncMock(side_effect=AssertionError("settings cache must not be read for a leased session"))
    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_service_get_settings_cache",
        lambda: SimpleNamespace(get=settings_get),
    )

    prewarm_reached = asyncio.Event()

    async def hold_in_prewarm(*_args: object, **_kwargs: object) -> None:
        prewarm_reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock(side_effect=hold_in_prewarm))

    request_state = proxy_service._WebSocketRequestState(
        request_id="req-leased-no-settings",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )
    submit_task = asyncio.create_task(
        service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )
    )
    # Reaching prewarm proves the first admission section completed without
    # touching the settings cache (the mock would have raised).
    await asyncio.wait_for(prewarm_reached.wait(), timeout=1)
    settings_get.assert_not_awaited()

    submit_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(submit_task, timeout=1)
    settings_get.assert_not_awaited()
    assert session.admission_waiter_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key_id", [None, "key-stall"])
@pytest.mark.parametrize("failure_kind", ["cancel", "read-error", "usage-cancel"])
async def test_submit_resolves_snapshot_before_pending_lock(
    monkeypatch: pytest.MonkeyPatch,
    api_key_id: str | None,
    failure_kind: str,
) -> None:
    """Issue #1971: DB-backed admission reads must not hold pending_lock."""

    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session(api_key_id=api_key_id)
    lease = _make_lease("l-stall")
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", AsyncMock(return_value=lease))
    monkeypatch.setattr(service._load_balancer, "release_account_lease", AsyncMock())
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock())

    settings_blocked = asyncio.Event()
    release_settings = asyncio.Event()
    usage_check_blocked = asyncio.Event()

    async def stalled_get() -> SimpleNamespace:
        settings_blocked.set()
        await release_settings.wait()
        if failure_kind == "usage-cancel":
            return SimpleNamespace()
        raise RuntimeError("settings unavailable")

    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_service_get_settings_cache",
        lambda: SimpleNamespace(get=stalled_get),
    )

    async def stalled_usage_check(_account_id: str) -> OwnerAuthorization:
        usage_check_blocked.set()
        await asyncio.Event().wait()
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    monkeypatch.setattr(
        service._load_balancer,
        "authorize_account_fresh",
        stalled_usage_check,
    )

    request_state = proxy_service._WebSocketRequestState(
        request_id="req-settings-stall",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )
    submit_task = asyncio.create_task(
        service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )
    )
    await asyncio.wait_for(settings_blocked.wait(), timeout=1)

    # While the settings refresh is stalled, pending_lock must stay free.
    lock_acquired = False
    with anyio.move_on_after(0.2):
        async with session.pending_lock:
            lock_acquired = True
    assert lock_acquired, "submit held pending_lock across the stalled settings refresh"

    if failure_kind == "cancel":
        submit_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(submit_task, timeout=1)
    elif failure_kind == "usage-cancel":
        release_settings.set()
        await asyncio.wait_for(usage_check_blocked.wait(), timeout=1)
        lock_acquired = False
        with anyio.move_on_after(0.2):
            async with session.pending_lock:
                lock_acquired = True
        assert lock_acquired, "submit held pending_lock across the stalled usage-policy read"

        submit_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(submit_task, timeout=1)
    else:
        release_settings.set()
        with pytest.raises(RuntimeError, match="settings unavailable"):
            await asyncio.wait_for(submit_task, timeout=1)
    assert session.admission_waiter_count == 0
    assert session.account_lease is None
    service._load_balancer.acquire_account_lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_reacquire_denial_raises_local_cap_envelope() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(acquire_account_lease=AsyncMock(return_value=None)))

    with pytest.raises(ProxyResponseError) as exc_info:
        async with session.pending_lock:
            await mixin._ensure_http_bridge_session_stream_lease_locked(
                fake_self,
                session,
                snapshot=_default_reacquire_snapshot(),
                owner_authorization=_ALLOWED,
            )

    assert exc_info.value.status_code == 429
    assert exc_info.value.payload["error"]["code"] == "account_stream_cap"
    assert session.account_lease is None


@pytest.mark.asyncio
async def test_reacquire_racing_close_releases_fresh_lease() -> None:
    """A close during the acquire await must not strand a lease on the closed session.

    _close_http_bridge_session does not take pending_lock before settling the
    session's lease, so it can set session.closed while acquire_account_lease
    is suspended. The freshly acquired lease must be returned and the turn
    must fail with the closed-bridge envelope instead of installing a lease
    that no cleanup path would ever release.
    """
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    lease = _make_lease("l-race")

    async def acquire_and_close(*_args: object, **_kwargs: object) -> proxy_service.AccountLease:
        session.closed = True
        return lease

    release_account_lease = AsyncMock()
    fake_self = SimpleNamespace(
        _load_balancer=SimpleNamespace(
            acquire_account_lease=AsyncMock(side_effect=acquire_and_close),
            release_account_lease=release_account_lease,
        )
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        async with session.pending_lock:
            await mixin._ensure_http_bridge_session_stream_lease_locked(
                fake_self,
                session,
                snapshot=_default_reacquire_snapshot(),
                owner_authorization=_ALLOWED,
            )

    assert exc_info.value.status_code == 502
    assert exc_info.value.payload["error"]["code"] == "upstream_unavailable"
    assert session.account_lease is None
    release_account_lease.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_reacquire_racing_close_defers_cancellation_until_release() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    lease = _make_lease("l-close-cancel")
    release_started = asyncio.Event()
    finish_release = asyncio.Event()

    async def acquire_and_close(*_args: object, **_kwargs: object) -> proxy_service.AccountLease:
        session.closed = True
        return lease

    async def release_account_lease(released_lease: proxy_service.AccountLease) -> None:
        assert released_lease is lease
        release_started.set()
        await finish_release.wait()

    fake_self = SimpleNamespace(
        _load_balancer=SimpleNamespace(
            acquire_account_lease=AsyncMock(side_effect=acquire_and_close),
            release_account_lease=AsyncMock(side_effect=release_account_lease),
        )
    )

    async def reacquire() -> None:
        async with session.pending_lock:
            await mixin._ensure_http_bridge_session_stream_lease_locked(
                fake_self,
                session,
                snapshot=_default_reacquire_snapshot(),
                owner_authorization=_ALLOWED,
            )

    reacquire_task = asyncio.create_task(reacquire())
    await release_started.wait()
    reacquire_task.cancel()
    reacquire_task.cancel()
    await asyncio.sleep(0)
    assert not reacquire_task.done()

    finish_release.set()
    with pytest.raises(asyncio.CancelledError):
        await reacquire_task

    assert session.account_lease is None
    fake_self._load_balancer.release_account_lease.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_reacquire_noop_when_lease_already_held() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    lease = _make_lease("l4")
    session.account_lease = lease
    fake_self = SimpleNamespace(_load_balancer=SimpleNamespace(acquire_account_lease=AsyncMock()))

    async with session.pending_lock:
        await mixin._ensure_http_bridge_session_stream_lease_locked(
            fake_self, session, snapshot=None, owner_authorization=_ALLOWED
        )

    assert session.account_lease is lease
    fake_self._load_balancer.acquire_account_lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_response_create_admission_failure_releases_reacquired_stream_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    lease = _make_lease("l5")
    acquire_account_lease = AsyncMock(return_value=lease)
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", acquire_account_lease)
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)

    async def assert_prewarm_has_stream_lease(*_args: object, **_kwargs: object) -> None:
        assert session.account_lease is lease

    prewarm = AsyncMock(side_effect=assert_prewarm_has_stream_lease)
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", prewarm)
    monkeypatch.setattr(
        service,
        "_inline_http_bridge_image_urls",
        AsyncMock(return_value='{"type":"response.create","model":"gpt-5.2","input":"hi"}'),
    )
    monkeypatch.setattr(
        service,
        "_acquire_request_state_response_create_admission",
        AsyncMock(
            side_effect=ProxyResponseError(
                429,
                openai_error(
                    "account_response_create_cap",
                    "Account response-create capacity is exhausted.",
                    error_type="rate_limit_error",
                ),
            )
        ),
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-admission-failure",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    assert exc_info.value.payload["error"]["code"] == "account_response_create_cap"
    acquire_account_lease.assert_awaited_once_with(
        "acc-bridge",
        kind="stream",
        estimated_tokens=0.0,
        api_key_id=None,
        api_key_stream_fair_share_threshold_pct=0,
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        routing_tunables=RoutingTunables(),
    )
    prewarm.assert_awaited_once()
    release_account_lease.assert_awaited_once_with(lease)
    assert session.account_lease is None
    assert session.queued_request_count == 0
    assert session.admission_waiter_count == 0


@pytest.mark.asyncio
async def test_turn_rechecks_usage_policy_after_prewarm_before_queue_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    lease = _make_lease("l-policy-race")
    usage_gate = AsyncMock(
        side_effect=[
            OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.AVAILABLE),
            OwnerAuthorization(OwnerAuthorizationKind.USAGE_POLICY_BLOCKED, AccountUsageLimitState.REACHED),
        ]
    )
    acquire_account_lease = AsyncMock(return_value=lease)
    release_account_lease = AsyncMock()
    retire = AsyncMock(return_value=True)
    monkeypatch.setattr(service._load_balancer, "authorize_account_fresh", usage_gate)
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", acquire_account_lease)
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock())
    monkeypatch.setattr(service, "_retire_http_bridge_after_drain_if_ready", retire)
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-policy-race",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.payload["error"]["code"] == "account_usage_limit_reached"
    assert usage_gate.await_count == 2
    acquire_account_lease.assert_awaited_once()
    release_account_lease.assert_awaited_once_with(lease)
    assert session.account_lease is None
    assert session.admission_waiter_count == 0
    assert session.queued_request_count == 0
    assert session.upstream_control.retire_after_drain is True
    retire.assert_awaited_once_with(session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("denied_state", "expected_code"),
    [
        (
            OwnerAuthorization(OwnerAuthorizationKind.USAGE_POLICY_BLOCKED, AccountUsageLimitState.REACHED),
            "account_usage_limit_reached",
        ),
        (OwnerAuthorization(OwnerAuthorizationKind.OWNER_UNAVAILABLE), "previous_response_owner_unavailable"),
    ],
)
async def test_owner_policy_denial_wins_over_queue_full(
    monkeypatch: pytest.MonkeyPatch,
    denied_state: OwnerAuthorization,
    expected_code: str,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session(queued_request_count=1)
    session.account_lease = _make_lease("l-policy-queue-full")
    usage_gate = AsyncMock(return_value=denied_state)
    retire = AsyncMock(return_value=False)
    monkeypatch.setattr(service._load_balancer, "authorize_account_fresh", usage_gate)
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock())
    monkeypatch.setattr(service, "_retire_http_bridge_after_drain_if_ready", retire)
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-policy-queue-full",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=1,
        )

    assert exc_info.value.payload["error"]["code"] == expected_code
    usage_gate.assert_awaited_once_with(session.account.id)
    assert session.queued_request_count == 1
    assert session.admission_waiter_count == 0
    assert session.upstream_control.retire_after_drain is True
    retire.assert_awaited_once_with(session)


@pytest.mark.asyncio
async def test_owner_policy_read_failure_has_stable_product_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    session.account_lease = _make_lease("l-policy-read-failure")
    monkeypatch.setattr(
        service._load_balancer,
        "authorize_account_fresh",
        AsyncMock(return_value=OwnerAuthorization(OwnerAuthorizationKind.AUTHORIZATION_FAILED)),
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-policy-read-failure",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.payload["error"]["code"] == "account_usage_limit_authorization_failed"
    assert session.queued_request_count == 0
    assert session.admission_waiter_count == 0
    assert session.upstream_control.retire_after_drain is False


@pytest.mark.asyncio
async def test_owner_policy_read_cancellation_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    session.account_lease = _make_lease("l-policy-read-cancel")
    monkeypatch.setattr(
        service._load_balancer,
        "authorize_account_fresh",
        AsyncMock(side_effect=asyncio.CancelledError),
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-policy-read-cancel",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(asyncio.CancelledError):
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    assert session.queued_request_count == 0
    assert session.admission_waiter_count == 0


@pytest.mark.asyncio
async def test_turn_fails_closed_when_pinned_owner_is_missing() -> None:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    acquire_account_lease = AsyncMock()
    fake_self = SimpleNamespace(
        _load_balancer=SimpleNamespace(
            acquire_account_lease=acquire_account_lease,
        )
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        async with session.pending_lock:
            await mixin._ensure_http_bridge_session_stream_lease_locked(
                fake_self,
                session,
                snapshot=None,
                owner_authorization=OwnerAuthorization(OwnerAuthorizationKind.OWNER_UNAVAILABLE),
            )

    assert exc_info.value.status_code == 502
    assert exc_info.value.payload["error"]["code"] == "previous_response_owner_unavailable"
    acquire_account_lease.assert_not_awaited()
    assert session.upstream_control.reconnect_requested is True
    assert session.upstream_control.retire_after_drain is True
    assert session.account_lease is None


@pytest.mark.asyncio
async def test_final_lease_check_failure_removes_admission_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _RecordingVirtualScheduler(VirtualClock())
    service = proxy_service.ProxyService(cast(Any, nullcontext()), scheduler=scheduler)
    session = _make_bridge_session()
    lease = _make_lease("l-final-check")
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    ensure_calls = 0

    async def ensure_then_deny(*_args: object, **_kwargs: object) -> None:
        nonlocal ensure_calls
        ensure_calls += 1
        if ensure_calls == 1:
            session.account_lease = lease
            return
        raise ProxyResponseError(
            429,
            openai_error(
                "account_stream_cap",
                "Account stream capacity is exhausted; wait for active streams to finish.",
                error_type="rate_limit_error",
            ),
        )

    monkeypatch.setattr(service, "_ensure_http_bridge_session_stream_lease_locked", ensure_then_deny)
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock())
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-final-lease-check",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    assert exc_info.value.payload["error"]["code"] == "account_stream_cap"
    assert ensure_calls == 2
    assert session.admission_waiter_count == 0
    assert session.queued_request_count == 0
    assert session.account_lease is None
    release_account_lease.assert_awaited_once_with(lease)
    assert "_cleanup_http_bridge_submit_interruption" in scheduler.task_coroutines


@pytest.mark.asyncio
async def test_stale_finalizer_cannot_release_lease_reacquired_for_new_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previous turn's finalizer must not steal the lease reacquired for a new turn.

    The submit registers as an admission waiter atomically with the first
    reacquire, so a stale finalizer running during prewarm sees a non-idle
    session and leaves the fresh lease alone. Without that registration the
    finalizer releases the lease and the second ensure has to acquire again
    (observable as a second acquire_account_lease call).
    """
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    lease = _make_lease("l8")
    acquire_account_lease = AsyncMock(return_value=lease)
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", acquire_account_lease)
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)

    async def stale_finalizer_during_prewarm(*_args: object, **_kwargs: object) -> None:
        # Simulates the previous turn's terminal path / stream finalizer
        # unwinding between the first reacquire and queue admission.
        await service._maybe_release_idle_http_bridge_session_lease(session)
        assert session.account_lease is lease

    monkeypatch.setattr(
        service, "_maybe_prewarm_http_bridge_session", AsyncMock(side_effect=stale_finalizer_during_prewarm)
    )
    monkeypatch.setattr(
        service,
        "_inline_http_bridge_image_urls",
        AsyncMock(return_value='{"type":"response.create","model":"gpt-5.2","input":"hi"}'),
    )
    monkeypatch.setattr(
        service,
        "_acquire_request_state_response_create_admission",
        AsyncMock(
            side_effect=ProxyResponseError(
                429,
                openai_error(
                    "account_response_create_cap",
                    "Account response-create capacity is exhausted.",
                    error_type="rate_limit_error",
                ),
            )
        ),
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-stale-finalizer-race",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError):
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    # One acquisition only: the stale finalizer never released the lease, so
    # the ensure at queue admission did not have to acquire a second time.
    acquire_account_lease.assert_awaited_once_with(
        "acc-bridge",
        kind="stream",
        estimated_tokens=0.0,
        api_key_id=None,
        api_key_stream_fair_share_threshold_pct=0,
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        routing_tunables=RoutingTunables(),
    )
    # The admission-failure cleanup settles the lease exactly once.
    release_account_lease.assert_awaited_once_with(lease)
    assert session.account_lease is None
    assert session.admission_waiter_count == 0
    assert session.queued_request_count == 0


@pytest.mark.asyncio
async def test_prewarm_failure_retires_closed_session_after_last_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    service._http_bridge_sessions[session.key] = session
    lease = _make_lease("l-prewarm-failure")
    acquire_account_lease = AsyncMock(return_value=lease)
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", acquire_account_lease)
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    monkeypatch.setattr(service, "_fail_pending_websocket_requests", AsyncMock())

    async def fail_reader_during_prewarm(*_args: object, **_kwargs: object) -> None:
        retired = await service._fail_http_bridge_reader_and_maybe_retire(
            session,
            error_code="stream_incomplete",
            error_message="prewarm upstream closed",
        )
        assert retired is False
        assert service._http_bridge_sessions[session.key] is session
        raise RuntimeError("prewarm failed")

    monkeypatch.setattr(
        service,
        "_maybe_prewarm_http_bridge_session",
        AsyncMock(side_effect=fail_reader_during_prewarm),
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-prewarm-failure",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(RuntimeError, match="prewarm failed"):
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    acquire_account_lease.assert_awaited_once_with(
        "acc-bridge",
        kind="stream",
        estimated_tokens=0.0,
        api_key_id=None,
        api_key_stream_fair_share_threshold_pct=0,
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        routing_tunables=RoutingTunables(),
    )
    release_account_lease.assert_awaited_once_with(lease)
    assert session.admission_waiter_count == 0
    assert session.account_lease is None
    assert session.key not in service._http_bridge_sessions


@pytest.mark.asyncio
async def test_prewarm_policy_denial_retires_session_after_last_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    service._http_bridge_sessions[session.key] = session
    lease = _make_lease("l-prewarm-policy-denial")
    session.account_lease = lease
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    monkeypatch.setattr(service._durable_bridge, "lookup_retry_circuit", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_fail_pending_websocket_requests", AsyncMock())

    async def deny_during_prewarm(*_args: object, **_kwargs: object) -> None:
        session.upstream_control.reconnect_requested = True
        session.upstream_control.retire_after_drain = True
        raise ProxyResponseError(
            429,
            openai_error("account_usage_limit_reached", "Account usage limit reached."),
        )

    monkeypatch.setattr(
        service,
        "_maybe_prewarm_http_bridge_session",
        AsyncMock(side_effect=deny_during_prewarm),
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-prewarm-policy-denial",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError):
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )

    assert [awaited.args for awaited in release_account_lease.await_args_list] == [(lease,), (None,)]
    cast(AsyncMock, session.upstream.close).assert_awaited_once()
    assert session.admission_waiter_count == 0
    assert session.account_lease is None
    assert session.closed is True
    assert session.upstream_close_attempted is True


@pytest.mark.asyncio
async def test_level_cancelled_submit_finishes_cleanup_without_leaking_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-08-30 livelock regression at the product path: a client disconnect
    (level-cancelled scope) during submit must neither busy-spin the
    defer-cancellation wait nor grow the cleanup task's callback list, and the
    interruption cleanup must still run to completion before the cancellation
    surfaces."""

    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    lease = _make_lease("l-level-cancel")
    acquire_account_lease = AsyncMock(return_value=lease)
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", acquire_account_lease)
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)

    prewarm_started = asyncio.Event()
    hold_prewarm = asyncio.Event()

    async def wait_in_prewarm(*_args: object, **_kwargs: object) -> None:
        prewarm_started.set()
        await hold_prewarm.wait()

    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock(side_effect=wait_in_prewarm))

    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    cleanup_task_holder: dict[str, asyncio.Task[None] | None] = {"task": None}
    original_cleanup = service._cleanup_http_bridge_submit_interruption

    async def delayed_cleanup(
        cleanup_session: proxy_service._HTTPBridgeSession,
        *,
        request_state: proxy_service._WebSocketRequestState,
        gate_acquired: bool,
        request_enqueued: bool,
        counted_in_queue: bool,
        admission_waiter_registered: bool = False,
    ) -> None:
        cleanup_task_holder["task"] = cast("asyncio.Task[None] | None", asyncio.current_task())
        cleanup_started.set()
        await finish_cleanup.wait()
        await original_cleanup(
            cleanup_session,
            request_state=request_state,
            gate_acquired=gate_acquired,
            request_enqueued=request_enqueued,
            counted_in_queue=counted_in_queue,
            admission_waiter_registered=admission_waiter_registered,
        )

    monkeypatch.setattr(service, "_cleanup_http_bridge_submit_interruption", delayed_cleanup)
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-level-cancel",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    scope_holder: dict[str, anyio.CancelScope] = {}
    submit_cancelled = False

    async def run_submit() -> None:
        nonlocal submit_cancelled
        with anyio.CancelScope() as scope:
            scope_holder["scope"] = scope
            try:
                await service._submit_http_bridge_request(
                    session,
                    request_state=request_state,
                    text_data=request_state.request_text or "{}",
                    queue_limit=8,
                )
            except asyncio.CancelledError:
                submit_cancelled = True
                raise

    submit_task = asyncio.create_task(run_submit())
    await asyncio.wait_for(prewarm_started.wait(), timeout=1)
    scope_holder["scope"].cancel()
    await asyncio.wait_for(cleanup_started.wait(), timeout=1)

    # The level cancellation stays pending while cleanup is held. The old
    # unguarded loop busy-spun here, leaking >900 shield callbacks onto the
    # cleanup task within 50ms.
    await asyncio.sleep(0.05)
    cleanup_task = cleanup_task_holder["task"]
    assert cleanup_task is not None
    assert len(getattr(cleanup_task, "_callbacks", None) or []) <= 3
    assert not cleanup_task.done()

    finish_cleanup.set()
    await asyncio.wait_for(submit_task, timeout=1)

    # Cleanup ran to completion and the cancellation surfaced afterwards.
    assert submit_cancelled
    assert scope_holder["scope"].cancelled_caught
    release_account_lease.assert_awaited_once_with(lease)
    assert session.admission_waiter_count == 0
    assert session.account_lease is None


@pytest.mark.asyncio
async def test_prewarm_cancellation_cannot_interrupt_waiter_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    lease = _make_lease("l-prewarm-cancel")
    acquire_account_lease = AsyncMock(return_value=lease)
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "acquire_account_lease", acquire_account_lease)
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)

    prewarm_started = asyncio.Event()
    hold_prewarm = asyncio.Event()

    async def wait_in_prewarm(*_args: object, **_kwargs: object) -> None:
        prewarm_started.set()
        await hold_prewarm.wait()

    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock(side_effect=wait_in_prewarm))
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    original_cleanup = service._cleanup_http_bridge_submit_interruption

    async def delayed_cleanup(
        cleanup_session: proxy_service._HTTPBridgeSession,
        *,
        request_state: proxy_service._WebSocketRequestState,
        gate_acquired: bool,
        request_enqueued: bool,
        counted_in_queue: bool,
        admission_waiter_registered: bool = False,
    ) -> None:
        cleanup_started.set()
        await finish_cleanup.wait()
        await original_cleanup(
            cleanup_session,
            request_state=request_state,
            gate_acquired=gate_acquired,
            request_enqueued=request_enqueued,
            counted_in_queue=counted_in_queue,
            admission_waiter_registered=admission_waiter_registered,
        )

    monkeypatch.setattr(service, "_cleanup_http_bridge_submit_interruption", delayed_cleanup)
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-prewarm-cancel",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )
    submit_task = asyncio.create_task(
        service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=8,
        )
    )

    await prewarm_started.wait()
    submit_task.cancel()
    await cleanup_started.wait()
    submit_task.cancel()
    finish_cleanup.set()

    with pytest.raises(asyncio.CancelledError):
        await submit_task

    acquire_account_lease.assert_awaited_once_with(
        "acc-bridge",
        kind="stream",
        estimated_tokens=0.0,
        api_key_id=None,
        api_key_stream_fair_share_threshold_pct=0,
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=8),
        routing_tunables=RoutingTunables(),
    )
    release_account_lease.assert_awaited_once_with(lease)
    assert session.admission_waiter_count == 0
    assert session.account_lease is None


@pytest.mark.asyncio
async def test_queue_full_submit_unregisters_admission_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session(queued_request_count=1)
    lease = _make_lease("l9")
    session.account_lease = lease
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock())
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-queue-full",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.2","input":"hi"}',
        transport="http",
        skip_request_log=True,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=request_state.request_text or "{}",
            queue_limit=1,
        )

    assert exc_info.value.payload["error"]["code"] == "bridge_queue_full"
    assert session.admission_waiter_count == 0
    # The session still has queued work, so its lease is retained.
    assert session.account_lease is lease
    release_account_lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_upstream_terminal_drain_releases_abandoned_session_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    lease = _make_lease("l6")
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-upstream-terminal-drain",
        model="gpt-5.2",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        response_id="resp-upstream-terminal-drain",
        awaiting_response_created=False,
        event_queue=None,
        transport="http",
        skip_request_log=True,
        draining_until_terminal=True,
    )
    session = _make_bridge_session()
    session.pending_requests.append(request_state)
    session.account_lease = lease
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    monkeypatch.setattr(service, "_finalize_websocket_request_state", AsyncMock())
    monkeypatch.setattr(service, "_register_http_bridge_previous_response_id", AsyncMock())

    await service._process_http_bridge_upstream_text(
        session,
        json.dumps(
            {
                "type": "response.completed",
                "response": {
                    "id": request_state.response_id,
                    "object": "response",
                    "status": "completed",
                    "output": [],
                },
            }
        ),
    )

    assert not session.pending_requests
    assert session.account_lease is None
    release_account_lease.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_grouped_terminal_error_releases_abandoned_session_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grouped terminal errors on detached requests must release the idle lease.

    Two detached follow-ups (event_queue=None, draining) sharing the same
    previous_response_id are settled together by the grouped
    previous_response_not_found branch, which returns before the single
    terminal path's release hook; no downstream stream finalizer remains,
    so the branch itself must release the now-idle session's stream lease.
    """
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    lease = _make_lease("l7")
    session = _make_bridge_session()
    for index in range(2):
        session.pending_requests.append(
            proxy_service._WebSocketRequestState(
                request_id=f"req-grouped-{index}",
                model="gpt-5.2",
                service_tier=None,
                reasoning_effort=None,
                api_key_reservation=None,
                started_at=1.0,
                previous_response_id="resp-grouped-prev",
                awaiting_response_created=False,
                event_queue=None,
                transport="http",
                skip_request_log=True,
                draining_until_terminal=True,
            )
        )
    session.account_lease = lease
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    finalize = AsyncMock()
    monkeypatch.setattr(service, "_finalize_websocket_request_state", finalize)

    await service._process_http_bridge_upstream_text(
        session,
        json.dumps(
            {
                "type": "error",
                "code": "previous_response_not_found",
                "message": "Previous response with id 'resp-grouped-prev' not found.",
                "param": "previous_response_id",
            }
        ),
    )

    assert not session.pending_requests
    assert finalize.await_count == 2
    assert session.upstream_control.reconnect_requested is True
    assert session.account_lease is None
    release_account_lease.assert_awaited_once_with(lease)


def _make_sweep_service(session: proxy_service._HTTPBridgeSession, close_bounded: AsyncMock) -> SimpleNamespace:
    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    service = SimpleNamespace(
        _http_bridge_lock=anyio.Lock(),
        _http_bridge_sessions={},
        _http_bridge_detached_sessions={id(session): session},
        _close_http_bridge_session_bounded=close_bounded,
    )

    async def retire(target: proxy_service._HTTPBridgeSession, **kwargs: Any) -> bool:
        return await mixin._retire_http_bridge_after_drain_if_ready(service, target, **kwargs)

    service._retire_http_bridge_after_drain_if_ready = retire
    return service


@pytest.mark.asyncio
async def test_detached_retire_sweep_is_bounded_by_pending_lock_wait(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The per-request fail-safe sweep must not park behind one detached
    session whose ``pending_lock`` never frees (2026-09-07: an anyio 4.13
    lost-wakeup queued ~100 live request tasks behind a single detached
    generation). It skips that session for this pass and returns."""

    from app.modules.proxy._service.http_bridge import helpers as http_bridge_helpers

    monkeypatch.setattr(http_bridge_helpers, "_HTTP_BRIDGE_DETACHED_RETIRE_LOCK_WAIT_SECONDS", 0.05)
    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    close_bounded = AsyncMock()
    service = _make_sweep_service(session, close_bounded)

    release = asyncio.Event()

    async def hold_lock_forever() -> None:
        async with session.pending_lock:
            await release.wait()

    holder = asyncio.create_task(hold_lock_forever())
    await asyncio.sleep(0)
    assert session.pending_lock.locked()

    started = time.perf_counter()
    with caplog.at_level("WARNING", logger="app.modules.proxy.service"):
        await asyncio.wait_for(
            http_bridge_helpers._release_http_bridge_unanchored_handoffs_for_request(
                cast(Any, service), request_scope_id="req-sweep"
            ),
            timeout=1,
        )
    elapsed = time.perf_counter() - started
    # Returned at the configured bound (0.05s) plus scheduling margin, not
    # merely "eventually": a regression to a longer or unbounded wait fails here.
    assert 0.04 <= elapsed < 0.5, elapsed

    close_bounded.assert_not_awaited()
    assert not session.upstream_close_attempted
    assert any("Skipping detached HTTP bridge retire check" in record.getMessage() for record in caplog.records)
    # The lock is still owned by the holder: the sweep neither stole nor broke it.
    assert session.pending_lock.locked()
    assert session.pending_lock.statistics().tasks_waiting == 0

    release.set()
    await holder


@pytest.mark.asyncio
async def test_detached_retire_sweep_retires_when_lock_is_free() -> None:
    from app.modules.proxy._service.http_bridge import helpers as http_bridge_helpers

    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    close_bounded = AsyncMock()
    service = _make_sweep_service(session, close_bounded)

    await asyncio.wait_for(
        http_bridge_helpers._release_http_bridge_unanchored_handoffs_for_request(
            cast(Any, service), request_scope_id="req-sweep"
        ),
        timeout=1,
    )

    close_bounded.assert_awaited_once()
    assert session.upstream_close_attempted
    assert not session.pending_lock.locked()


@pytest.mark.asyncio
async def test_retire_without_timeout_still_waits_for_pending_lock() -> None:
    """Lifecycle owners keep the unbounded wait: the check runs once the lock frees."""

    mixin = http_bridge_request_submit_module._HTTPBridgeRequestSubmitMixin
    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    close_bounded = AsyncMock()
    fake_self = SimpleNamespace(_close_http_bridge_session_bounded=close_bounded)

    release = asyncio.Event()

    async def hold_lock_briefly() -> None:
        async with session.pending_lock:
            await release.wait()

    holder = asyncio.create_task(hold_lock_briefly())
    await asyncio.sleep(0)
    retire_task = asyncio.create_task(mixin._retire_http_bridge_after_drain_if_ready(fake_self, session))
    await asyncio.sleep(0.05)
    assert not retire_task.done()

    release.set()
    await holder
    assert await asyncio.wait_for(retire_task, timeout=1) is True
    close_bounded.assert_awaited_once()


@pytest.mark.asyncio
async def test_bounded_sweep_preserves_and_retries_retained_replacement_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.proxy._service.http_bridge import helpers as http_bridge_helpers

    clock = VirtualClock(monotonic_value=100.0)
    scheduler = _RecordingVirtualScheduler(clock)
    service = proxy_service.ProxyService(cast(Any, nullcontext()), clock=clock, scheduler=scheduler)
    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    lease = proxy_service.AccountLease(
        lease_id="retained-replacement-sweep",
        account_id="replacement-account",
        kind="stream",
        acquired_at=100.0,
    )
    session.pending_account_lease_releases.append(lease)
    service._http_bridge_detached_sessions[id(session)] = session
    retry_started = asyncio.Event()
    allow_retry = asyncio.Event()
    release_holder = asyncio.Event()
    release_calls = 0

    async def release_account_lease(account_lease: proxy_service.AccountLease | None) -> None:
        nonlocal release_calls
        assert account_lease is lease
        release_calls += 1
        if release_calls == 1:
            raise RuntimeError("retain the replacement lease for retry")
        retry_started.set()
        await allow_retry.wait()

    async def hold_pending_lock() -> None:
        async with session.pending_lock:
            await release_holder.wait()

    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)
    try:
        await service._close_http_bridge_session(session)
        original_close_task = session.resource_close_task
        original_close_attempted = session.upstream_close_attempted
        assert session.closed
        assert session.pending_account_lease_releases == [lease]
        cast(AsyncMock, session.upstream.close).assert_awaited_once()

        holder = scheduler.create_task(hold_pending_lock())
        await scheduler.drain()
        sweep = scheduler.create_task(
            http_bridge_helpers._release_http_bridge_unanchored_handoffs_for_request(
                service, request_scope_id="bounded-retained-sweep"
            )
        )
        await scheduler.drain()
        assert session.pending_lock.statistics().tasks_waiting == 1
        await scheduler.advance(4.9)
        assert not sweep.done()
        await scheduler.advance(0.1)
        assert sweep.done()
        await sweep

        assert session.pending_lock.locked()
        assert session.pending_lock.statistics().tasks_waiting == 0
        assert service._http_bridge_detached_sessions[id(session)] is session
        assert session.pending_account_lease_releases == [lease]
        assert session.resource_close_task is original_close_task
        assert session.upstream_close_attempted is original_close_attempted
        assert release_calls == 1
        cast(AsyncMock, session.upstream.close).assert_awaited_once()

        release_holder.set()
        await holder
        later_sweep = scheduler.create_task(
            http_bridge_helpers._release_http_bridge_unanchored_handoffs_for_request(
                service, request_scope_id="later-retained-sweep"
            )
        )
        await asyncio.wait_for(retry_started.wait(), timeout=1.0)
        account_cleanup = scheduler.create_task(service.close_http_bridge_sessions_for_account(lease.account_id))
        await scheduler.drain()
        assert release_calls == 2
        allow_retry.set()
        await asyncio.gather(later_sweep, account_cleanup)
        await scheduler.drain()

        assert release_calls == 2
        assert session.pending_account_lease_releases == []
        assert service._http_bridge_detached_sessions == {}
        cast(AsyncMock, session.upstream.close).assert_awaited_once()
        assert scheduler.task_coroutines.count("_release_http_bridge_session_account_leases") == 1
        assert scheduler.pending_timers == 0
        assert not scheduler.owned_tasks
    finally:
        release_holder.set()
        allow_retry.set()
        await scheduler.cancel_owned_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_kind", ["admission", "handoff"])
async def test_bounded_sweep_preserves_live_turn_owner_and_account_lease(
    monkeypatch: pytest.MonkeyPatch,
    owner_kind: str,
) -> None:
    from app.modules.proxy._service.http_bridge import helpers as http_bridge_helpers

    clock = VirtualClock(monotonic_value=100.0)
    scheduler = _RecordingVirtualScheduler(clock)
    service = proxy_service.ProxyService(cast(Any, nullcontext()), clock=clock, scheduler=scheduler)
    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    lease = proxy_service.AccountLease(
        lease_id="live-owner-sweep",
        account_id=session.account.id,
        kind="stream",
        acquired_at=100.0,
    )
    session.account_lease = lease
    if owner_kind == "admission":
        session.admission_waiter_count = 1
    else:
        session.unanchored_reservation_id = "foreign-handoff-owner"
    service._http_bridge_detached_sessions[id(session)] = session
    release_account_lease = AsyncMock()
    monkeypatch.setattr(service._load_balancer, "release_account_lease", release_account_lease)

    try:
        await http_bridge_helpers._release_http_bridge_unanchored_handoffs_for_request(
            service, request_scope_id="unrelated-sweep"
        )
        assert not session.closed
        assert not session.upstream_close_attempted
        assert session.account_lease is lease
        assert service._http_bridge_detached_sessions[id(session)] is session
        release_account_lease.assert_not_awaited()
        cast(AsyncMock, session.upstream.close).assert_not_awaited()

        session.admission_waiter_count = 0
        session.unanchored_reservation_id = None
        await http_bridge_helpers._release_http_bridge_unanchored_handoffs_for_request(
            service, request_scope_id="after-owner-release"
        )
        await scheduler.drain()
        assert session.closed
        assert session.account_lease is None
        assert service._http_bridge_detached_sessions == {}
        release_account_lease.assert_awaited_once_with(lease)
        cast(AsyncMock, session.upstream.close).assert_awaited_once()
        assert scheduler.pending_timers == 0
        assert not scheduler.owned_tasks
    finally:
        await scheduler.cancel_owned_tasks()


@pytest.mark.asyncio
async def test_lifecycle_retirement_waits_beyond_the_sweep_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = _RecordingVirtualScheduler(clock)
    service = proxy_service.ProxyService(cast(Any, nullcontext()), clock=clock, scheduler=scheduler)
    session = _make_bridge_session()
    session.upstream_control.reconnect_requested = True
    session.upstream_control.retire_after_drain = True
    service._http_bridge_detached_sessions[id(session)] = session
    monkeypatch.setattr(service._load_balancer, "release_account_lease", AsyncMock())
    release_holder = asyncio.Event()

    async def hold_pending_lock() -> None:
        async with session.pending_lock:
            await release_holder.wait()

    try:
        holder = scheduler.create_task(hold_pending_lock())
        await scheduler.drain()
        retirement = scheduler.create_task(service._retire_http_bridge_after_drain_if_ready(session))
        await scheduler.drain()
        assert session.pending_lock.statistics().tasks_waiting == 1
        await scheduler.advance(6.0)
        assert not retirement.done()
        assert scheduler.pending_timers == 0
        cast(AsyncMock, session.upstream.close).assert_not_awaited()

        release_holder.set()
        await holder
        assert await retirement
        await scheduler.drain()
        cast(AsyncMock, session.upstream.close).assert_awaited_once()
        assert service._http_bridge_detached_sessions == {}
        assert scheduler.pending_timers == 0
        assert not scheduler.owned_tasks
    finally:
        release_holder.set()
        await scheduler.cancel_owned_tasks()
