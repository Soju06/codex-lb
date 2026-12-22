from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.core.clients.proxy import UpstreamProxyRouteTrace, _build_upstream_headers
from app.core.openai.models import ResponseUsage
from app.core.upstream_proxy import ResolvedProxyEndpoint, ResolvedUpstreamRoute, UpstreamProxyRouteError
from app.core.usage.types import UsageWindowRow
from app.core.utils.time import utcnow
from app.db.models import Account, AccountLimitWarmup, AccountStatus, DashboardSettings, UsageHistory
from app.modules.limit_warmup import service as limit_warmup_service
from app.modules.limit_warmup.service import LimitWarmupSendResult, LimitWarmupService, StreamingLimitWarmupSender
from app.modules.usage.repository import AccountUsageLimitSnapshot

pytestmark = pytest.mark.unit


def _account(
    account_id: str = "acc_1",
    *,
    enabled: bool = True,
    status: AccountStatus = AccountStatus.ACTIVE,
    usage_limit_enabled: bool = False,
    usage_limit_percent: float | None = None,
) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id="chatgpt_1",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=utcnow(),
        status=status,
        deactivation_reason=None,
        limit_warmup_enabled=enabled,
        usage_limit_enabled=usage_limit_enabled,
        usage_limit_percent=usage_limit_percent,
    )


def _usage(
    account_id: str,
    *,
    used_percent: float,
    reset_at: int,
    window: str = "primary",
    recorded_at: datetime | None = None,
) -> UsageHistory:
    window_minutes = {"primary": 300, "secondary": 10_080, "monthly": 43_200}[window]
    if recorded_at is None:
        recorded_at = (
            datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=reset_at - window_minutes * 60)
        ).replace(tzinfo=None)
    return UsageHistory(
        account_id=account_id,
        used_percent=used_percent,
        reset_at=reset_at,
        window=window,
        window_minutes=window_minutes,
        recorded_at=recorded_at,
    )


def _settings(**overrides: object) -> DashboardSettings:
    values: dict[str, object] = {
        "id": 1,
        "limit_warmup_enabled": True,
        "limit_warmup_windows": "primary",
        "limit_warmup_model": "gpt-5.1-codex-mini",
        "limit_warmup_prompt": "Say OK.",
        "limit_warmup_cooldown_seconds": 3600,
        "limit_warmup_exhausted_threshold_percent": 0.0,
        "limit_warmup_idle_threshold_percent": 1.0,
        "limit_warmup_min_available_percent": 100.0,
        "limit_warmup_staggered_idle_enabled": False,
    }
    values.update(overrides)
    return DashboardSettings(**values)


async def _run_after_usage_refresh(service: LimitWarmupService, **kwargs: Any) -> None:
    # Planning tests without a usage policy have no long-window policy observations.
    kwargs.setdefault("usage_limit_secondary", {})
    kwargs.setdefault("usage_limit_monthly", {})
    await service.run_after_usage_refresh(**kwargs)


