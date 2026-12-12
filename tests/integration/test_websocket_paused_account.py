from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.proxy.account_cache as account_cache_module
import app.modules.proxy.api as proxy_api_module
import app.modules.proxy.service as proxy_module
from app.db.models import Account, AccountStatus, ApiKeyUsageReservation
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.service import AccountsService
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService, LimitRuleInput
from app.modules.proxy._load_balancer.types import AccountLease
from app.modules.proxy.account_cache import (
    RoutingAvailabilityCache,
    clear_account_routing_unavailable,
    get_routing_availability_cache,
)
from tests.integration.test_proxy_websocket_responses import (
    _assert_ws_single_response_lifecycle_completed,
    _completed_first_turn_upstream_batch,
    _receive_until_terminal,
    _SequencedUpstreamWebSocket,
    _websocket_response_batch,
    _websocket_settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(20)]

_PATH = "/backend-api/codex/responses"
_FIRST = {"role": "user", "content": [{"type": "input_text", "text": "Remember amber-moon-728."}]}
_DELTA = {"role": "user", "content": [{"type": "input_text", "text": "Repeat the code."}]}
_PARENT = "resp_paused_first"


def _create(items, *, parent=None):
    payload = {"type": "response.create", "model": "gpt-5.4", "input": items, "stream": True}
    if parent is not None:
        payload["previous_response_id"] = parent
    return payload


class _OpenSocketFixture:
    """Keep the API and database real while replacing the external transport."""

    def __init__(self, monkeypatch, upstreams, *, limited=False):
        self.upstreams = deque(upstreams)
        self.connects = []
        self.released_leases = []
        self.keys = {}
        self.account = None
        self.limited = limited
        fixture = self
        original_release = proxy_module.LoadBalancer.release_account_lease

        class SettingsCache:
            async def get(self):
                return _websocket_settings(proxy_account_response_create_limit=1)

        async def allow_firewall(_websocket):
            return None

        async def authenticate(authorization, *, request=None):
            return fixture.keys[authorization]

        async def connect(service, headers, *, request_state, **kwargs):
            assert fixture.account is not None
            lease_id = f"paused-test-{len(fixture.connects)}"
            request_state.websocket_stream_lease = AccountLease(
                lease_id=lease_id,
                account_id=fixture.account.id,
                kind="stream",
                acquired_at=0.0,
                api_key_id=request_state.api_key.id,
            )
            fixture.connects.append(lease_id)
            return fixture.account, fixture.upstreams.popleft()

        async def release(load_balancer, lease):
            if lease is not None and lease.lease_id.startswith("paused-test-"):
                fixture.released_leases.append(lease.lease_id)
                return
            await original_release(load_balancer, lease)

        async def write_request_log(service, **kwargs):
            return None

        monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
        monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", authenticate)
        monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: SettingsCache())
        monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", connect)
        monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", write_request_log)
        monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", release)

    async def prepare(self, publish_routing_status=True):
        async with SessionLocal() as session:
            account = Account(
                id="paused_socket_owner",
                chatgpt_account_id="paused_socket_owner",
                email="paused-socket@example.com",
                plan_type="plus",
                access_token_encrypted=b"access",
                refresh_token_encrypted=b"refresh",
                id_token_encrypted=b"id",
                last_refresh=proxy_module.utcnow(),
                status=AccountStatus.ACTIVE,
            )
            session.add(account)
            await session.commit()
            await session.refresh(account)
            session.expunge(account)
            self.account = account
            if publish_routing_status:
                clear_account_routing_unavailable(account.id)
        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            for name in ("first", "second"):
                key = await service.create_key(
                    ApiKeyCreateData(
                        name=f"paused-{name}",
                        allowed_models=None,
                        limits=(
                            [LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)]
                            if self.limited
                            else []
                        ),
                    )
                )
                self.keys[f"Bearer {name}"] = await service.get_key_by_id(key.id)

    def headers(self, *, key="first", session="paused-session", conversation="paused-conversation"):
        return {"Authorization": f"Bearer {key}", "session_id": session, "thread-id": conversation}


def _complete(websocket, payload, expected):
    websocket.send_json(payload)
    events, disconnect = _receive_until_terminal(websocket)
    assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == expected


async def _set_paused(fixture, paused):
    async with SessionLocal() as session:
        service = AccountsService(AccountsRepository(session))
        if paused:
            assert await service.pause_account(fixture.account.id)
        else:
            assert await service.reactivate_account(fixture.account.id)


