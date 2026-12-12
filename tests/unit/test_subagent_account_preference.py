from __future__ import annotations

import asyncio
import inspect
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncGenerator, cast
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi import WebSocket

from app.core.openai.requests import ResponsesRequest
from app.db.models import StickySessionKind
from app.modules.proxy import affinity as proxy_affinity
from app.modules.proxy import service as proxy_service
from app.modules.proxy import subagent_preference
from app.modules.proxy.load_balancer import AccountSelection, LoadBalancer
from app.modules.proxy.sticky_repository import is_reserved_sticky_session_key
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler


def _policy(body: dict[str, Any], *, thread_id: str = "child") -> proxy_affinity._AffinityPolicy:
    return proxy_affinity._sticky_key_for_responses_request(
        ResponsesRequest.model_validate({"instructions": "test", **body}),
        {
            "session-id": "process",
            "thread-id": thread_id,
            "x-openai-subagent": "collab_spawn",
            "x-codex-parent-thread-id": "parent",
        },
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
    )


class _StickyRepository:
    def __init__(self, rows: dict[tuple[str, StickySessionKind], str]) -> None:
        self.rows = rows

    async def get_account_id(self, key: str, *, kind: StickySessionKind, **_: object) -> str | None:
        return self.rows.get((key, kind))

    async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
        self.rows[(key, kind)] = account_id


class _SettingsCache:
    def __init__(self, mode: str) -> None:
        self.mode = mode

    async def get(self) -> SimpleNamespace:
        return SimpleNamespace(subagent_account_preference=self.mode)


def _service(
    sticky: _StickyRepository,
    selector: Any,
) -> proxy_service.ProxyService:
    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=sticky)

    return cast(
        proxy_service.ProxyService,
        SimpleNamespace(_repo_factory=repo_factory, _select_account_with_budget=selector),
    )


def test_affinity_derives_lineage_without_raw_ids_and_rejects_hard_child() -> None:
    fresh = _policy({"model": "gpt-5.6-sol", "input": "work"})
    hard = _policy({"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_secret"})

    assert fresh.subagent_parent_selection_key is not None
    assert fresh.subagent_parent_response_marker_key is not None
    assert "parent" not in fresh.subagent_parent_response_marker_key
    assert hard.subagent_parent_selection_key is None
    assert hard.response_bound_thread_marker_key is not None
    assert "resp_secret" not in hard.response_bound_thread_marker_key
    assert is_reserved_sticky_session_key(hard.response_bound_thread_marker_key)
    assert is_reserved_sticky_session_key(fresh.subagent_parent_response_marker_key)

    explicit_turn = proxy_affinity._sticky_key_for_responses_request(
        ResponsesRequest.model_validate({"model": "gpt-5.6-sol", "instructions": "test", "input": "work"}),
        {
            "session-id": "process",
            "thread-id": "child",
            "x-codex-turn-state": "hard-turn",
            "x-openai-subagent": "collab_spawn",
            "x-codex-parent-thread-id": "parent",
        },
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
    )
    assert explicit_turn.subagent_parent_selection_key is None


def test_lineage_keys_never_reach_the_load_balancer() -> None:
    accepted = set(inspect.signature(LoadBalancer.select_account).parameters)
    for policy in (
        _policy({"model": "gpt-5.6-sol", "input": "work"}),
        _policy({"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"}),
    ):
        assert set(policy.selection_kwargs()) <= accepted


@pytest.mark.asyncio
async def test_parent_bound_mode_prefers_another_account(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _policy({"model": "gpt-5.6-sol", "input": "work"})
    assert policy.subagent_parent_response_marker_key is not None
    sticky = _StickyRepository(
        {(policy.subagent_parent_response_marker_key, StickySessionKind.CODEX_SESSION): "account-parent"}
    )
    calls: list[set[str]] = []

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        excluded = set(cast(set[str], kwargs.get("exclude_account_ids") or set()))
        calls.append(excluded)
        account_id = "account-child" if "account-parent" in excluded else "account-parent"
        return AccountSelection(account=cast(Any, SimpleNamespace(id=account_id)), error_message=None)

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))
    result = await proxy_service.ProxyService._select_account_with_budget_compatible(
        _service(sticky, selector),
        time.monotonic() + 10.0,
        affinity_policy=policy,
        request_stage="first_turn",
    )

    assert result.account is not None and result.account.id == "account-child"
    assert calls == [{"account-parent"}]