class FakeWarmupRepo:
    def __init__(self) -> None:
        self.rows: list[AccountLimitWarmup] = []
        self.next_id = 1
        self.latest_requests: list[list[str]] = []

    async def latest_by_account(self, account_ids: list[str]) -> dict[str, AccountLimitWarmup]:
        self.latest_requests.append(list(account_ids))
        result: dict[str, AccountLimitWarmup] = {}
        for row in self.rows:
            if row.account_id in account_ids:
                current = result.get(row.account_id)
                if current is None or row.attempted_at > current.attempted_at:
                    result[row.account_id] = row
        return result

    async def try_create_attempt(
        self,
        *,
        account_id: str,
        window: str,
        reset_at: int,
        model: str,
        attempted_at,
        status: str = "pending",
        reset_at_tolerance_seconds: int = 0,
        require_no_prior_attempt: bool = False,
    ) -> AccountLimitWarmup | None:
        if require_no_prior_attempt and any(row.account_id == account_id for row in self.rows):
            return None
        if any(
            row.account_id == account_id
            and row.window == window
            and abs(row.reset_at - reset_at) <= reset_at_tolerance_seconds
            for row in self.rows
        ):
            return None
        row = AccountLimitWarmup(
            id=self.next_id,
            account_id=account_id,
            window=window,
            reset_at=reset_at,
            status=status,
            model=model,
            attempted_at=attempted_at,
        )
        self.next_id += 1
        self.rows.append(row)
        return row

    async def complete_attempt(
        self,
        attempt_id: int,
        *,
        status: str,
        completed_at,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AccountLimitWarmup | None:
        row = next((item for item in self.rows if item.id == attempt_id), None)
        if row is None:
            return None
        row.status = status
        row.completed_at = completed_at
        row.error_code = error_code
        row.error_message = error_message
        return row


class LosingInitialClaimWarmupRepo(FakeWarmupRepo):
    async def try_create_attempt(self, **kwargs: Any) -> AccountLimitWarmup | None:
        if kwargs.get("require_no_prior_attempt"):
            return None
        return await super().try_create_attempt(**kwargs)


class FailingCompletionWarmupRepo(FakeWarmupRepo):
    def __init__(self, *, fail_attempt_id: int) -> None:
        super().__init__()
        self.fail_attempt_id = fail_attempt_id
        self.failed_once = False

    async def complete_attempt(
        self,
        attempt_id: int,
        *,
        status: str,
        completed_at,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AccountLimitWarmup | None:
        if attempt_id == self.fail_attempt_id and not self.failed_once:
            self.failed_once = True
            raise RuntimeError("completion failed")
        return await super().complete_attempt(
            attempt_id,
            status=status,
            completed_at=completed_at,
            error_code=error_code,
            error_message=error_message,
        )


class FakeRequestLogsRepo:
    def __init__(self) -> None:
        self.logs: list[dict[str, object]] = []

    async def add_log(
        self,
        account_id: str | None,
        request_id: str,
        model: str,
        input_tokens: int | None,
        output_tokens: int | None,
        latency_ms: int | None,
        status: str,
        error_code: str | None,
        latency_first_token_ms: int | None = None,
        error_message: str | None = None,
        requested_at: datetime | None = None,
        cached_input_tokens: int | None = None,
        cache_write_input_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        requested_service_tier: str | None = None,
        actual_service_tier: str | None = None,
        transport: str | None = None,
        upstream_transport: str | None = None,
        api_key_id: str | None = None,
        session_id: str | None = None,
        plan_type: str | None = None,
        source: str | None = None,
        useragent: str | None = None,
        useragent_group: str | None = None,
        client_ip: str | None = None,
        failure_phase: str | None = None,
        failure_detail: str | None = None,
        failure_exception_type: str | None = None,
        upstream_status_code: int | None = None,
        upstream_error_code: str | None = None,
        bridge_stage: str | None = None,
        request_kind: str = "normal",
        upstream_proxy_route_mode: str | None = None,
        upstream_proxy_pool_id: str | None = None,
        upstream_proxy_endpoint_id: str | None = None,
        upstream_proxy_fallback_used: bool | None = None,
        upstream_proxy_fail_closed_reason: str | None = None,
    ) -> None:
        self.logs.append(
            {
                "account_id": account_id,
                "request_id": request_id,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "latency_ms": latency_ms,
                "status": status,
                "error_code": error_code,
                "latency_first_token_ms": latency_first_token_ms,
                "error_message": error_message,
                "requested_at": requested_at,
                "cached_input_tokens": cached_input_tokens,
                "cache_write_input_tokens": cache_write_input_tokens,
                "reasoning_tokens": reasoning_tokens,
                "reasoning_effort": reasoning_effort,
                "service_tier": service_tier,
                "requested_service_tier": requested_service_tier,
                "actual_service_tier": actual_service_tier,
                "transport": transport,
                "api_key_id": api_key_id,
                "session_id": session_id,
                "plan_type": plan_type,
                "source": source,
                "useragent": useragent,
                "useragent_group": useragent_group,
                "client_ip": client_ip,
                "failure_phase": failure_phase,
                "failure_detail": failure_detail,
                "failure_exception_type": failure_exception_type,
                "upstream_status_code": upstream_status_code,
                "upstream_error_code": upstream_error_code,
                "bridge_stage": bridge_stage,
                "request_kind": request_kind,
                "upstream_proxy_route_mode": upstream_proxy_route_mode,
                "upstream_proxy_pool_id": upstream_proxy_pool_id,
                "upstream_proxy_endpoint_id": upstream_proxy_endpoint_id,
                "upstream_proxy_fallback_used": upstream_proxy_fallback_used,
                "upstream_proxy_fail_closed_reason": upstream_proxy_fail_closed_reason,
            }
        )


@pytest.mark.asyncio
async def test_fake_request_logs_repo_accepts_request_log_metadata_fields() -> None:
    repo = FakeRequestLogsRepo()

    await repo.add_log(
        account_id=None,
        request_id="req_limit_warmup_contract",
        model="gpt-5.1",
        input_tokens=1,
        output_tokens=2,
        latency_ms=3,
        status="success",
        error_code=None,
        useragent="codex_cli_rs/0.179.0",
        useragent_group="internal",
        client_ip="203.0.113.9",
    )

    assert repo.logs == [
        {
            "account_id": None,
            "request_id": "req_limit_warmup_contract",
            "model": "gpt-5.1",
            "input_tokens": 1,
            "output_tokens": 2,
            "latency_ms": 3,
            "status": "success",
            "error_code": None,
            "latency_first_token_ms": None,
            "error_message": None,
            "requested_at": None,
            "cached_input_tokens": None,
            "cache_write_input_tokens": None,
            "reasoning_tokens": None,
            "reasoning_effort": None,
            "service_tier": None,
            "requested_service_tier": None,
            "actual_service_tier": None,
            "transport": None,
            "api_key_id": None,
            "session_id": None,
            "plan_type": None,
            "source": None,
            "useragent": "codex_cli_rs/0.179.0",
            "useragent_group": "internal",
            "client_ip": "203.0.113.9",
            "failure_phase": None,
            "failure_detail": None,
            "failure_exception_type": None,
            "upstream_status_code": None,
            "upstream_error_code": None,
            "bridge_stage": None,
            "request_kind": "normal",
            "upstream_proxy_route_mode": None,
            "upstream_proxy_pool_id": None,
            "upstream_proxy_endpoint_id": None,
            "upstream_proxy_fallback_used": None,
            "upstream_proxy_fail_closed_reason": None,
        }
    ]


class FakeSender:
    def __init__(self, *, success: bool = True, error_code: str | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.prompts: list[str] = []
        self.success = success
        self.error_code = error_code

    async def send(self, account: Account, *, model: str, prompt: str) -> LimitWarmupSendResult:
        self.calls.append((account.id, model))
        self.prompts.append(prompt)
        return LimitWarmupSendResult(
            request_id=f"warmup-{len(self.calls)}",
            success=self.success,
            latency_ms=12,
            error_code=self.error_code,
            error_message="failed" if self.error_code else None,
        )


class TrackingSender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.active = 0
        self.max_active = 0
        self.release = asyncio.Event()

    async def send(self, account: Account, *, model: str, prompt: str) -> LimitWarmupSendResult:
        self.calls.append((account.id, model))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.max_active >= 4:
            self.release.set()
        await self.release.wait()
        await asyncio.sleep(0)
        self.active -= 1
        return LimitWarmupSendResult(
            request_id=f"warmup-{len(self.calls)}",
            success=True,
            latency_ms=12,
        )


class BlockingSecondSender:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.block = asyncio.Event()

    async def send(self, account: Account, *, model: str, prompt: str) -> LimitWarmupSendResult:
        self.calls.append(account.id)
        if account.id == "acc_2":
            await self.block.wait()
        return LimitWarmupSendResult(
            request_id=f"warmup-{account.id}",
            success=True,
            latency_ms=12,
        )


class CoordinatedSender:
    def __init__(self, expected: int) -> None:
        self.expected = expected
        self.started = 0
        self.release = asyncio.Event()

    async def send(self, account: Account, *, model: str, prompt: str) -> LimitWarmupSendResult:
        self.started += 1
        if self.started >= self.expected:
            self.release.set()
        await self.release.wait()
        return LimitWarmupSendResult(
            request_id=f"warmup-{account.id}",
            success=True,
            latency_ms=12,
        )


class _WarmupAccountsRepo:
    def __init__(self, session: object | None = None, *, account: Account | None = None) -> None:
        self.session = session or object()
        self.account = account
        self.fresh_reads = 0

    async def get_by_id_fresh(self, account_id: str) -> Account | None:
        self.fresh_reads += 1
        if self.account is None or self.account.id != account_id:
            return None
        return self.account


class _WarmupAccountsRepoContext:
    def __init__(self, repo: _WarmupAccountsRepo) -> None:
        self.repo = repo

    async def __aenter__(self) -> _WarmupAccountsRepo:
        return self.repo

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


def _install_usage_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    account: Account,
    *,
    snapshot: AccountUsageLimitSnapshot | None = None,
) -> SimpleNamespace:
    usage_repo = SimpleNamespace(
        account_usage_limit_snapshot=AsyncMock(
            return_value=snapshot
            or AccountUsageLimitSnapshot(
                status=account.status,
                enabled=bool(account.usage_limit_enabled),
                limit_percent=account.usage_limit_percent,
                plan_type=account.plan_type,
                primary=None,
                secondary=None,
                monthly=None,
            )
        )
    )
    monkeypatch.setattr(limit_warmup_service, "UsageRepository", lambda _session: usage_repo)
    return usage_repo


@pytest.mark.asyncio
async def test_streaming_limit_warmup_sender_passes_resolved_route(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _account()
    route = ResolvedUpstreamRoute(
        mode="account_bound",
        pool_id="pool_1",
        endpoint=ResolvedProxyEndpoint("ep_1", "http", "proxy.test", 8080),
    )
    calls: dict[str, Any] = {}
    sender = StreamingLimitWarmupSender(cast(Any, _WarmupAccountsRepo(account=account)))

    async def ensure_fresh(target: Account) -> Account:
        return target

    async def resolve_route(*args: object, **kwargs: object) -> ResolvedUpstreamRoute:
        calls["resolve_kwargs"] = kwargs
        return route

    async def stream(_payload: object, headers: dict[str, str], *_args: object, **kwargs: object):
        calls["headers"] = headers
        calls["stream_kwargs"] = kwargs
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(sender, "_ensure_fresh", ensure_fresh)
    monkeypatch.setattr(sender._encryptor, "decrypt", lambda value: "access")
    monkeypatch.setattr(limit_warmup_service, "resolve_upstream_route", resolve_route)
    monkeypatch.setattr(limit_warmup_service, "stream_responses", stream)
    _install_usage_snapshot(monkeypatch, account)

    result = await sender.send(account, model="gpt-5.2", prompt="Say OK.")

    assert result.success is True
    assert calls["resolve_kwargs"]["account_id"] == account.id
    assert calls["resolve_kwargs"]["operation"] == "limit_warmup"
    assert calls["stream_kwargs"]["route"] is route
    assert calls["stream_kwargs"]["route_trace"].endpoint_id is None
    assert UUID(result.request_id).version == 4
    assert calls["headers"] == {"x-request-id": result.request_id}


def test_warmup_inbound_shape_gets_canonical_codex_fingerprint() -> None:
    headers = _build_upstream_headers(
        {"x-request-id": "11111111-1111-4111-8111-111111111111"},
        "access",
        None,
    )

    assert headers["User-Agent"].startswith("codex_cli_rs/")
    assert headers["originator"] == "codex_cli_rs"
    assert "x-codex-lb-limit-warmup" not in {key.lower() for key in headers}


@pytest.mark.asyncio
async def test_streaming_limit_warmup_sender_rejects_ineligible_account_before_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = _account(status=AccountStatus.RATE_LIMITED)
    current = _account(status=AccountStatus.RATE_LIMITED)
    repo = _WarmupAccountsRepo(account=current)
    sender = StreamingLimitWarmupSender(cast(Any, repo))

    async def ensure_fresh(_account: Account) -> Account:
        raise AssertionError("OAuth refresh must not run for an ineligible account")

    monkeypatch.setattr(sender._auth_manager, "ensure_fresh", ensure_fresh)

    result = await sender.send(selected, model="gpt-5.2", prompt="Say OK.")

    assert result.error_code == "account_not_active"
    assert repo.fresh_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected_status", "current_status", "current_enabled"),
    [
        (AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED, True),
        (AccountStatus.ACTIVE, AccountStatus.PAUSED, True),
        (AccountStatus.ACTIVE, AccountStatus.ACTIVE, False),
    ],
)
async def test_streaming_limit_warmup_sender_rechecks_account_after_auth(
    monkeypatch: pytest.MonkeyPatch,
    selected_status: AccountStatus,
    current_status: AccountStatus,
    current_enabled: bool,
) -> None:
    selected = _account(status=selected_status)
    repo = _WarmupAccountsRepo(account=selected)
    sender = StreamingLimitWarmupSender(cast(Any, repo))
    stream_calls = 0

    async def ensure_fresh(target: Account) -> Account:
        repo.account = _account(status=current_status, enabled=current_enabled)
        return target

    async def resolve_route(_account: Account) -> None:
        return None

    async def stream(*_args: object, **_kwargs: object):
        nonlocal stream_calls
        stream_calls += 1
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(sender._auth_manager, "ensure_fresh", ensure_fresh)
    monkeypatch.setattr(sender, "_resolve_upstream_route", resolve_route)
    monkeypatch.setattr(sender._encryptor, "decrypt", lambda value: "access")
    monkeypatch.setattr(limit_warmup_service, "stream_responses", stream)

    result = await sender.send(selected, model="gpt-5.2", prompt="Say OK.")

    assert result.error_code == "account_not_active"
    assert repo.fresh_reads == 2
    assert stream_calls == 0


@pytest.mark.asyncio
async def test_streaming_limit_warmup_sender_rechecks_usage_limit_before_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = utcnow()
    reset_at = int(now.replace(tzinfo=timezone.utc).timestamp()) + 3600
    # The loaded row has no policy; only the fresh snapshot reaches the limit.
    account = _account()
    repo = _WarmupAccountsRepo(account=account)
    sender = StreamingLimitWarmupSender(cast(Any, repo))

    async def ensure_fresh(target: Account) -> Account:
        return target

    async def resolve_route(_account: Account) -> None:
        return None

    async def stream(*_args: object, **_kwargs: object):
        raise AssertionError("stream_responses must not run for a usage-limited account")
        yield ""

    monkeypatch.setattr(sender._auth_manager, "ensure_fresh", ensure_fresh)
    monkeypatch.setattr(sender, "_resolve_upstream_route", resolve_route)
    usage_repo = _install_usage_snapshot(
        monkeypatch,
        account,
        snapshot=AccountUsageLimitSnapshot(
            status=AccountStatus.ACTIVE,
            enabled=True,
            limit_percent=50.0,
            plan_type="plus",
            primary=UsageWindowRow(
                account_id=account.id, used_percent=10.0, reset_at=reset_at, window_minutes=300, recorded_at=now
            ),
            secondary=UsageWindowRow(
                account_id=account.id, used_percent=75.0, reset_at=reset_at, window_minutes=10_080, recorded_at=now
            ),
            monthly=None,
        ),
    )
    monkeypatch.setattr(limit_warmup_service, "stream_responses", stream)

    result = await sender.send(account, model="gpt-5.2", prompt="Say OK.")

    assert result.error_code == "account_usage_limit_reached"
    assert repo.fresh_reads == 3
    usage_repo.account_usage_limit_snapshot.assert_awaited_once_with(account.id)


@pytest.mark.asyncio
async def test_streaming_limit_warmup_sender_resolves_route_with_owned_repo_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account()
    primary_session = object()
    owned_session = object()
    route = ResolvedUpstreamRoute(
        mode="account_bound",
        pool_id="pool_1",
        endpoint=ResolvedProxyEndpoint("ep_1", "http", "proxy.test", 8080),
    )
    calls: dict[str, Any] = {"factory": 0}

    def repo_factory() -> _WarmupAccountsRepoContext:
        calls["factory"] += 1
        return _WarmupAccountsRepoContext(_WarmupAccountsRepo(owned_session, account=account))

    sender = StreamingLimitWarmupSender(
        cast(Any, _WarmupAccountsRepo(primary_session)),
        accounts_repo_factory=cast(Any, repo_factory),
    )

    async def ensure_fresh(target: Account) -> Account:
        return target

    async def resolve_route(session: object, *args: object, **kwargs: object) -> ResolvedUpstreamRoute:
        calls["route_session"] = session
        return route

    async def stream(*args: object, **kwargs: object):
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(sender, "_ensure_fresh", ensure_fresh)
    monkeypatch.setattr(sender._encryptor, "decrypt", lambda value: "access")
    monkeypatch.setattr(limit_warmup_service, "resolve_upstream_route", resolve_route)
    monkeypatch.setattr(limit_warmup_service, "stream_responses", stream)
    _install_usage_snapshot(monkeypatch, account)

    result = await sender.send(account, model="gpt-5.2", prompt="Say OK.")

    assert result.success is True
    assert calls["factory"] == 2
    assert calls["route_session"] is owned_session
    assert calls["route_session"] is not primary_session


@pytest.mark.asyncio
async def test_streaming_limit_warmup_sender_returns_route_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account()
    route = ResolvedUpstreamRoute(
        mode="account_bound",
        pool_id="pool_1",
        endpoint=ResolvedProxyEndpoint("ep_1", "http", "proxy.test", 8080),
    )
    sender = StreamingLimitWarmupSender(cast(Any, _WarmupAccountsRepo(account=account)))

    async def ensure_fresh(target: Account) -> Account:
        return target

    async def resolve_route(*args: object, **kwargs: object) -> ResolvedUpstreamRoute:
        return route

    async def stream(*args: object, **kwargs: object):
        route_trace = cast(UpstreamProxyRouteTrace, kwargs["route_trace"])
        route_trace.record(route=route, fallback_used=True)
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(sender, "_ensure_fresh", ensure_fresh)
    monkeypatch.setattr(sender._encryptor, "decrypt", lambda value: "access")
    monkeypatch.setattr(limit_warmup_service, "resolve_upstream_route", resolve_route)
    monkeypatch.setattr(limit_warmup_service, "stream_responses", stream)
    _install_usage_snapshot(monkeypatch, account)

    result = await sender.send(account, model="gpt-5.2", prompt="Say OK.")

    assert result.success is True
    assert result.upstream_proxy_route_mode == "account_bound"
    assert result.upstream_proxy_pool_id == "pool_1"
    assert result.upstream_proxy_endpoint_id == "ep_1"
    assert result.upstream_proxy_fallback_used is True


@pytest.mark.asyncio
async def test_streaming_limit_warmup_sender_fails_closed_when_route_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account()
    sender = StreamingLimitWarmupSender(cast(Any, _WarmupAccountsRepo()))

    async def ensure_fresh(target: Account) -> Account:
        return target

    async def resolve_route(*args: object, **kwargs: object) -> ResolvedUpstreamRoute:
        raise UpstreamProxyRouteError("default_pool_unconfigured", account_id=account.id)

    async def stream(*args: object, **kwargs: object):
        raise AssertionError("stream_responses must not run when route resolution fails")
        yield ""

    monkeypatch.setattr(sender, "_ensure_fresh", ensure_fresh)
    monkeypatch.setattr(sender._encryptor, "decrypt", lambda value: "access")
    monkeypatch.setattr(limit_warmup_service, "resolve_upstream_route", resolve_route)
    monkeypatch.setattr(limit_warmup_service, "stream_responses", stream)

    result = await sender.send(account, model="gpt-5.2", prompt="Say OK.")

    assert result.success is False
    assert result.error_code == "upstream_proxy_unavailable"
    assert "default_pool_unconfigured" in (result.error_message or "")
    assert result.upstream_proxy_fail_closed_reason == "default_pool_unconfigured"


@pytest.mark.parametrize(
    ("configured", "choices", "expected"),
    [
        ("Say OK.", (), "Say OK."),
        # Legacy literal prompts stay verbatim, including separators, line breaks, and leading whitespace.
        ("Say OK.|Reply OK.", (), "Say OK.|Reply OK."),
        ("Say OK.\nReply OK.", (), "Say OK.\nReply OK."),
        ("  choices:Say OK.|Reply OK.", (), "  choices:Say OK.|Reply OK."),
        ("choices:Say OK.", ("Say OK.",), "Say OK."),
        ("choices:  Say OK.  ", ("Say OK.",), "Say OK."),
        ("choices:Say OK.|Reply OK.| Respond OK. ", ("Say OK.", "Reply OK.", "Respond OK."), "Respond OK."),
        ("choices:Say OK.\nReply OK.\n\n", ("Say OK.", "Reply OK."), "Reply OK."),
        ("choices: | \n ", ("Say OK.",), "Say OK."),
        ("choices:", ("Say OK.",), "Say OK."),
    ],
)
def test_select_warmup_prompt_parses_and_chooses(
    configured: str,
    choices: tuple[str, ...],
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drawn: list[list[str]] = []

    def choose(options: list[str]) -> str:
        drawn.append(options)
        return options[-1]

    monkeypatch.setattr(limit_warmup_service.random, "choice", choose)

    assert limit_warmup_service._select_warmup_prompt(configured) == expected
    assert drawn == ([list(choices)] if len(choices) > 1 else [])
    if not choices:
        assert limit_warmup_service._select_warmup_prompt(configured) == configured


@pytest.mark.asyncio
async def test_reset_confirmed_warmup_uses_configured_prompt_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    monkeypatch.setattr(limit_warmup_service.random, "choice", lambda options: options[-1])

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_prompt="choices:Say OK.|Reply OK."),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.prompts == ["Reply OK."]


@pytest.mark.asyncio
async def test_reset_confirmed_candidate_sends_one_warmup() -> None:
    repo = FakeWarmupRepo()
    logs = FakeRequestLogsRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, logs, sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )
    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1
    assert repo.rows[0].status == "succeeded"
    assert logs.logs[0]["source"] == "limit_warmup"
    assert logs.logs[0]["request_kind"] == "warmup"


@pytest.mark.asyncio
async def test_usage_limit_blocks_reset_confirmed_warmup_planning() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    previous_reset_at = now_epoch - 60
    current_reset_at = now_epoch + 300 * 60
    account = _account(usage_limit_enabled=True, usage_limit_percent=50.0)
    secondary_row = _usage(
        account.id,
        used_percent=75.0,
        reset_at=now_epoch + 7 * 24 * 3600,
        window="secondary",
        recorded_at=now,
    )

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={
            account.id: _usage(
                account.id,
                used_percent=100.0,
                reset_at=previous_reset_at,
                recorded_at=now - timedelta(seconds=120),
            )
        },
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0.0,
                reset_at=current_reset_at,
                recorded_at=now,
            )
        },
        after_secondary={account.id: secondary_row},
        usage_limit_secondary={account.id: secondary_row},
        usage_limit_monthly={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_reset_warms_after_pre_reset_99_percent_usage() -> None:
    repo = FakeWarmupRepo()
    logs = FakeRequestLogsRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, logs, sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_exhausted_threshold_percent=99.0),
        before_primary={account.id: _usage(account.id, used_percent=99.0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1
    assert repo.rows[0].status == "succeeded"


@pytest.mark.asyncio
async def test_zero_threshold_warms_regardless_of_pre_reset_usage() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_exhausted_threshold_percent=0.0),
        before_primary={account.id: _usage(account.id, used_percent=15.0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 2000, "succeeded")]


@pytest.mark.asyncio
async def test_reset_respects_configured_pre_reset_usage_threshold() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(limit_warmup_exhausted_threshold_percent=50.0),
        before_primary={account.id: _usage(account.id, used_percent=15.0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_reset_accepts_usage_at_configured_threshold() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(limit_warmup_exhausted_threshold_percent=50.0),
        before_primary={account.id: _usage(account.id, used_percent=50.0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 2000, "succeeded")]


@pytest.mark.asyncio
async def test_positive_threshold_skips_below_threshold_free_reset_without_prior_attempt() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    before_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) - 60
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60

    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_exhausted_threshold_percent=50.0,
        ),
        before_primary={},
        before_secondary={
            account.id: _usage(
                account.id,
                used_percent=15.0,
                reset_at=before_reset_at,
                window="monthly",
                recorded_at=refresh_started_at - timedelta(minutes=5),
            )
        },
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0.0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_used_percent", [None, 0.0], ids=["no-prior-sample", "zero-prior-sample"])
async def test_initial_free_quota_warms_unused_account_under_positive_threshold(
    prior_used_percent: float | None,
) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60
    before_secondary = (
        {}
        if prior_used_percent is None
        else {
            account.id: _usage(
                account.id,
                used_percent=prior_used_percent,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at - timedelta(minutes=1),
            )
        }
    )

    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_exhausted_threshold_percent=50.0,
        ),
        before_primary={},
        before_secondary=before_secondary,
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0.0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("monthly", monthly_reset_at, "succeeded")]