async def _assert_no_reserved_usage():
    async with SessionLocal() as session:
        rows = (await session.scalars(select(ApiKeyUsageReservation))).all()
        assert rows
        assert all(row.status != "reserved" for row in rows)


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("parent", [None, _PARENT])
@pytest.mark.parametrize("pause_during_admission", [False, True])
def test_open_socket_blocks_paused_account_and_resumes_same_context(
    app_instance, monkeypatch, path, parent, pause_during_admission
):
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch(_PARENT),
            _completed_first_turn_upstream_batch("resp_after_reactivation"),
        ],
    )
    fixture = _OpenSocketFixture(monkeypatch, [upstream], limited=True)
    logs = []

    async def record(service, **kwargs):
        logs.append(kwargs)

    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", record)
    original_acquire = proxy_module.ProxyService._acquire_account_response_create_lease_or_overload
    pause_next = False

    async def acquire(service, **kwargs):
        nonlocal pause_next
        lease = await original_acquire(service, **kwargs)
        if pause_next:
            pause_next = False
            await _set_paused(fixture, True)
        return lease

    monkeypatch.setattr(proxy_module.ProxyService, "_acquire_account_response_create_lease_or_overload", acquire)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        assert fixture.account is not None
        try:
            with client.websocket_connect(path, headers=fixture.headers()) as websocket:
                _complete(websocket, _create([_FIRST]), _PARENT)
                if pause_during_admission:
                    pause_next = True
                else:
                    client.portal.call(_set_paused, fixture, True)
                # The socket intentionally retains an older ACTIVE ORM snapshot.
                assert fixture.account.status == AccountStatus.ACTIVE
                rejected_input = [_DELTA] if parent else [_FIRST, _DELTA]
                websocket.send_json(_create(rejected_input, parent=parent))
                events, disconnect = _receive_until_terminal(websocket)
                assert disconnect is None
                assert len(events) == 1
                assert events[0]["type"] == "response.failed"
                expected = "previous_response_owner_unavailable" if parent else "preferred_account_unavailable"
                assert events[0]["response"]["error"]["code"] == expected
                assert len(upstream.sent_text) == 1
                assert not upstream.closed
                assert len(fixture.connects) == 1
                client.portal.call(_assert_no_reserved_usage)
                rejected_logs = [log for log in logs if log["status"] == "error"]
                assert [log["error_code"] for log in rejected_logs] == [expected]
                assert rejected_logs[0]["account_id"] is None

                client.portal.call(_set_paused, fixture, False)
                _complete(websocket, _create([_DELTA], parent=_PARENT), "resp_after_reactivation")
                assert len(fixture.connects) == 1
                assert json.loads(upstream.sent_text[-1])["previous_response_id"] == _PARENT
                assert json.loads(upstream.sent_text[-1])["input"] == [_DELTA]
                assert "amber-moon-728" not in upstream.sent_text[-1]
        finally:
            client.portal.call(_set_paused, fixture, False)
    assert fixture.released_leases == ["paused-test-0"]


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
def test_pause_rejects_new_frame_without_interrupting_streaming_response(app_instance, monkeypatch, path):
    first_batch = _websocket_response_batch(_PARENT, completed=False)
    terminal = _completed_first_turn_upstream_batch(_PARENT)[-1]
    upstream = _SequencedUpstreamWebSocket([], deferred_message_batches=[first_batch])
    fixture = _OpenSocketFixture(monkeypatch, [upstream], limited=True)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        assert fixture.account is not None
        try:
            with client.websocket_connect(path, headers=fixture.headers()) as websocket:
                websocket.send_json(_create([_FIRST]))
                for _ in first_batch:
                    websocket.receive_json()
                client.portal.call(_set_paused, fixture, True)
                websocket.send_json(_create([_DELTA]))
                events, disconnect = _receive_until_terminal(websocket)
                assert disconnect is None
                assert events[-1]["response"]["error"]["code"] == "preferred_account_unavailable"
                assert len(upstream.sent_text) == 1
                assert not upstream.closed
                client.portal.call(upstream._messages.put_nowait, terminal)
                events, disconnect = _receive_until_terminal(websocket)
                assert disconnect is None
                assert events[-1]["type"] == "response.completed"
                assert events[-1]["response"]["id"] == _PARENT
                client.portal.call(_assert_no_reserved_usage)
        finally:
            client.portal.call(_set_paused, fixture, False)
    assert fixture.released_leases == ["paused-test-0"]