@pytest.mark.asyncio
async def test_preference_falls_back_to_parent_and_records_response_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _policy({"model": "gpt-5.6-sol", "input": "work"})
    assert child.subagent_parent_response_marker_key is not None
    sticky = _StickyRepository(
        {(child.subagent_parent_response_marker_key, StickySessionKind.CODEX_SESSION): "account-parent"}
    )
    calls: list[set[str]] = []

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        excluded = set(cast(set[str], kwargs.get("exclude_account_ids") or set()))
        calls.append(excluded)
        if excluded:
            return AccountSelection(account=None, error_message="no alternate", error_code="no_accounts")
        return AccountSelection(account=cast(Any, SimpleNamespace(id="account-parent")), error_message=None)

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))
    result = await proxy_service.ProxyService._select_account_with_budget_compatible(
        _service(sticky, selector),
        time.monotonic() + 10.0,
        affinity_policy=child,
        request_stage="first_turn",
    )
    assert result.account is not None and result.account.id == "account-parent"
    assert calls == [{"account-parent"}, set()]

    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    await proxy_service.ProxyService._select_account_with_budget_compatible(
        _service(sticky, selector),
        time.monotonic() + 10.0,
        affinity_policy=parent,
        request_stage="follow_up",
        preferred_account_id="account-parent",
        preferred_account_is_continuity_owner=True,
    )
    assert sticky.rows[(parent.response_bound_thread_marker_key, StickySessionKind.CODEX_SESSION)] == "account-parent"


@pytest.mark.asyncio
async def test_off_mode_neither_diversifies_nor_records_response_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    child = _policy({"model": "gpt-5.6-sol", "input": "work"})
    assert child.subagent_parent_response_marker_key is not None
    sticky = _StickyRepository(
        {(child.subagent_parent_response_marker_key, StickySessionKind.CODEX_SESSION): "account-parent"}
    )
    calls: list[set[str]] = []

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        calls.append(set(cast(set[str], kwargs.get("exclude_account_ids") or set())))
        return AccountSelection(account=cast(Any, SimpleNamespace(id="account-parent")), error_message=None)

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("off"))
    await proxy_service.ProxyService._select_account_with_budget_compatible(
        _service(sticky, selector),
        time.monotonic() + 10.0,
        affinity_policy=child,
        request_stage="first_turn",
    )
    assert calls == [set()]

    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    rows_before = dict(sticky.rows)
    await proxy_service.ProxyService._select_account_with_budget_compatible(
        _service(sticky, selector),
        time.monotonic() + 10.0,
        affinity_policy=parent,
        request_stage="follow_up",
        preferred_account_id="account-parent",
        preferred_account_is_continuity_owner=True,
    )
    assert sticky.rows == rows_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "expected_excluded"),
    [
        pytest.param({"soft": "account-soft", "marker": "account-bound"}, {"account-bound"}, id="marker-wins"),
        pytest.param({"soft": "account-soft"}, {"account-soft"}, id="soft-fallback"),
    ],
)
async def test_always_mode_avoids_the_response_bound_parent_owner_first(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[str, str],
    expected_excluded: set[str],
) -> None:
    child = _policy({"model": "gpt-5.6-sol", "input": "work"})
    assert child.subagent_parent_selection_key is not None
    assert child.subagent_parent_response_marker_key is not None
    keyed = {
        "soft": (child.subagent_parent_selection_key, StickySessionKind.PROMPT_CACHE),
        "marker": (child.subagent_parent_response_marker_key, StickySessionKind.CODEX_SESSION),
    }
    sticky = _StickyRepository({keyed[name]: account_id for name, account_id in rows.items()})
    calls: list[set[str]] = []

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        calls.append(set(cast(set[str], kwargs.get("exclude_account_ids") or set())))
        return AccountSelection(account=cast(Any, SimpleNamespace(id="account-child")), error_message=None)

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("always"))
    await proxy_service.ProxyService._select_account_with_budget_compatible(
        _service(sticky, selector),
        time.monotonic() + 10.0,
        affinity_policy=child,
        request_stage="first_turn",
    )
    assert calls == [expected_excluded]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_cls", [RuntimeError, asyncio.CancelledError])