@pytest.mark.asyncio
async def test_early_reset_reanchor_uses_sampling_interval() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    before_recorded_at = datetime.fromtimestamp(900, tz=timezone.utc).replace(tzinfo=None)
    observed_at = datetime.fromtimestamp(1201, tz=timezone.utc).replace(tzinfo=None)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={
            account.id: _usage(
                account.id,
                used_percent=23.0,
                reset_at=10_000,
                recorded_at=before_recorded_at,
            )
        },
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=19_000,
                recorded_at=observed_at,
            )
        },
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 19_000, "succeeded")]


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary,expected", [(999, False), (1015, True), (1028, True), (1031, False)])
async def test_warmup_covers_both_request_intervals(boundary: int, expected: bool) -> None:
    def at(epoch: int) -> datetime:
        return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)

    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    before = _usage(account.id, used_percent=100, reset_at=boundary, recorded_at=at(1000))
    before.response_received_at = at(1020)
    after = _usage(account.id, used_percent=0, reset_at=boundary + 18_000, recorded_at=at(1025))
    after.response_received_at = at(1030)
    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: before},
        before_secondary={},
        after_primary={account.id: after},
        after_secondary={},
    )
    assert len(sender.calls) == int(expected)
    assert len(repo.rows) == int(expected)


@pytest.mark.asyncio
async def test_full_window_reset_warms_when_usage_was_already_zero() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=19_000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 19_000, "succeeded")]