@pytest.mark.parametrize(
    "change", ["none", "remove", "pause", "pause_after_read", "remove_after_read", "remove_after_first"]
)
def test_first_send_reconciles_a_missing_routing_snapshot(app_instance, monkeypatch, change):
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch(_PARENT),
            _completed_first_turn_upstream_batch("resp_next"),
        ],
    )
    fixture = _OpenSocketFixture(monkeypatch, [upstream])
    status_reads = 0

    async def make_unavailable(*, notify=False):
        assert fixture.account is not None
        account_id = fixture.account.id
        async with SessionLocal() as session:
            if change.startswith("remove"):
                await session.execute(delete(Account).where(Account.id == account_id))
            else:
                await session.execute(
                    update(Account).where(Account.id == account_id).values(status=AccountStatus.PAUSED)
                )
            await session.commit()
        if notify:
            replica.mark_unavailable(account_id)

    class StatusSession:
        def __init__(self):
            self.session = SessionLocal()
            self.read_status = False

        async def scalar(self, statement):
            nonlocal status_reads
            status_reads += 1
            self.read_status = True
            return await self.session.scalar(statement)

        async def close(self):
            await self.session.close()
            if self.read_status and change.endswith("after_read"):
                await make_unavailable(notify=True)

        def __getattr__(self, name):
            return getattr(self.session, name)

    replica = RoutingAvailabilityCache(lambda: cast(AsyncSession, StatusSession()))
    original_acquire = proxy_module.ProxyService._acquire_account_response_create_lease_or_overload

    async def acquire(service, **kwargs):
        lease = await original_acquire(service, **kwargs)
        if change in {"remove", "pause"}:
            await make_unavailable()
        return lease

    monkeypatch.setattr(proxy_module.ProxyService, "_acquire_account_response_create_lease_or_overload", acquire)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(replica.refresh_from_db)
        client.portal.call(fixture.prepare, False)
        assert fixture.account is not None
        monkeypatch.setattr("app.modules.proxy.account_cache._routing_availability_cache", replica)
        assert replica.is_unavailable(fixture.account.id)
        with client.websocket_connect(_PATH, headers=fixture.headers()) as websocket:
            if change in {"none", "remove_after_first"}:
                _complete(websocket, _create([_FIRST]), _PARENT)
            if change == "none":
                _complete(websocket, _create([_DELTA], parent=_PARENT), "resp_next")
                assert len(upstream.sent_text) == 2
            else:
                if change == "remove_after_first":
                    client.portal.call(make_unavailable)
                    client.portal.call(replica.refresh_from_db)
                websocket.send_json(_create([_DELTA]))
                events, disconnect = _receive_until_terminal(websocket)
                assert disconnect is None
                assert events[-1]["response"]["error"]["code"] == "preferred_account_unavailable"
                assert len(upstream.sent_text) == int(change == "remove_after_first")
                assert not upstream.closed
                assert replica.is_unavailable(fixture.account.id)
            assert status_reads == 1
            assert len(fixture.connects) == 1


def test_inflight_paused_refresh_does_not_block_reactivated_websocket_continuation(app_instance, monkeypatch):
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch(_PARENT),
            _completed_first_turn_upstream_batch("resp_after_reactivation"),
        ],
    )
    fixture = _OpenSocketFixture(monkeypatch, [upstream])

    async def run_raced_refresh_and_reactivate() -> None:
        cache = get_routing_availability_cache()
        original_close_session = account_cache_module.close_session
        close_entered = asyncio.Event()
        release_close = asyncio.Event()

        async def gated_close_session(session):
            close_entered.set()
            await release_close.wait()
            await original_close_session(session)

        with monkeypatch.context() as mp:
            mp.setattr(account_cache_module, "close_session", gated_close_session)
            refresh_task = asyncio.create_task(cache.refresh_from_db())
            await asyncio.wait_for(close_entered.wait(), timeout=2.0)
            await _set_paused(fixture, False)
            release_close.set()
            await asyncio.wait_for(refresh_task, timeout=2.0)

    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        assert fixture.account is not None
        try:
            with client.websocket_connect(_PATH, headers=fixture.headers()) as websocket:
                _complete(websocket, _create([_FIRST]), _PARENT)
                client.portal.call(_set_paused, fixture, True)
                client.portal.call(run_raced_refresh_and_reactivate)
                _complete(websocket, _create([_DELTA], parent=_PARENT), "resp_after_reactivation")
                assert len(fixture.connects) == 1
                assert json.loads(upstream.sent_text[-1])["previous_response_id"] == _PARENT
                assert json.loads(upstream.sent_text[-1])["input"] == [_DELTA]
        finally:
            client.portal.call(_set_paused, fixture, False)