async def test_marker_write_failure_releases_stream_lease(
    monkeypatch: pytest.MonkeyPatch,
    error_cls: type[BaseException],
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    lease = SimpleNamespace(lease_id="lease-1")
    released: list[Any] = []

    class _FailingSticky(_StickyRepository):
        async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
            raise error_cls("marker write interrupted")

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        del kwargs
        return AccountSelection(
            account=cast(Any, SimpleNamespace(id="account-parent")),
            error_message=None,
            lease=cast(Any, lease),
        )

    async def release_lease(target_lease: Any) -> None:
        released.append(target_lease)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=_FailingSticky({}))

    svc = cast(
        proxy_service.ProxyService,
        SimpleNamespace(
            _repo_factory=repo_factory,
            _select_account_with_budget=selector,
            _load_balancer=SimpleNamespace(release_account_lease=release_lease),
        ),
    )
    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))

    with pytest.raises(error_cls):
        await proxy_service.ProxyService._select_account_with_budget_compatible(
            svc,
            time.monotonic() + 10.0,
            affinity_policy=parent,
            request_stage="follow_up",
            preferred_account_id="account-parent",
            preferred_account_is_continuity_owner=True,
        )

    assert released == [lease]


@pytest.mark.asyncio
async def test_marker_write_timeout_cancels_stalled_upsert_and_releases_stream_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    lease = SimpleNamespace(lease_id="lease-timeout")
    released: list[Any] = []
    upsert_started = asyncio.Event()
    upsert_cancelled = asyncio.Event()
    never_finishes = asyncio.Event()

    class _StalledSticky(_StickyRepository):
        async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
            del key, account_id, kind
            upsert_started.set()
            try:
                await never_finishes.wait()
            except asyncio.CancelledError:
                upsert_cancelled.set()
                raise

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        del kwargs
        return AccountSelection(
            account=cast(Any, SimpleNamespace(id="account-parent")),
            error_message=None,
            lease=cast(Any, lease),
        )

    async def release_lease(target_lease: Any) -> None:
        released.append(target_lease)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=_StalledSticky({}))

    svc = cast(
        proxy_service.ProxyService,
        SimpleNamespace(
            _repo_factory=repo_factory,
            _select_account_with_budget=selector,
            _load_balancer=SimpleNamespace(release_account_lease=release_lease),
            _clock=clock,
            _scheduler=scheduler,
            _remaining_budget_seconds=lambda deadline: max(0.0, deadline - clock.monotonic()),
        ),
    )
    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))

    task = scheduler.create_task(
        proxy_service.ProxyService._select_account_with_budget_compatible(
            svc,
            clock.monotonic() + 5.0,
            affinity_policy=parent,
            request_stage="follow_up",
            preferred_account_id="account-parent",
            preferred_account_is_continuity_owner=True,
        )
    )
    await scheduler.drain()
    assert upsert_started.is_set()

    await scheduler.advance(5.0)
    assert task.done()
    with pytest.raises(proxy_service.ProxyResponseError) as exc_info:
        await task
    assert exc_info.value.status_code == 502
    assert upsert_cancelled.is_set()
    assert released == [lease]


@pytest.mark.asyncio
async def test_marker_write_exhausted_budget_releases_stream_lease_before_upsert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    lease = SimpleNamespace(lease_id="lease-exhausted")
    released: list[Any] = []
    upsert_called = False

    class _TrackingSticky(_StickyRepository):
        async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
            nonlocal upsert_called
            upsert_called = True
            await super().upsert(key, account_id, kind=kind)

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        del kwargs
        clock.advance(5.0)
        return AccountSelection(
            account=cast(Any, SimpleNamespace(id="account-parent")),
            error_message=None,
            lease=cast(Any, lease),
        )

    async def release_lease(target_lease: Any) -> None:
        released.append(target_lease)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=_TrackingSticky({}))

    svc = cast(
        proxy_service.ProxyService,
        SimpleNamespace(
            _repo_factory=repo_factory,
            _select_account_with_budget=selector,
            _load_balancer=SimpleNamespace(release_account_lease=release_lease),
            _clock=clock,
            _scheduler=scheduler,
            _remaining_budget_seconds=lambda deadline: max(0.0, deadline - clock.monotonic()),
        ),
    )
    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))

    with pytest.raises(proxy_service.ProxyResponseError) as exc_info:
        await proxy_service.ProxyService._select_account_with_budget_compatible(
            svc,
            clock.monotonic() + 5.0,
            affinity_policy=parent,
            request_stage="follow_up",
            preferred_account_id="account-parent",
            preferred_account_is_continuity_owner=True,
        )
    assert exc_info.value.status_code == 502
    assert upsert_called is False
    assert released == [lease]