@pytest.mark.asyncio
async def test_sliding_reset_at_without_quota_recovery_does_not_warm() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=1120)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_future_full_window_slide_without_quota_recovery_does_not_warm() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    observed_at = datetime.fromtimestamp(0, tz=timezone.utc).replace(tzinfo=None)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=1000)},
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=19_000,
                recorded_at=observed_at,
            )
        },
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_stale_past_boundary_update_without_quota_recovery_does_not_warm() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    before_recorded_at = datetime.fromtimestamp(2000, tz=timezone.utc).replace(tzinfo=None)
    observed_at = datetime.fromtimestamp(2100, tz=timezone.utc).replace(tzinfo=None)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=1000,
                recorded_at=before_recorded_at,
            )
        },
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=2200,
                recorded_at=observed_at,
            )
        },
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_warmup_request_log_persists_route_metadata() -> None:
    repo = FakeWarmupRepo()
    logs = FakeRequestLogsRepo()

    class RouteMetadataSender:
        async def send(
            self,
            account: Account,
            *,
            model: str,
            prompt: str,
        ) -> LimitWarmupSendResult:
            del account, model, prompt
            return LimitWarmupSendResult(
                request_id="warmup-route",
                success=True,
                latency_ms=12,
                upstream_proxy_route_mode="account_bound",
                upstream_proxy_pool_id="pool_1",
                upstream_proxy_endpoint_id="ep_1",
                upstream_proxy_fallback_used=True,
            )

    service = LimitWarmupService(repo, logs, sender=RouteMetadataSender())
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert logs.logs[0]["upstream_proxy_route_mode"] == "account_bound"
    assert logs.logs[0]["upstream_proxy_pool_id"] == "pool_1"
    assert logs.logs[0]["upstream_proxy_endpoint_id"] == "ep_1"
    assert logs.logs[0]["upstream_proxy_fallback_used"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("write_tokens", [37_000, None])
async def test_warmup_request_log_preserves_cache_write_usage(write_tokens: int | None) -> None:
    logs = FakeRequestLogsRepo()
    service = LimitWarmupService(FakeWarmupRepo(), logs, sender=FakeSender())
    await service._record_request_log(
        account=_account(),
        model="gpt-6-astra",
        result=LimitWarmupSendResult(
            request_id="warmup-writes",
            success=True,
            latency_ms=12,
            usage=ResponseUsage.model_validate(
                {
                    "input_tokens": 100_000,
                    "output_tokens": 0,
                    "input_tokens_details": {"cached_tokens": 20_000, "cache_write_tokens": write_tokens},
                }
            ),
        ),
    )
    assert logs.logs[0]["cache_write_input_tokens"] == write_tokens


@pytest.mark.asyncio
async def test_warmup_sends_use_bounded_concurrency() -> None:
    repo = FakeWarmupRepo()
    logs = FakeRequestLogsRepo()
    sender = TrackingSender()
    service = LimitWarmupService(repo, logs, sender=sender)
    accounts = [_account(f"acc_{index}") for index in range(6)]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000) for account in accounts},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000) for account in accounts},
        after_secondary={},
    )

    assert len(sender.calls) == 6
    assert sender.max_active == 4
    assert len(logs.logs) == 6
    assert [row.status for row in repo.rows] == ["succeeded"] * 6


@pytest.mark.asyncio
async def test_warmup_completion_failure_cancels_pending_sends() -> None:
    repo = FailingCompletionWarmupRepo(fail_attempt_id=1)
    sender = BlockingSecondSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2")]

    with pytest.raises(RuntimeError, match="completion failed"):
        await _run_after_usage_refresh(
            service,
            accounts=accounts,
            settings=_settings(),
            before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000) for account in accounts},
            before_secondary={},
            after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000) for account in accounts},
            after_secondary={},
        )

    assert [row.status for row in repo.rows] == ["failed", "failed"]
    assert repo.rows[0].error_code == "warmup_completion_failed"
    assert repo.rows[1].error_code == "warmup_cancelled"


@pytest.mark.asyncio
async def test_warmup_completion_failure_finalizes_same_batch_sends() -> None:
    repo = FailingCompletionWarmupRepo(fail_attempt_id=1)
    sender = CoordinatedSender(expected=2)
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2")]

    with pytest.raises(RuntimeError, match="completion failed"):
        await _run_after_usage_refresh(
            service,
            accounts=accounts,
            settings=_settings(),
            before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000) for account in accounts},
            before_secondary={},
            after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000) for account in accounts},
            after_secondary={},
        )

    statuses_by_account = {row.account_id: row.status for row in repo.rows}
    assert statuses_by_account == {"acc_1": "failed", "acc_2": "succeeded"}
    failed = next(row for row in repo.rows if row.account_id == "acc_1")
    assert failed.error_code == "warmup_completion_failed"


@pytest.mark.asyncio
async def test_warmup_completion_failure_drains_finished_pending_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = FailingCompletionWarmupRepo(fail_attempt_id=1)
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2")]

    async def wait_with_finished_pending(
        tasks,
        *,
        return_when,
    ):
        await asyncio.sleep(0)
        failed_task = {task for task in tasks if task.get_name() == "limit-warmup:1"}
        assert failed_task
        pending = set(tasks) - failed_task
        assert pending
        assert all(task.done() for task in pending)
        return failed_task, pending

    monkeypatch.setattr(limit_warmup_service.asyncio, "wait", wait_with_finished_pending)

    with pytest.raises(RuntimeError, match="completion failed"):
        await _run_after_usage_refresh(
            service,
            accounts=accounts,
            settings=_settings(),
            before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000) for account in accounts},
            before_secondary={},
            after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000) for account in accounts},
            after_secondary={},
        )

    statuses_by_account = {row.account_id: row.status for row in repo.rows}
    assert statuses_by_account == {"acc_1": "failed", "acc_2": "succeeded"}


@pytest.mark.asyncio
async def test_disabled_or_account_opt_out_does_not_send() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account(enabled=False)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )
    account.limit_warmup_enabled = True
    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_enabled=False),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_default_available_threshold_accepts_nonzero_reset_usage() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=1, reset_at=2000)},
        after_secondary={},
    )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1


@pytest.mark.asyncio
async def test_min_available_quota_threshold_uses_remaining_percent() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_min_available_percent=99.0),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=98, reset_at=2000)},
        after_secondary={},
    )
    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_min_available_percent=99.0),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=1, reset_at=2000)},
        after_secondary={},
    )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1


@pytest.mark.asyncio
async def test_both_selected_windows_warm_primary_and_secondary_resets() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="both"),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={account.id: _usage(account.id, used_percent=100, reset_at=10_000, window="secondary")},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={account.id: _usage(account.id, used_percent=0, reset_at=20_000, window="secondary")},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini"), (account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [
        ("primary", 2000, "succeeded"),
        ("secondary", 20_000, "succeeded"),
    ]


@pytest.mark.asyncio
async def test_monthly_free_quota_reset_warms_and_records_monthly_window() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={account.id: _usage(account.id, used_percent=100, reset_at=1000, window="monthly")},
        after_primary={},
        after_secondary={account.id: _usage(account.id, used_percent=0, reset_at=2000, window="monthly")},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("monthly", 2000, "succeeded")]


@pytest.mark.asyncio
async def test_unused_already_free_quota_warms_on_first_eligible_refresh() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at - timedelta(minutes=1),
            )
        },
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("monthly", monthly_reset_at, "succeeded")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sample_age_seconds", "used_percent", "prior_attempt", "previous_plan_type"),
    [
        (-1, 0.0, False, "free"),
        (0, 1.0, False, "free"),
        (0, 0.0, True, "free"),
        (0, 0.0, False, None),
    ],
    ids=["stale-sample", "partially-used", "prior-attempt", "unknown-prior-plan"],
)
async def test_initial_free_quota_candidate_rejects_unsafe_evidence(
    sample_age_seconds: int,
    used_percent: float,
    prior_attempt: bool,
    previous_plan_type: str | None,
) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60
    if prior_attempt:
        await repo.try_create_attempt(
            account_id=account.id,
            window="primary",
            reset_at=monthly_reset_at - 1,
            model="gpt-5.1-codex-mini",
            attempted_at=refresh_started_at - timedelta(days=1),
        )

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={},
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=used_percent,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at + timedelta(seconds=sample_age_seconds),
            )
        },
        previous_plan_types={account.id: previous_plan_type},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert len(repo.rows) == int(prior_attempt)


@pytest.mark.asyncio
async def test_initial_free_quota_warmup_does_not_repeat_when_reset_at_slides() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    first_refresh_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    first_reset_at = int(first_refresh_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60
    first_sample = _usage(
        account.id,
        used_percent=0,
        reset_at=first_reset_at,
        window="monthly",
        recorded_at=first_refresh_at,
    )

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={},
        after_primary={},
        after_secondary={account.id: first_sample},
        previous_plan_types={account.id: "free"},
        refresh_started_at=first_refresh_at,
    )

    second_refresh_at = first_refresh_at + timedelta(minutes=1)
    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={account.id: first_sample},
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=first_reset_at + 60,
                window="monthly",
                recorded_at=second_refresh_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=second_refresh_at,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at) for row in repo.rows] == [("monthly", first_reset_at)]


@pytest.mark.asyncio
async def test_primary_attempt_created_in_same_refresh_closes_initial_free_quota_path() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="both"),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 2000, "succeeded")]


@pytest.mark.asyncio
async def test_skipped_primary_attempt_created_in_same_refresh_closes_initial_free_quota_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.modules.limit_warmup.service.get_model_registry",
        lambda: SimpleNamespace(get_models_with_fallback=lambda: {}),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="both", limit_warmup_model="auto"),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 2000, "skipped")]


@pytest.mark.asyncio
@pytest.mark.parametrize("model_available", [True, False], ids=["priced-model", "model-unavailable"])
async def test_lost_initial_free_claim_stops_before_staggered_idle_warmup(
    monkeypatch: pytest.MonkeyPatch,
    model_available: bool,
) -> None:
    refresh_started_at = datetime.fromtimestamp(30, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: refresh_started_at)
    if not model_available:
        monkeypatch.setattr(
            "app.modules.limit_warmup.service.get_model_registry",
            lambda: SimpleNamespace(get_models_with_fallback=lambda: {}),
        )
    repo = LosingInitialClaimWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_model="gpt-5.1-codex-mini" if model_available else "auto",
            limit_warmup_staggered_idle_enabled=True,
        ),
        before_primary={},
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=18_000,
                recorded_at=refresh_started_at,
            )
        },
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=2_592_060,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "free"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_confirmed_paid_to_free_transition_warms_fresh_monthly_window() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 8, 18, 18, 8, tzinfo=timezone.utc).replace(tzinfo=None)
    monthly_reset_at = int(refresh_started_at.replace(tzinfo=timezone.utc).timestamp()) + 43_200 * 60

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={account.id: _usage(account.id, used_percent=37, reset_at=10_000, window="secondary")},
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=monthly_reset_at,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "plus"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("monthly", monthly_reset_at, "succeeded")]


@pytest.mark.asyncio
async def test_paid_to_free_transition_respects_pre_reset_usage_threshold() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 8, 18, 18, 8, tzinfo=timezone.utc).replace(tzinfo=None)

    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_exhausted_threshold_percent=50.0,
        ),
        before_primary={},
        before_secondary={account.id: _usage(account.id, used_percent=37, reset_at=10_000, window="secondary")},
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=2_000_000_000,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "plus"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_paid_to_free_transition_does_not_use_non_monthly_history_for_threshold() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 8, 18, 18, 8, tzinfo=timezone.utc).replace(tzinfo=None)

    await service.run_after_usage_refresh(
        accounts=[account],
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_exhausted_threshold_percent=50.0,
        ),
        before_primary={},
        before_secondary={account.id: _usage(account.id, used_percent=75, reset_at=10_000, window="secondary")},
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=2_000_000_000,
                window="monthly",
                recorded_at=refresh_started_at,
            )
        },
        previous_plan_types={account.id: "plus"},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous_plan_type", "current_plan_type", "sample_age_seconds", "used_percent", "minimum_available"),
    [
        ("plus", "plus", 0, 0.0, 100.0),
        ("plus", "free", -1, 0.0, 100.0),
        ("plus", "free", 0, 2.0, 99.0),
        ("plus", "free", 0, 100.0, 100.0),
    ],
    ids=[
        "unconfirmed",
        "stale-monthly",
        "below-availability-gate",
        "exhausted-monthly-at-default-gate",
    ],
)
async def test_paid_to_free_transition_candidate_rejects_unsafe_evidence(
    previous_plan_type: str,
    current_plan_type: str,
    sample_age_seconds: int,
    used_percent: float,
    minimum_available: float,
) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = current_plan_type
    refresh_started_at = datetime(2026, 8, 18, 18, 8, tzinfo=timezone.utc).replace(tzinfo=None)
    recorded_at = refresh_started_at + timedelta(seconds=sample_age_seconds)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_min_available_percent=minimum_available,
        ),
        before_primary={},
        before_secondary={},
        after_primary={},
        after_secondary={
            account.id: _usage(
                account.id,
                used_percent=used_percent,
                reset_at=2_000_000_000,
                window="monthly",
                recorded_at=recorded_at,
            )
        },
        previous_plan_types={account.id: previous_plan_type},
        refresh_started_at=refresh_started_at,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_paid_to_free_transition_warmup_is_deduplicated_by_monthly_reset() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"
    refresh_started_at = datetime(2026, 8, 18, 18, 8, tzinfo=timezone.utc).replace(tzinfo=None)
    after_secondary = {
        account.id: _usage(
            account.id,
            used_percent=0,
            reset_at=2_000_000_000,
            window="monthly",
            recorded_at=refresh_started_at,
        )
    }

    async def run_once() -> None:
        await _run_after_usage_refresh(
            service,
            accounts=[account],
            settings=_settings(limit_warmup_windows="secondary"),
            before_primary={},
            before_secondary={},
            after_primary={},
            after_secondary=after_secondary,
            previous_plan_types={account.id: "pro"},
            refresh_started_at=refresh_started_at,
        )

    await run_once()
    await run_once()

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at) for row in repo.rows] == [("monthly", 2_000_000_000)]