@pytest.mark.asyncio
async def test_direct_websocket_connect_forwards_subagent_policy_and_retry_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _policy({"model": "gpt-5.6-sol", "input": "work"})
    assert child.subagent_parent_response_marker_key is not None
    sticky = _StickyRepository(
        {(child.subagent_parent_response_marker_key, StickySessionKind.CODEX_SESSION): "account-parent"}
    )
    calls: list[tuple[set[str], bool, str | None]] = []

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        excluded = set(cast(set[str], kwargs.get("exclude_account_ids") or set()))
        reallocate = bool(kwargs.get("reallocate_sticky"))
        sticky_key = cast(str | None, kwargs.get("sticky_key"))
        calls.append((excluded, reallocate, sticky_key))
        return AccountSelection(account=cast(Any, SimpleNamespace(id="account-child")), error_message=None)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=sticky)

    service = proxy_service.ProxyService(cast(Any, repo_factory))
    request_state = proxy_service._WebSocketRequestState(
        request_id="ws_subagent_child",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=0.0,
        request_stage="first_turn",
        affinity_policy=child,
    )
    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))
    monkeypatch.setattr(service, "_select_account_with_budget", selector)

    account = await service._select_websocket_connect_account(
        time.monotonic() + 10.0,
        sticky_key=child.selection_key,
        sticky_kind=child.kind,
        prefer_earlier_reset=False,
        prefer_earlier_reset_window="secondary",
        routing_strategy="usage_weighted",
        model="gpt-5.6-sol",
        request_state=request_state,
        api_key=None,
        client_send_lock=anyio.Lock(),
        websocket=cast(WebSocket, SimpleNamespace()),
        reallocate_sticky=True,
        sticky_max_age_seconds=child.max_age_seconds,
        exclude_account_ids=set(),
        preferred_account_id=None,
    )

    assert account is not None and account.id == "account-child"
    assert calls == [({"account-parent"}, True, child.selection_key)]