@pytest.mark.asyncio
async def test_long_window_warmup_ignores_cross_window_transition() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    account.plan_type = "free"

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_windows="secondary"),
        before_primary={},
        before_secondary={account.id: _usage(account.id, used_percent=100, reset_at=1000, window="secondary")},
        after_primary={},
        after_secondary={account.id: _usage(account.id, used_percent=0, reset_at=2000, window="monthly")},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_primary_warmup_accepts_legacy_null_window_transition() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()
    before = _usage(account.id, used_percent=100, reset_at=1000)
    before.window = None

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: before},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at, row.status) for row in repo.rows] == [("primary", 2000, "succeeded")]


@pytest.mark.asyncio
async def test_unsafe_account_state_does_not_send() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account(status=AccountStatus.PAUSED)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_auto_model_unavailable_records_skipped_attempt(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.modules.limit_warmup.service.get_model_registry",
        lambda: SimpleNamespace(get_models_with_fallback=lambda: {}),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_model="auto"),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=2000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert len(repo.rows) == 1
    assert repo.rows[0].status == "skipped"
    assert repo.rows[0].error_code == "model_unavailable"


def test_staggered_idle_slot_is_stable_and_spread() -> None:
    now = datetime.fromtimestamp(0, tz=timezone.utc).replace(tzinfo=None)

    first = limit_warmup_service._staggered_idle_due("acc_1", ["acc_1", "acc_2", "acc_3"], now=now, reset_at=18_000)
    same = limit_warmup_service._staggered_idle_due("acc_1", ["acc_3", "acc_1", "acc_2"], now=now, reset_at=18_000)
    other = limit_warmup_service._staggered_idle_due(
        "acc_2",
        ["acc_1", "acc_2", "acc_3"],
        now=datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
        reset_at=18_000,
    )

    assert first is not None
    assert same == first
    assert first.slot_offset_seconds == 0
    assert other is not None
    assert other.slot_offset_seconds == 6000


def test_staggered_idle_slot_uses_observed_window_duration() -> None:
    # A 60-minute observed window spreads slots across 3600 seconds instead
    # of the 300-minute fallback.
    reset_at = 10_000
    window_seconds = 3_600
    window_start = reset_at - window_seconds

    first = limit_warmup_service._staggered_idle_due(
        "acc_1",
        ["acc_1", "acc_2", "acc_3"],
        now=datetime.fromtimestamp(window_start, tz=timezone.utc).replace(tzinfo=None),
        reset_at=reset_at,
        window_seconds=window_seconds,
    )
    second = limit_warmup_service._staggered_idle_due(
        "acc_2",
        ["acc_1", "acc_2", "acc_3"],
        now=datetime.fromtimestamp(window_start + 1_200, tz=timezone.utc).replace(tzinfo=None),
        reset_at=reset_at,
        window_seconds=window_seconds,
    )
    outside = limit_warmup_service._staggered_idle_due(
        "acc_1",
        ["acc_1", "acc_2", "acc_3"],
        now=datetime.fromtimestamp(window_start - 1, tz=timezone.utc).replace(tzinfo=None),
        reset_at=reset_at,
        window_seconds=window_seconds,
    )

    assert first is not None
    assert first.cycle_end == reset_at
    assert first.slot_offset_seconds == 0
    assert second is not None
    assert second.slot_offset_seconds == 1_200
    assert outside is None


def test_staggered_idle_slot_uses_account_reset_window() -> None:
    reset_at = 20_000
    window_start = reset_at - 18_000

    before_slot = limit_warmup_service._staggered_idle_due(
        "acc_2",
        ["acc_1", "acc_2", "acc_3"],
        now=datetime.fromtimestamp(window_start + 5_900, tz=timezone.utc).replace(tzinfo=None),
        reset_at=reset_at,
    )
    at_slot = limit_warmup_service._staggered_idle_due(
        "acc_2",
        ["acc_1", "acc_2", "acc_3"],
        now=datetime.fromtimestamp(window_start + 6_000, tz=timezone.utc).replace(tzinfo=None),
        reset_at=reset_at,
    )

    assert before_slot is None
    assert at_slot is not None
    assert at_slot.cycle_end == reset_at
    assert at_slot.slot_offset_seconds == 6_000


@pytest.mark.asyncio
async def test_staggered_idle_warmup_disabled_by_default_does_not_prestart_idle_account() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account()

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_staggered_idle_enabled=False),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_staggered_idle_warmup_blocks_outside_account_slot(monkeypatch) -> None:
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(60, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account("acc_2")

    await _run_after_usage_refresh(
        service,
        accounts=[_account("acc_1"), account, _account("acc_3")],
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_staggered_idle_warmup_prestarts_once_per_cycle(monkeypatch) -> None:
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    for _ in range(2):
        await _run_after_usage_refresh(
            service,
            accounts=accounts,
            settings=_settings(limit_warmup_staggered_idle_enabled=True),
            before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
            before_secondary={},
            after_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
            after_secondary={},
        )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary_idle"
    assert repo.rows[0].reset_at == 18_000
    assert repo.rows[0].status == "succeeded"


@pytest.mark.asyncio
async def test_staggered_idle_cohort_does_not_widen_candidate_evaluation(monkeypatch) -> None:
    now = datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    cohort = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    selected = cohort[1]

    await _run_after_usage_refresh(
        service,
        accounts=[selected],
        stagger_accounts=cohort,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={selected.id: _usage(selected.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={
            selected.id: _usage(
                selected.id,
                used_percent=0,
                reset_at=18_000,
                recorded_at=now,
            )
        },
        after_secondary={},
        refresh_started_at=now,
    )

    assert repo.latest_requests == [[selected.id]]
    assert sender.calls == [(selected.id, "gpt-5.1-codex-mini")]
    assert [row.account_id for row in repo.rows] == [selected.id]


@pytest.mark.asyncio
async def test_staggered_idle_warmup_skips_when_reset_at_is_missing(monkeypatch) -> None:
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={
            account.id: UsageHistory(
                account_id=account.id,
                used_percent=0,
                reset_at=None,
                window="primary",
                window_minutes=300,
                recorded_at=utcnow(),
            )
        },
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_staggered_idle_warmup_skips_long_nonstandard_windows(monkeypatch) -> None:
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={
            account.id: UsageHistory(
                account_id=account.id,
                used_percent=0,
                reset_at=90_000,
                window="primary",
                # A 25h window is neither the weekly nor monthly default but
                # is still too long to phase-plan.
                window_minutes=1500,
                recorded_at=utcnow(),
            )
        },
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_staggered_idle_warmup_ignores_selected_reset_windows(monkeypatch) -> None:
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_staggered_idle_enabled=True,
        ),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary_idle"


@pytest.mark.asyncio
async def test_staggered_idle_warmup_requires_unused_primary_window(monkeypatch) -> None:
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(
            limit_warmup_min_available_percent=80.0,
            limit_warmup_idle_threshold_percent=1.0,
            limit_warmup_staggered_idle_enabled=True,
        ),
        before_primary={account.id: _usage(account.id, used_percent=10, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=10, reset_at=18_000)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_staggered_idle_warmup_accepts_upstream_idle_floor(monkeypatch) -> None:
    """Upstream reports a 1.0% floor for idle primary windows; the configurable
    idle threshold lets operators treat that as idle so staggered idle
    warm-up actually fires instead of being dead code."""
    monkeypatch.setattr(
        limit_warmup_service,
        "utcnow",
        lambda: datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None),
    )
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(
            limit_warmup_idle_threshold_percent=1.0,
            limit_warmup_staggered_idle_enabled=True,
        ),
        before_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=18_000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary_idle"


@pytest.mark.asyncio
async def test_staggered_idle_warmup_dedupes_across_reset_at_jitter(monkeypatch) -> None:
    """Upstream reset_at can jitter by ~1 second between refresh cycles.
    The dedupe key must be stable so a second refresh cycle within the same
    5h window does not create a duplicate primary_idle attempt."""
    now = datetime.fromtimestamp(6005, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    # Disable cooldown so the second refresh actually reaches the dedupe path
    settings = _settings(limit_warmup_staggered_idle_enabled=True, limit_warmup_cooldown_seconds=0)

    # First refresh: reset_at = 18000
    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=settings,
        before_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=18_000, recorded_at=now)},
        after_secondary={},
    )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1

    # Second refresh: reset_at jitters by 1 second to 18001
    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=settings,
        before_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=18_001)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=18_001, recorded_at=now)},
        after_secondary={},
    )

    # Should NOT create a second attempt — the persisted first reset is within
    # the staggered-idle tolerance of the refreshed value.
    assert len(sender.calls) == 1
    assert len(repo.rows) == 1
    assert repo.rows[0].reset_at == 18000


@pytest.mark.asyncio
async def test_staggered_idle_warmup_dedupe_has_no_minute_boundary(monkeypatch) -> None:
    """Adjacent jitter values remain one attempt even when they straddle a
    minute boundary, where floor- or round-based canonicalization would split."""
    now = datetime.fromtimestamp(6060, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]
    settings = _settings(limit_warmup_staggered_idle_enabled=True, limit_warmup_cooldown_seconds=0)

    for reset_at in (18_059, 18_060):
        await _run_after_usage_refresh(
            service,
            accounts=accounts,
            settings=settings,
            before_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=reset_at)},
            before_secondary={},
            after_primary={account.id: _usage(account.id, used_percent=1.0, reset_at=reset_at, recorded_at=now)},
            after_secondary={},
        )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1
    assert repo.rows[0].reset_at == 18_059


@pytest.mark.asyncio
async def test_regular_warmup_ignores_reset_at_jitter(monkeypatch) -> None:
    """Upstream reset_at can fluctuate by ~1 second between refresh cycles.
    A 1-second jitter must not trigger a reset-confirmed warm-up."""
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account("acc_1")

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(
            limit_warmup_exhausted_threshold_percent=1.0,
            limit_warmup_windows="primary",
        ),
        before_primary={account.id: _usage(account.id, used_percent=45.0, reset_at=1783829221)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=45.0, reset_at=1783829222)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_regular_warmup_dedupes_same_reset_across_after_reset_at_jitter() -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account("acc_1")
    settings = _settings(limit_warmup_cooldown_seconds=0)

    for reset_at in (18_000, 18_001):
        await _run_after_usage_refresh(
            service,
            accounts=[account],
            settings=settings,
            before_primary={account.id: _usage(account.id, used_percent=98.0, reset_at=1000)},
            before_secondary={},
            after_primary={account.id: _usage(account.id, used_percent=0.0, reset_at=reset_at)},
            after_secondary={},
        )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.window, row.reset_at) for row in repo.rows] == [("primary", 18_000)]


@pytest.mark.asyncio
async def test_regular_warmup_boundary_59_seconds_rejected(monkeypatch) -> None:
    """A reset_at jump of exactly 59 seconds must NOT trigger a warm-up."""
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account("acc_1")

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(
            limit_warmup_exhausted_threshold_percent=1.0,
            limit_warmup_windows="primary",
        ),
        before_primary={account.id: _usage(account.id, used_percent=45.0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0.0, reset_at=1059)},
        after_secondary={},
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_regular_warmup_boundary_60_seconds_accepted(monkeypatch) -> None:
    """A reset_at jump of exactly 60 seconds MUST trigger a warm-up."""
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    account = _account("acc_1")

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(
            limit_warmup_exhausted_threshold_percent=1.0,
            limit_warmup_windows="primary",
        ),
        before_primary={account.id: _usage(account.id, used_percent=45.0, reset_at=1000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0.0, reset_at=1060)},
        after_secondary={},
    )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary"


@pytest.mark.asyncio
async def test_staggered_idle_warmup_catches_slot_between_refresh_ticks(monkeypatch) -> None:
    now = datetime.fromtimestamp(6065, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000, recorded_at=now)},
        after_secondary={},
        refresh_started_at=now - timedelta(seconds=5),
        usage_refresh_interval_seconds=120,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary_idle"


@pytest.mark.asyncio
async def test_staggered_idle_warmup_catches_slot_during_long_refresh(monkeypatch) -> None:
    now = datetime.fromtimestamp(6070, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000, recorded_at=now)},
        after_secondary={},
        refresh_started_at=datetime.fromtimestamp(5995, tz=timezone.utc).replace(tzinfo=None),
        usage_refresh_interval_seconds=60,
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary_idle"


@pytest.mark.asyncio
async def test_staggered_idle_warmup_requires_current_refresh_sample(monkeypatch) -> None:
    now = datetime.fromtimestamp(6000, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=0, reset_at=18_000)},
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=18_000,
                recorded_at=now - timedelta(minutes=5),
            )
        },
        after_secondary={},
        refresh_started_at=now,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_staggered_idle_warmup_rejects_stale_entry_from_prior_cycle(monkeypatch) -> None:
    now = datetime.fromtimestamp(18100, tz=timezone.utc).replace(tzinfo=None)
    stale_recorded_at = datetime.fromtimestamp(11990, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    account = accounts[1]

    await _run_after_usage_refresh(
        service,
        accounts=accounts,
        settings=_settings(limit_warmup_staggered_idle_enabled=True),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=30_000)},
        before_secondary={},
        after_primary={
            account.id: _usage(
                account.id,
                used_percent=0,
                reset_at=30_000,
                recorded_at=stale_recorded_at,
            )
        },
        after_secondary={},
        refresh_started_at=None,
        usage_refresh_interval_seconds=120,
    )

    assert sender.calls == []
    assert repo.rows == []


@pytest.mark.asyncio
async def test_recent_attempt_cooldown_does_not_block_distinct_reset() -> None:
    repo = FakeWarmupRepo()
    account = _account()
    repo.rows.append(
        AccountLimitWarmup(
            id=1,
            account_id=account.id,
            window="primary",
            reset_at=1000,
            status="failed",
            model="gpt-5.1-codex-mini",
            attempted_at=utcnow() - timedelta(minutes=10),
        )
    )
    repo.next_id = 2
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)

    await _run_after_usage_refresh(
        service,
        accounts=[account],
        settings=_settings(limit_warmup_cooldown_seconds=3600),
        before_primary={account.id: _usage(account.id, used_percent=100, reset_at=2000)},
        before_secondary={},
        after_primary={account.id: _usage(account.id, used_percent=0, reset_at=3000)},
        after_secondary={},
    )

    assert sender.calls == [(account.id, "gpt-5.1-codex-mini")]
    assert [(row.reset_at, row.status) for row in repo.rows] == [(1000, "failed"), (3000, "succeeded")]


def test_staggered_idle_due_sliding_grid_spreads_nonzero_slots() -> None:
    cohort = ["acc_1", "acc_2", "acc_3", "acc_4"]
    grid_start = 1_767_222_000  # divisible by 18_000 (5h)
    due_ticks: list[int] = []

    for offset in range(0, 18_000, 60):
        now = datetime.fromtimestamp(grid_start + offset, tz=timezone.utc).replace(tzinfo=None)
        due = limit_warmup_service._staggered_idle_due(
            "acc_2",
            cohort,
            now=now,
            reset_at=grid_start + offset + 18_000,
            interval_started_at=now,
            usage_refresh_interval_seconds=60,
            window_seconds=18_000,
            sliding=True,
        )
        if due is not None:
            due_ticks.append(offset)

    assert due_ticks == [4_500]


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_at_is_absolute", [False, True, None], ids=["relative", "absolute", "legacy"])
async def test_staggered_idle_sliding_reset_at_fires_nonzero_slot_once_across_60s_ticks(
    monkeypatch,
    reset_at_is_absolute: bool | None,
) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    target = accounts[1]
    settings = _settings(
        limit_warmup_windows="secondary",
        limit_warmup_staggered_idle_enabled=True,
        limit_warmup_cooldown_seconds=0,
    )
    grid_start = 1_767_222_000
    fired_offsets: list[int] = []
    previous_entry: UsageHistory | None = None

    for offset in range(0, 18_000, 60):
        now = datetime.fromtimestamp(grid_start + offset, tz=timezone.utc).replace(tzinfo=None)
        monkeypatch.setattr(limit_warmup_service, "utcnow", lambda current=now: current)
        current_entry = UsageHistory(
            account_id=target.id,
            used_percent=0.0,
            reset_at=grid_start + offset + 18_000,
            reset_at_is_absolute=reset_at_is_absolute,
            window="primary",
            window_minutes=300,
            recorded_at=now,
            response_received_at=now,
        )
        before_calls = len(sender.calls)
        await service.run_after_usage_refresh(
            accounts=[target],
            stagger_accounts=accounts,
            settings=settings,
            before_primary={target.id: previous_entry} if previous_entry is not None else {},
            before_secondary={},
            after_primary={target.id: current_entry},
            after_secondary={},
            refresh_started_at=now - timedelta(seconds=1),
            usage_refresh_interval_seconds=60,
        )
        if len(sender.calls) > before_calls:
            fired_offsets.append(offset)
        previous_entry = current_entry

    assert fired_offsets == [6_000]
    assert sender.calls == [(target.id, "gpt-5.1-codex-mini")]
    assert len(repo.rows) == 1
    assert repo.rows[0].window == "primary_idle"
    assert repo.rows[0].reset_at == grid_start + 6_000 + 18_000