@pytest.mark.asyncio
async def test_streaming_retry_records_response_bound_marker_only_for_resolved_previous_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sticky = _StickyRepository({})

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=sticky, request_logs=SimpleNamespace(add_log=AsyncMock()))

    service = proxy_service.ProxyService(cast(Any, repo_factory))
    from app.core.config.settings import get_settings

    settings = SimpleNamespace(
        sticky_threads_enabled=False,
        prefer_earlier_reset_accounts=False,
        prefer_earlier_reset_window="secondary",
        routing_strategy="usage_weighted",
        subagent_account_preference="parent_bound_only",
        openai_cache_affinity_max_age_seconds=300,
        circuit_breaker_enabled=False,
        transient_retry_enabled=True,
        deterministic_failover_enabled=True,
        upstream_max_attempts=2,
        responses_compact_timeout_seconds=30.0,
        stream_idle_timeout_seconds=30.0,
    )
    proxy_settings = get_settings().model_copy(
        update={
            "codex_session_affinity": True,
            "openai_cache_affinity": True,
            "openai_cache_affinity_max_age_seconds": 300,
            "sticky_threads_enabled": False,
            "proxy_request_budget_seconds": 30.0,
            "upstream_stream_transport": "http",
        }
    )
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None

    monkeypatch.setattr(
        proxy_service, "get_settings_cache", lambda: SimpleNamespace(get=AsyncMock(return_value=settings))
    )
    monkeypatch.setattr(proxy_service, "get_settings", lambda: proxy_settings)
    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("parent_bound_only"))
    monkeypatch.setattr(
        service,
        "_resolve_websocket_previous_response_owner",
        AsyncMock(return_value="account-parent"),
    )
    monkeypatch.setattr(
        service,
        "_resolve_file_account_for_responses",
        AsyncMock(return_value=None),
    )
    account = SimpleNamespace(
        id="account-parent",
        email="parent@example.com",
        plan_type="plus",
        chatgpt_account_id="acct-parent",
        access_token_encrypted=b"enc",
        status=proxy_service.AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    monkeypatch.setattr(
        service,
        "_select_account_with_budget",
        AsyncMock(return_value=AccountSelection(account=cast(Any, account), error_message=None)),
    )
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", AsyncMock(return_value=account))
    monkeypatch.setattr(service._encryptor, "decrypt", lambda value: "token")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_done",'
            '"usage":{"input_tokens":1,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_service, "core_stream_responses", fake_stream)
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.6-sol",
            "instructions": "test",
            "input": "continue",
            "previous_response_id": "resp_owner",
            "stream": True,
        }
    )
    headers = {"session-id": "process", "thread-id": "parent"}
    chunks = [chunk async for chunk in service.stream_responses(payload, headers)]
    assert chunks
    assert sticky.rows[(parent.response_bound_thread_marker_key, StickySessionKind.CODEX_SESSION)] == "account-parent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preference_mode", "preferred_account_id", "expected_recorded"),
    [
        pytest.param("parent_bound_only", "account-parent", True, id="parent-bound-records"),
        pytest.param("off", "account-parent", False, id="off-skips-marker"),
        pytest.param("parent_bound_only", "account-other", False, id="non-owner-skips-marker"),
    ],
)
async def test_direct_websocket_connect_records_response_bound_marker_for_continuity_owner(
    monkeypatch: pytest.MonkeyPatch,
    preference_mode: str,
    preferred_account_id: str,
    expected_recorded: bool,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    sticky = _StickyRepository({})
    seen_continuity_flags: list[bool] = []

    async def selector(_deadline: float, **kwargs: object) -> AccountSelection:
        seen_continuity_flags.append(bool(kwargs.get("preferred_account_is_continuity_owner")))
        selected_id = cast(str | None, kwargs.get("preferred_account_id")) or "account-parent"
        return AccountSelection(account=cast(Any, SimpleNamespace(id=selected_id)), error_message=None)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=sticky)

    service = proxy_service.ProxyService(cast(Any, repo_factory))
    request_state = proxy_service._WebSocketRequestState(
        request_id="ws_parent_continuation",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=0.0,
        request_stage="follow_up",
        previous_response_id="resp_owner",
        previous_response_owner_account_id="account-parent",
        preferred_account_id=preferred_account_id,
        affinity_policy=parent,
    )
    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache(preference_mode))
    monkeypatch.setattr(service, "_select_account_with_budget", selector)

    account = await service._select_websocket_connect_account(
        time.monotonic() + 10.0,
        sticky_key=parent.selection_key,
        sticky_kind=parent.kind,
        prefer_earlier_reset=False,
        prefer_earlier_reset_window="secondary",
        routing_strategy="usage_weighted",
        model="gpt-5.6-sol",
        request_state=request_state,
        api_key=None,
        client_send_lock=anyio.Lock(),
        websocket=cast(WebSocket, SimpleNamespace()),
        reallocate_sticky=False,
        sticky_max_age_seconds=parent.max_age_seconds,
        exclude_account_ids=set(),
        preferred_account_id=preferred_account_id,
        require_preferred_account=True,
    )

    assert account is not None and account.id == preferred_account_id
    assert seen_continuity_flags == [preferred_account_id == "account-parent"]
    recorded = sticky.rows.get((parent.response_bound_thread_marker_key, StickySessionKind.CODEX_SESSION))
    assert recorded == ("account-parent" if expected_recorded else None)


@pytest.mark.asyncio
async def test_marker_write_settings_cache_stall_is_bounded_by_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    settings_started = asyncio.Event()
    settings_cancelled = asyncio.Event()
    never_finishes = asyncio.Event()
    upsert_called = False

    class _StalledSettingsCache:
        async def get(self) -> SimpleNamespace:
            settings_started.set()
            try:
                await never_finishes.wait()
            except asyncio.CancelledError:
                settings_cancelled.set()
                raise
            raise AssertionError("unreachable")

    class _TrackingSticky(_StickyRepository):
        async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
            nonlocal upsert_called
            upsert_called = True
            await super().upsert(key, account_id, kind=kind)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=_TrackingSticky({}))

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _StalledSettingsCache())

    task = scheduler.create_task(
        subagent_preference.record_response_bound_thread_marker(
            deadline=clock.monotonic() + 5.0,
            repo_factory=cast(Any, repo_factory),
            affinity_policy=parent,
            account_id="account-parent",
            is_continuity_owner=True,
            scheduler=scheduler,
            clock=clock,
        )
    )
    await scheduler.drain()
    assert settings_started.is_set()

    await scheduler.advance(5.0)
    assert task.done()
    with pytest.raises(proxy_service.ProxyResponseError) as exc_info:
        await task
    assert exc_info.value.status_code == 502
    assert settings_cancelled.is_set()
    assert upsert_called is False