@pytest.mark.asyncio
async def test_staggered_idle_sliding_reset_at_dedupes_after_real_window_starts(monkeypatch) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    target = accounts[1]
    settings = _settings(
        limit_warmup_windows="secondary",
        limit_warmup_staggered_idle_enabled=True,
        limit_warmup_cooldown_seconds=0,
    )
    grid_start = 1_767_222_000
    prestart_epoch = grid_start + 6_000
    prestart_now = datetime.fromtimestamp(prestart_epoch, tz=timezone.utc).replace(tzinfo=None)
    established_reset_at = prestart_epoch + 18_000

    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: prestart_now)
    sliding_entry = UsageHistory(
        account_id=target.id,
        used_percent=0.0,
        reset_at=established_reset_at,
        reset_at_is_absolute=False,
        window="primary",
        window_minutes=300,
        recorded_at=prestart_now,
        response_received_at=prestart_now,
    )
    await service.run_after_usage_refresh(
        accounts=[target],
        stagger_accounts=accounts,
        settings=settings,
        before_primary={},
        before_secondary={},
        after_primary={target.id: sliding_entry},
        after_secondary={},
        refresh_started_at=prestart_now,
        usage_refresh_interval_seconds=60,
    )
    assert len(sender.calls) == 1
    assert repo.rows[0].reset_at == established_reset_at

    # Once upstream locks the real 5h window (with minor timestamp jitter) and
    # elapsed reaches acc_2's slot inside the newly started window, durable
    # dedupe prevents a second primary_idle attempt.
    for tick_offset in (60, 6_000, 6_002):
        tick_now = datetime.fromtimestamp(prestart_epoch + tick_offset, tz=timezone.utc).replace(tzinfo=None)
        monkeypatch.setattr(limit_warmup_service, "utcnow", lambda current=tick_now: current)
        fixed_entry = UsageHistory(
            account_id=target.id,
            used_percent=0.0,
            reset_at=established_reset_at + 2,
            reset_at_is_absolute=True,
            window="primary",
            window_minutes=300,
            recorded_at=tick_now,
            response_received_at=tick_now,
        )
        await service.run_after_usage_refresh(
            accounts=[target],
            stagger_accounts=accounts,
            settings=settings,
            before_primary={target.id: sliding_entry},
            before_secondary={},
            after_primary={target.id: fixed_entry},
            after_secondary={},
            refresh_started_at=tick_now,
            usage_refresh_interval_seconds=60,
        )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1


@pytest.mark.asyncio
async def test_staggered_idle_sliding_reset_at_dedupes_within_long_refresh_grace_window(monkeypatch) -> None:
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    target = accounts[1]
    settings = _settings(
        limit_warmup_windows="secondary",
        limit_warmup_staggered_idle_enabled=True,
        limit_warmup_cooldown_seconds=0,
    )
    grid_start = 1_767_222_000

    for offset in (6_000, 6_060):
        now = datetime.fromtimestamp(grid_start + offset, tz=timezone.utc).replace(tzinfo=None)
        monkeypatch.setattr(limit_warmup_service, "utcnow", lambda current=now: current)
        entry = UsageHistory(
            account_id=target.id,
            used_percent=0.0,
            reset_at=grid_start + offset + 18_000,
            reset_at_is_absolute=False,
            window="primary",
            window_minutes=300,
            recorded_at=now,
            response_received_at=now,
        )
        await service.run_after_usage_refresh(
            accounts=[target],
            stagger_accounts=accounts,
            settings=settings,
            before_primary={},
            before_secondary={},
            after_primary={target.id: entry},
            after_secondary={},
            refresh_started_at=now,
            usage_refresh_interval_seconds=120,
        )

    assert len(sender.calls) == 1
    assert len(repo.rows) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("weekly_in_primary", [True, False], ids=["weekly-primary-slot", "weekly-secondary-only"])
async def test_staggered_idle_mixed_short_and_weekly_cohort_excludes_long_windows(
    monkeypatch,
    weekly_in_primary: bool,
) -> None:
    grid_start = 1_767_222_000
    now = datetime.fromtimestamp(grid_start, tz=timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(limit_warmup_service, "utcnow", lambda: now)
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    a_weekly = _account("a-weekly")
    b_short = _account("b-short")
    c_weekly = _account("c-weekly")
    d_weekly = _account("d-weekly")
    accounts = [a_weekly, b_short, c_weekly, d_weekly]

    after_primary: dict[str, UsageHistory] = {
        b_short.id: UsageHistory(
            account_id=b_short.id,
            used_percent=0.0,
            reset_at=grid_start + 18_000,
            reset_at_is_absolute=False,
            window="primary",
            window_minutes=300,
            recorded_at=now,
            response_received_at=now,
        )
    }
    after_secondary: dict[str, UsageHistory] = {}
    for weekly in (a_weekly, c_weekly, d_weekly):
        weekly_entry = UsageHistory(
            account_id=weekly.id,
            used_percent=0.0,
            reset_at=grid_start + 604_800,
            window="primary" if weekly_in_primary else "secondary",
            window_minutes=10_080,
            recorded_at=now,
            response_received_at=now,
        )
        if weekly_in_primary:
            after_primary[weekly.id] = weekly_entry
        else:
            after_secondary[weekly.id] = weekly_entry

    await service.run_after_usage_refresh(
        accounts=accounts,
        settings=_settings(
            limit_warmup_windows="secondary",
            limit_warmup_staggered_idle_enabled=True,
        ),
        before_primary={},
        before_secondary={},
        after_primary=after_primary,
        after_secondary=after_secondary,
        refresh_started_at=now,
        usage_refresh_interval_seconds=60,
    )

    assert sender.calls == [(b_short.id, "gpt-5.1-codex-mini")]
    assert [(row.account_id, row.window) for row in repo.rows] == [(b_short.id, "primary_idle")]


@pytest.mark.asyncio
async def test_staggered_idle_mixed_cohort_recomputes_slots_for_multiple_short_accounts(monkeypatch) -> None:
    grid_start = 1_767_222_000
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    a_weekly = _account("a-weekly")
    b_short = _account("b-short")
    c_weekly = _account("c-weekly")
    d_short = _account("d-short")
    accounts = [a_weekly, b_short, c_weekly, d_short]
    settings = _settings(
        limit_warmup_windows="secondary",
        limit_warmup_staggered_idle_enabled=True,
        limit_warmup_cooldown_seconds=0,
    )

    # With weekly accounts excluded, d-short is index 1 of 2 -> slot offset 9_000s,
    # NOT 13_500s (index 3 of 4). Verify it does not fire at 13_500s and fires at 9_000s.
    for offset, expected_fired in ((4_500, []), (9_000, [d_short.id]), (13_500, [])):
        now = datetime.fromtimestamp(grid_start + offset, tz=timezone.utc).replace(tzinfo=None)
        monkeypatch.setattr(limit_warmup_service, "utcnow", lambda current=now: current)
        before_calls = len(sender.calls)
        after_primary = {
            short.id: UsageHistory(
                account_id=short.id,
                used_percent=0.0,
                reset_at=grid_start + offset + 18_000,
                reset_at_is_absolute=False,
                window="primary",
                window_minutes=300,
                recorded_at=now,
                response_received_at=now,
            )
            for short in (b_short, d_short)
        }
        after_primary.update(
            {
                weekly.id: UsageHistory(
                    account_id=weekly.id,
                    used_percent=0.0,
                    reset_at=grid_start + offset + 604_800,
                    window="primary",
                    window_minutes=10_080,
                    recorded_at=now,
                    response_received_at=now,
                )
                for weekly in (a_weekly, c_weekly)
            }
        )
        await service.run_after_usage_refresh(
            accounts=[d_short],
            stagger_accounts=accounts,
            settings=settings,
            before_primary={},
            before_secondary={},
            after_primary=after_primary,
            after_secondary={},
            refresh_started_at=now - timedelta(seconds=1),
            usage_refresh_interval_seconds=60,
        )
        new_calls = [account_id for account_id, _ in sender.calls[before_calls:]]
        assert new_calls == expected_fired


@pytest.mark.asyncio
async def test_staggered_idle_fixed_reset_at_keeps_account_window_anchor(monkeypatch) -> None:
    """Non-sliding fixed reset_at values continue to anchor to reset_at - window_seconds
    rather than snapping to the wall-clock grid."""
    repo = FakeWarmupRepo()
    sender = FakeSender()
    service = LimitWarmupService(repo, FakeRequestLogsRepo(), sender=sender)
    accounts = [_account("acc_1"), _account("acc_2"), _account("acc_3")]
    target = accounts[1]
    settings = _settings(
        limit_warmup_windows="secondary",
        limit_warmup_staggered_idle_enabled=True,
        limit_warmup_cooldown_seconds=3600,
    )
    # Choose a fixed window starting 2_000s after a wall-clock grid boundary so
    # account-window slot (8_000) is distinct from wall-clock grid slot (6_000).
    grid_start = 1_767_222_000
    fixed_reset_at = grid_start + 2_000 + 18_000

    for offset, expected_count in ((6_000, 0), (8_000, 1)):
        now = datetime.fromtimestamp(grid_start + offset, tz=timezone.utc).replace(tzinfo=None)
        monkeypatch.setattr(limit_warmup_service, "utcnow", lambda current=now: current)
        entry = UsageHistory(
            account_id=target.id,
            used_percent=0.0,
            reset_at=fixed_reset_at,
            reset_at_is_absolute=True,
            window="primary",
            window_minutes=300,
            recorded_at=now,
            response_received_at=now,
        )
        await service.run_after_usage_refresh(
            accounts=[target],
            stagger_accounts=accounts,
            settings=settings,
            before_primary={},
            before_secondary={},
            after_primary={target.id: entry},
            after_secondary={},
            refresh_started_at=now,
            usage_refresh_interval_seconds=60,
        )
        assert len(sender.calls) == expected_count

    assert repo.rows[0].reset_at == fixed_reset_at