@pytest.mark.asyncio
async def test_marker_write_settings_delay_shares_deadline_with_upsert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    assert parent.response_bound_thread_marker_key is not None
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    upsert_started = asyncio.Event()
    upsert_cancelled = asyncio.Event()
    never_finishes = asyncio.Event()

    class _SlowSettingsCache:
        async def get(self) -> SimpleNamespace:
            await scheduler.sleep(3.0)
            return SimpleNamespace(subagent_account_preference="parent_bound_only")

    class _StalledSticky(_StickyRepository):
        async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
            del key, account_id, kind
            upsert_started.set()
            try:
                await never_finishes.wait()
            except asyncio.CancelledError:
                upsert_cancelled.set()
                raise

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=_StalledSticky({}))

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SlowSettingsCache())

    task = scheduler.create_task(
        subagent_preference.record_response_bound_thread_marker(
            deadline=clock.monotonic() + 5.0,
            repo_factory=cast(Any, repo_factory),
            affinity_policy=parent,
            account_id="account-parent",
            is_continuity_owner=True,
            scheduler=scheduler,
            clock=clock,
        )
    )
    await scheduler.drain()
    assert not upsert_started.is_set()

    await scheduler.advance(3.0)
    assert upsert_started.is_set()
    assert not task.done()

    await scheduler.advance(2.0)
    assert task.done()
    with pytest.raises(proxy_service.ProxyResponseError) as exc_info:
        await task
    assert exc_info.value.status_code == 502
    assert upsert_cancelled.is_set()


@pytest.mark.asyncio
async def test_marker_write_exhausted_budget_skips_settings_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    clock = VirtualClock(monotonic_value=105.0)
    scheduler = VirtualScheduler(clock)
    settings_called = False
    upsert_called = False

    class _TrackingSettingsCache:
        async def get(self) -> SimpleNamespace:
            nonlocal settings_called
            settings_called = True
            return SimpleNamespace(subagent_account_preference="parent_bound_only")

    class _TrackingSticky(_StickyRepository):
        async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> None:
            nonlocal upsert_called
            upsert_called = True
            await super().upsert(key, account_id, kind=kind)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace(sticky_sessions=_TrackingSticky({}))

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _TrackingSettingsCache())

    with pytest.raises(proxy_service.ProxyResponseError) as exc_info:
        await subagent_preference.record_response_bound_thread_marker(
            deadline=105.0,
            repo_factory=cast(Any, repo_factory),
            affinity_policy=parent,
            account_id="account-parent",
            is_continuity_owner=True,
            scheduler=scheduler,
            clock=clock,
        )
    assert exc_info.value.status_code == 502
    assert settings_called is False
    assert upsert_called is False


@pytest.mark.asyncio
async def test_marker_write_unspecified_mode_off_skips_upsert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _policy(
        {"model": "gpt-5.6-sol", "input": "continue", "previous_response_id": "resp_owner"},
        thread_id="parent",
    )
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    repo_opened = False

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[SimpleNamespace]:
        nonlocal repo_opened
        repo_opened = True
        yield SimpleNamespace(sticky_sessions=_StickyRepository({}))

    monkeypatch.setattr(subagent_preference, "get_settings_cache", lambda: _SettingsCache("off"))

    recorded = await subagent_preference.record_response_bound_thread_marker(
        deadline=clock.monotonic() + 5.0,
        repo_factory=cast(Any, repo_factory),
        affinity_policy=parent,
        account_id="account-parent",
        is_continuity_owner=True,
        scheduler=scheduler,
        clock=clock,
    )
    assert recorded is False
    assert repo_opened is False
