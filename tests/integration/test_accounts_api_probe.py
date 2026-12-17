from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import inspect

from app.core.auth import generate_unique_account_id
from app.core.auth.refresh import RefreshError
from app.core.balancer import HEALTH_TIER_HEALTHY, HEALTH_TIER_PROBING
from app.core.balancer.logic import PROBE_SUCCESS_STREAK_REQUIRED
from app.core.clients import proxy as proxy_client
from app.core.openai.model_registry import get_model_registry
from app.core.upstream_proxy import UpstreamProxyRouteError
from app.core.usage.models import UsagePayload
from app.core.utils.time import utcnow
from app.db.models import UsageHistory
from app.db.session import SessionLocal
from app.db.snapshot import clone_row
from app.modules.accounts import api as accounts_api
from app.modules.accounts import probe_sender
from app.modules.accounts.schemas import AccountProbeResponse
from app.modules.accounts.service import AccountsService
from app.modules.proxy.load_balancer import RuntimeState
from app.modules.usage.updater import AccountRefreshResult, UsageUpdater

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "terminal,outcome,error_code",
    [
        ("response.completed", "completed", None),
        ("response.failed", "failed", None),
        ("error", "failed", None),
        ("response.incomplete", "incomplete", None),
        (None, "incomplete", None),
        ("timeout", "incomplete", None),
        ("response.failed", "failed", "token_expired"),
        ("response.failed", "failed", "usage_limit_reached"),
        ("error", "failed", "token_expired"),
        ("error", "failed", "usage_limit_reached"),
    ],
)
async def test_completion_probe_endpoint_checks_terminal_and_preserves_snapshots(
    async_client, monkeypatch, terminal, outcome, error_code
):
    account_id = await _import_test_account(async_client, email="completion@example.invalid", account_id="completion")
    sent = []
    closed = []

    class _Content:
        async def iter_chunked(self, size):
            del size
            payload = {
                "type": terminal if terminal not in (None, "timeout") else "response.created",
                "response": {
                    "id": "resp_probe",
                    "status": "completed" if terminal == "response.completed" else "failed",
                    "output": [],
                    "error": {
                        "code": error_code or "private-value",
                        "message": "Account rejected. Bearer private-upstream-data token=private-keyed-value",
                    },
                },
            }
            if terminal == "error":
                payload["error"] = payload.pop("response")["error"]
            data = ("data: " + json.dumps(payload) + "\n\n").encode()
            for index in range(0, len(data), 7):
                yield data[index : index + 7]
            if terminal == "timeout":
                await asyncio.Event().wait()

    class _Response:
        status = 200
        headers = {"Content-Type": "text/event-stream"}
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            closed.append(True)

    def _post(url, **kwargs):
        wire = kwargs["json"]
        headers = {key.lower(): value for key, value in kwargs["headers"].items()}
        sent.append((account_id, headers["chatgpt-account-id"], wire["model"], None))
        return _Response()

    @asynccontextmanager
    async def _lease(*args):
        yield SimpleNamespace(post=_post)

    async def _refresh(self, account, *, ignore_refresh_disabled=False):
        return AccountRefreshResult(usage_written=False, fetch_succeeded=True)

    recorder = AsyncMock()
    monkeypatch.setattr(proxy_client, "lease_http_session", _lease)
    monkeypatch.setattr(proxy_client, "discover_native_egress_client", lambda: None)
    if terminal == "timeout":
        monkeypatch.setattr(probe_sender, "COMPLETION_IDLE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(UsageUpdater, "force_refresh_result", _refresh)
    monkeypatch.setattr(
        accounts_api, "get_proxy_service_for_app", lambda app: SimpleNamespace(record_account_probe_result=recorder)
    )
    response = await async_client.post(
        f"/api/accounts/{account_id}/probe", json={"mode": "completion", "model": "gpt-test"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"] == outcome
    assert body["probeStatusCode"] == 200
    assert body["model"] == "gpt-test"
    assert body["latencyMs"] >= 0
    assert body["accountStatusBefore"] == "active"
    assert body["accountStatusAfter"] == "active"
    assert "primaryUsedPercentBefore" in body
    assert "secondaryUsedPercentAfter" in body
    assert "private-upstream-data" not in response.text
    assert "private-keyed-value" not in response.text
    assert "private-value" not in response.text
    assert sent == [(account_id, "completion", "gpt-test", None)]
    assert closed == [True]
    if outcome == "completed":
        assert body["errorCode"] is None
        assert body["errorMessage"] is None
        recorder.assert_awaited_once_with(account_id=account_id, http_status=200)
    else:
        assert body["errorCode"]
        assert body["errorMessage"]
        if error_code:
            assert body["errorCode"] == error_code
            assert body["errorMessage"].startswith("Account rejected.")
        recorder.assert_not_awaited()


async def test_completion_probe_route_refusal_has_no_dispatch_and_records_no_success(async_client, monkeypatch):
    account_id = await _import_test_account(async_client, email="route@example.invalid", account_id="route")
    resolver = AsyncMock(side_effect=UpstreamProxyRouteError("private route data"))
    dispatch = AsyncMock(side_effect=AssertionError("No dispatch on route refusal"))
    recorder = AsyncMock()
    monkeypatch.setattr(probe_sender, "resolve_upstream_route", resolver)
    monkeypatch.setattr(probe_sender, "stream_responses", dispatch)
    monkeypatch.setattr(
        accounts_api, "get_proxy_service_for_app", lambda app: SimpleNamespace(record_account_probe_result=recorder)
    )

    response = await async_client.post(f"/api/accounts/{account_id}/probe", json={"mode": "completion"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"] == "failed"
    assert body["probeStatusCode"] == 0
    assert body["errorCode"] == "upstream_proxy_unavailable"
    assert body["model"]
    assert body["accountStatusBefore"] == "active"
    assert body["accountStatusAfter"] == "active"
    assert "private route data" not in response.text
    assert resolver.call_args.kwargs["account_id"] == account_id
    dispatch.assert_not_called()
    recorder.assert_awaited_once_with(account_id=account_id, http_status=0)


async def test_probe_rejects_unknown_mode_before_dispatch(async_client):
    response = await async_client.post("/api/accounts/missing/probe", json={"mode": "arbitrary"})
    assert response.status_code == 422


@pytest.mark.parametrize("mode", ["wakeup", "completion"])
async def test_probe_bounds_model_length_before_dispatch(async_client, monkeypatch, mode):
    probe = AsyncMock()
    monkeypatch.setattr(AccountsService, "probe_account", probe)
    response = await async_client.post("/api/accounts/missing/probe", json={"mode": mode, "model": "x" * 129})
    assert response.status_code == 422
    probe.assert_not_awaited()


async def test_explicit_wakeup_keeps_legacy_service_signature(async_client, monkeypatch):
    async def _legacy_probe(self, account_id, model=None):
        return AccountProbeResponse(
            status="probed",
            account_id=account_id,
            probe_status_code=200,
            account_status_before="active",
            account_status_after="active",
        )

    monkeypatch.setattr(AccountsService, "probe_account", _legacy_probe)
    response = await async_client.post("/api/accounts/legacy/probe", json={"mode": "wakeup"})
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] is None
    assert body["model"] is None
    assert body["latencyMs"] is None


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


async def _import_test_account(async_client, *, email: str, account_id: str, plan_type: str = "pro") -> str:
    """Import synthetic credentials through the API and return the stored account ID."""
    payload = {
        "email": email,
        "chatgpt_account_id": account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type},
    }
    auth_json = {
        "tokens": {
            "idToken": _encode_jwt(payload),
            "accessToken": "access-token-not-a-real-secret",
            "refreshToken": "refresh",
            "accountId": account_id,
        },
    }
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200, response.text
    return generate_unique_account_id(account_id, email)


@pytest.mark.asyncio
async def test_probe_missing_account_returns_404(async_client):
    response = await async_client.post("/api/accounts/missing/probe")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "account_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plan_type, windows",
    [
        ("pro", ()),
        ("pro", ("primary",)),
        ("pro", ("secondary",)),
        ("pro", ("primary", "secondary")),
        ("free", ("monthly",)),
        ("free", ("primary", "secondary", "monthly")),
    ],
)
async def test_force_probe_settles_after_repository_session_closes(
    async_client, app_instance, monkeypatch, caplog, plan_type, windows
):
    """Exercise real rollback-on-close repositories, rather than a settlement mock."""

    async def _fake_probe(self, **kwargs):  # noqa: ARG001
        """Accept the upstream probe without making a network request."""
        return 200

    async def _fake_fetch_usage(**_kwargs):
        """Complete refresh without replacing the seeded usage-window rows."""
        return UsagePayload(plan_type=plan_type)

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)
    account_id = await _import_test_account(
        async_client,
        email="probe-settlement@example.com",
        account_id="acc_probe_settlement",
        plan_type=plan_type,
    )
    now = utcnow()
    # Free accounts must ignore even exhausted legacy primary-window usage.
    primary_used_percent = 100.0 if plan_type == "free" else 10.0
    async with SessionLocal() as session:
        session.add_all(
            UsageHistory(
                account_id=account_id,
                window=window,
                used_percent=primary_used_percent if window == "primary" else 10.0,
                recorded_at=now,
                reset_at=int(now.timestamp()) + 3600,
                window_minutes={"primary": 300, "secondary": 10080, "monthly": 43200}[window],
            )
            for window in windows
        )
        await session.commit()
    balancer = accounts_api.get_proxy_service_for_app(app_instance)._load_balancer
    runtime = RuntimeState(health_tier=HEALTH_TIER_PROBING, error_count=2, last_error_at=1.0)
    balancer._runtime[account_id] = runtime

    for completed in range(1, PROBE_SUCCESS_STREAK_REQUIRED + 1):
        response = await async_client.post(f"/api/accounts/{account_id}/probe")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["probeStatusCode"] == 200
        assert body["accountStatusAfter"] == "active"
        assert body["primaryUsedPercentAfter"] == (primary_used_percent if "primary" in windows else None)
        assert body["secondaryUsedPercentAfter"] == (10.0 if "secondary" in windows else None)
        assert runtime.error_count == 0
        assert runtime.last_error_at is None
        assert runtime.probe_success_streak == (completed % PROBE_SUCCESS_STREAK_REQUIRED)
        assert runtime.health_tier == (
            HEALTH_TIER_HEALTHY if completed == PROBE_SUCCESS_STREAK_REQUIRED else HEALTH_TIER_PROBING
        )
    assert "Force Probe advisory settlement failed" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("newer_observation", ["failure", "lease"])
async def test_force_probe_settlement_keeps_health_guard_after_real_session_expiry(
    async_client, app_instance, monkeypatch, caplog, newer_observation
):
    """Pause after real rollback/close so newer evidence precedes the settlement CAS."""

    async def _fake_probe(self, **kwargs):  # noqa: ARG001
        """Accept the probe before injecting a concurrent runtime observation."""
        return 200

    async def _fake_fetch_usage(**_kwargs):
        """Leave quota unconstrained so the test isolates concurrent health evidence."""
        return UsagePayload(plan_type="pro")

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)
    account_id = await _import_test_account(async_client, email="probe-race@example.com", account_id="acc_probe_race")
    balancer = accounts_api.get_proxy_service_for_app(app_instance)._load_balancer
    runtime = RuntimeState(health_tier=HEALTH_TIER_PROBING, error_count=2, last_error_at=1.0)
    balancer._runtime[account_id] = runtime
    original_factory = balancer._repo_factory
    snapshot_closed = asyncio.Event()
    resume_settlement = asyncio.Event()
    pause_once = True
    account_snapshot = None

    @asynccontextmanager
    async def _pause_after_session_closes():
        """Block the first settlement after real ORM expiry; let subsequent writes finish."""
        nonlocal pause_once, account_snapshot
        should_pause = pause_once
        pause_once = False
        async with original_factory() as repos:
            if should_pause:
                loaded_account = await repos.accounts.get_by_id(account_id)
                assert loaded_account is not None
                account_snapshot = clone_row(loaded_account)
            yield repos
        if should_pause:
            assert inspect(loaded_account).detached
            assert inspect(loaded_account).expired_attributes
            snapshot_closed.set()
            await resume_settlement.wait()

    monkeypatch.setattr(balancer, "_repo_factory", _pause_after_session_closes)
    probe_task = asyncio.create_task(async_client.post(f"/api/accounts/{account_id}/probe"))
    try:
        await asyncio.wait_for(snapshot_closed.wait(), timeout=5)
        assert account_snapshot is not None
        if newer_observation == "failure":
            await balancer.record_error(account_snapshot)
        else:
            lease = await balancer.acquire_account_lease(account_id, kind="stream")
            await balancer.release_account_lease(lease)
    finally:
        resume_settlement.set()
        response = await asyncio.wait_for(probe_task, timeout=5)

    assert response.status_code == 200, response.text
    assert runtime.health_tier == HEALTH_TIER_PROBING
    if newer_observation == "failure":
        assert runtime.error_count == 3
        assert runtime.last_error_at is not None
        assert runtime.last_error_at > 1.0
        assert runtime.probe_success_streak == 0
    else:
        assert runtime.error_count == 0
        assert runtime.last_error_at is None
        assert runtime.probe_success_streak == 1
    assert "Force Probe advisory settlement failed" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_status", [400, 503, 599])
async def test_failed_force_probe_resets_real_balancer_streak(
    async_client, app_instance, monkeypatch, caplog, probe_status
):
    """Verify rejected probes reset recovery progress without marking the account unhealthy."""

    async def _fake_probe(self, **kwargs):  # noqa: ARG001
        """Return the selected upstream rejection or network-failure status."""
        return probe_status

    async def _fake_fetch_usage(**_kwargs):
        """Complete post-probe usage refresh without adding quota pressure."""
        return UsagePayload(plan_type="pro")

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)
    account_id = await _import_test_account(
        async_client, email="probe-failed-settlement@example.com", account_id="acc_probe_failed_settlement"
    )
    balancer = accounts_api.get_proxy_service_for_app(app_instance)._load_balancer
    runtime = RuntimeState(health_tier=HEALTH_TIER_PROBING, probe_success_streak=2)
    balancer._runtime[account_id] = runtime

    response = await async_client.post(f"/api/accounts/{account_id}/probe")

    assert response.status_code == 200, response.text
    assert response.json()["probeStatusCode"] == probe_status
    assert runtime.probe_success_streak == 0
    assert runtime.health_tier == HEALTH_TIER_PROBING
    assert runtime.error_count == 0
    assert "Force Probe advisory settlement failed" not in caplog.text


@pytest.mark.asyncio
async def test_probe_paused_account_returns_409(async_client, monkeypatch):
    async def _fake_probe(self, **kwargs):  # noqa: ARG001 - signature match only
        raise AssertionError("paused account should not invoke upstream probe")

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)

    account_id = await _import_test_account(
        async_client,
        email="probe-paused@example.com",
        account_id="acc_probe_paused",
    )
    pause_resp = await async_client.post(f"/api/accounts/{account_id}/pause")
    assert pause_resp.status_code == 200

    response = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "account_not_probable"


@pytest.mark.asyncio
async def test_probe_refresh_failure_returns_structured_409(async_client, monkeypatch):
    async def _fail_probe(self, account_id, model=None):  # noqa: ARG001 - route-level error handling only
        raise RefreshError(
            code="invalid_grant",
            message="refresh token revoked",
            is_permanent=True,
        )

    monkeypatch.setattr(AccountsService, "probe_account", _fail_probe)

    response = await async_client.post("/api/accounts/acc_refresh_failed/probe")

    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "account_probe_refresh_failed"
    assert "refresh token revoked" in body["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("authoritative", [False, True])
@pytest.mark.parametrize(
    "catalog, requested_model, expected_model",
    [
        (None, None, "gpt-5.6-luna"),
        (("gpt-5.6-luna", "gpt-5.5"), None, "gpt-5.6-luna"),
        (("gpt-5.5",), None, "gpt-5.5"),
        ((), None, "gpt-5.6-luna"),
        (None, "gpt-5.5-test", "gpt-5.5-test"),
    ],
)
async def test_probe_active_account_returns_snapshot(
    async_client, monkeypatch, catalog, requested_model, expected_model, authoritative
):
    if catalog is not None:
        registry = get_model_registry()
        models = registry.get_models_with_fallback()
        catalog_models = [models[slug] for slug in catalog]
        await registry.update(
            {"pro": catalog_models},
            per_account_results={"catalog-account": ("pro", catalog_models)} if authoritative else None,
        )
        if authoritative and "gpt-5.6-luna" not in catalog:
            assert registry.is_suppressed_model("gpt-5.6-luna")
    captured: dict = {}
    record_probe_result = AsyncMock()

    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):
        captured["model"] = model
        captured["chatgpt_account_id"] = chatgpt_account_id
        # Do not capture the access token — only assert it was non-empty.
        captured["had_token"] = bool(access_token)
        return 200

    async def _force_refresh_fetches_without_writing(self, account, *, ignore_refresh_disabled=False):  # noqa: ARG001
        return AccountRefreshResult(usage_written=False, fetch_succeeded=True)

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr(UsageUpdater, "force_refresh_result", _force_refresh_fetches_without_writing)

    proxy_service = type("_ProbeRecorder", (), {"record_account_probe_result": record_probe_result})()
    monkeypatch.setattr(accounts_api, "get_proxy_service_for_app", lambda app: proxy_service)

    account_id = await _import_test_account(
        async_client,
        email="probe-active@example.com",
        account_id="acc_probe_active",
    )

    response = await async_client.post(
        f"/api/accounts/{account_id}/probe",
        json={"model": requested_model} if requested_model else {},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "probed"
    assert body["accountId"] == account_id
    assert body["probeStatusCode"] == 200
    assert "usageRefreshSucceeded" not in body
    assert body["accountStatusBefore"] == "active"
    assert body["accountStatusAfter"] == "active"

    assert captured["model"] == expected_model
    assert captured["chatgpt_account_id"] == "acc_probe_active"
    assert captured["had_token"] is True
    record_probe_result.assert_awaited_once_with(
        account_id=account_id,
        http_status=200,
    )


@pytest.mark.asyncio
async def test_probe_route_omits_unsupported_output_limit(async_client, monkeypatch):
    captured: dict[str, Any] = {}

    class _Response:
        def __init__(self, status: int) -> None:
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):  # noqa: ARG002
            return False

    class _Session:
        def post(self, _url: str, **kwargs: Any):
            payload = kwargs["json"]
            captured["payload"] = payload
            return _Response(400 if "max_output_tokens" in payload else 200)

    class _Lease:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, exc_type, exc, tb):  # noqa: ARG002
            return False

    async def _force_refresh_fetches_without_writing(self, account, *, ignore_refresh_disabled=False):  # noqa: ARG001
        return AccountRefreshResult(usage_written=False, fetch_succeeded=True)

    record_probe_result = AsyncMock()
    proxy_service = type("_ProbeRecorder", (), {"record_account_probe_result": record_probe_result})()
    monkeypatch.setattr("app.core.clients.usage_probe.lease_http_session", lambda: _Lease())
    monkeypatch.setattr(UsageUpdater, "force_refresh_result", _force_refresh_fetches_without_writing)
    monkeypatch.setattr(accounts_api, "get_proxy_service_for_app", lambda app: proxy_service)

    account_id = await _import_test_account(
        async_client,
        email="probe-wire-body@example.com",
        account_id="acc_probe_wire_body",
    )

    response = await async_client.post(f"/api/accounts/{account_id}/probe")

    assert response.status_code == 200, response.text
    assert response.json()["probeStatusCode"] == 200
    assert captured["payload"]["stream"] is True
    assert captured["payload"]["store"] is False
    assert "max_output_tokens" not in captured["payload"]
    record_probe_result.assert_awaited_once_with(account_id=account_id, http_status=200)


@pytest.mark.asyncio
async def test_probe_active_account_returns_snapshot_when_advisory_settlement_fails(async_client, monkeypatch):
    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):
        del access_token
        del chatgpt_account_id
        del model
        return 200

    async def _force_refresh_fetches_without_writing(self, account, *, ignore_refresh_disabled=False):  # noqa: ARG001
        return AccountRefreshResult(usage_written=False, fetch_succeeded=True)

    record_probe_result = AsyncMock(side_effect=RuntimeError("local settlement unavailable"))

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr(UsageUpdater, "force_refresh_result", _force_refresh_fetches_without_writing)
    proxy_service = type("_ProbeRecorder", (), {"record_account_probe_result": record_probe_result})()
    monkeypatch.setattr(accounts_api, "get_proxy_service_for_app", lambda app: proxy_service)

    account_id = await _import_test_account(
        async_client,
        email="probe-settlement-fails@example.com",
        account_id="acc_probe_settlement_fails",
    )

    response = await async_client.post(f"/api/accounts/{account_id}/probe")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "probed"
    assert body["accountId"] == account_id
    assert body["probeStatusCode"] == 200
    record_probe_result.assert_awaited_once_with(
        account_id=account_id,
        http_status=200,
    )


@pytest.mark.asyncio
async def test_probe_success_skips_advisory_settlement_when_usage_refresh_fails(async_client, monkeypatch):
    record_probe_result = AsyncMock()

    async def _probe_without_usage_refresh(self, account_id, model=None):  # noqa: ARG001 - route orchestration only
        response = AccountProbeResponse(
            status="probed",
            account_id=account_id,
            probe_status_code=200,
            account_status_before="rate_limited",
            account_status_after="rate_limited",
        )
        response._usage_refresh_fetch_succeeded = False
        return response

    monkeypatch.setattr(AccountsService, "probe_account", _probe_without_usage_refresh)
    proxy_service = type("_ProbeRecorder", (), {"record_account_probe_result": record_probe_result})()
    monkeypatch.setattr(accounts_api, "get_proxy_service_for_app", lambda app: proxy_service)

    response = await async_client.post("/api/accounts/acc_probe_usage_refresh_failed/probe")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["probeStatusCode"] == 200
    assert "usageRefreshSucceeded" not in body
    record_probe_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_failure_still_records_advisory_settlement_after_usage_refresh_fails(async_client, monkeypatch):
    record_probe_result = AsyncMock()

    async def _failed_probe_without_usage_refresh(self, account_id, model=None):  # noqa: ARG001 - route orchestration only
        response = AccountProbeResponse(
            status="probed",
            account_id=account_id,
            probe_status_code=429,
            account_status_before="rate_limited",
            account_status_after="rate_limited",
        )
        response._usage_refresh_fetch_succeeded = False
        return response

    monkeypatch.setattr(AccountsService, "probe_account", _failed_probe_without_usage_refresh)
    proxy_service = type("_ProbeRecorder", (), {"record_account_probe_result": record_probe_result})()
    monkeypatch.setattr(accounts_api, "get_proxy_service_for_app", lambda app: proxy_service)

    response = await async_client.post("/api/accounts/acc_probe_usage_refresh_failed_429/probe")

    assert response.status_code == 200, response.text
    record_probe_result.assert_awaited_once_with(
        account_id="acc_probe_usage_refresh_failed_429",
        http_status=429,
    )


@pytest.mark.asyncio
async def test_force_probe_persists_free_to_plus_plan_upgrade(async_client, monkeypatch):
    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):  # noqa: ARG001
        return 200

    async def _fake_fetch_usage(**_kwargs):
        return UsagePayload.model_validate({"plan_type": "plus"})

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)

    account_id = await _import_test_account(
        async_client,
        email="probe-plan-upgrade@example.com",
        account_id="acc_probe_plan_upgrade",
        plan_type="free",
    )

    response = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert response.status_code == 200, response.text

    listing = await async_client.get("/api/accounts")
    assert listing.status_code == 200
    account = next(item for item in listing.json()["accounts"] if item["accountId"] == account_id)
    assert account["planType"] == "plus"


@pytest.mark.asyncio
async def test_force_probe_confirms_paid_to_free_plan_downgrade(async_client, monkeypatch):
    """Regression for #1456 at the product path: an expired paid subscription on
    a workspace-less account must surface as ``free`` on /api/accounts once a
    second probe confirms it, instead of keeping a stale paid label forever."""

    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):  # noqa: ARG001
        return 200

    async def _fake_fetch_usage(**_kwargs):
        return UsagePayload.model_validate({"plan_type": "free"})

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)

    account_id = await _import_test_account(
        async_client,
        email="probe-plan-downgrade@example.com",
        account_id="acc_probe_plan_downgrade",
        plan_type="plus",
    )

    async def _listed_plan_type() -> str:
        listing = await async_client.get("/api/accounts")
        assert listing.status_code == 200
        account = next(item for item in listing.json()["accounts"] if item["accountId"] == account_id)
        return account["planType"]

    first = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert first.status_code == 200, first.text
    assert await _listed_plan_type() == "plus"

    second = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert second.status_code == 200, second.text
    assert await _listed_plan_type() == "free"


@pytest.mark.asyncio
async def test_force_probe_keeps_paid_plan_for_unrecognized_payload_plan(async_client, monkeypatch):
    """The confirmation path is scoped to ``free``: an unrecognized plan value
    must never rewrite a stored paid plan, however often it repeats."""

    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):  # noqa: ARG001
        return 200

    async def _fake_fetch_usage(**_kwargs):
        return UsagePayload.model_validate({"plan_type": "mystery"})

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)

    account_id = await _import_test_account(
        async_client,
        email="probe-plan-unrecognized@example.com",
        account_id="acc_probe_plan_unrecognized",
        plan_type="plus",
    )

    for _ in range(3):
        response = await async_client.post(f"/api/accounts/{account_id}/probe")
        assert response.status_code == 200, response.text

    listing = await async_client.get("/api/accounts")
    assert listing.status_code == 200
    account = next(item for item in listing.json()["accounts"] if item["accountId"] == account_id)
    assert account["planType"] == "plus"


@pytest.mark.asyncio
async def test_pending_downgrade_evidence_is_persisted_for_all_replicas(async_client, monkeypatch):
    """The pending observation must be durable database state, not process memory.

    Product-path assertion for the cross-replica review item on #1456: a single
    Force probe leaves a row in ``account_plan_downgrade_observations`` that any
    replica sharing the database reads, so the confirming observation can be made
    by a different replica than the first one.
    """
    from sqlalchemy import select

    from app.db.models import AccountPlanDowngradeObservation
    from app.db.session import get_background_session

    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):  # noqa: ARG001
        return 200

    async def _fake_fetch_usage(**_kwargs):
        return UsagePayload.model_validate({"plan_type": "free"})

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)

    account_id = await _import_test_account(
        async_client,
        email="probe-persisted-evidence@example.com",
        account_id="acc_probe_persisted_evidence",
        plan_type="plus",
    )

    async def _evidence_rows() -> list[tuple[int, str, str]]:
        # Read the columns inside the session; returning ORM instances would
        # detach them and make attribute access fail.
        async with get_background_session() as session:
            result = await session.execute(
                select(
                    AccountPlanDowngradeObservation.observations,
                    AccountPlanDowngradeObservation.observed_plan_type,
                    AccountPlanDowngradeObservation.credential_fingerprint,
                ).where(AccountPlanDowngradeObservation.account_id == account_id)
            )
            return [tuple(row) for row in result.all()]

    first = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert first.status_code == 200, first.text

    rows = await _evidence_rows()
    assert len(rows) == 1, "the first observation must be durable, shared state"
    observations, observed_plan_type, fingerprint = rows[0]
    assert observations == 1
    assert observed_plan_type == "free"
    assert fingerprint, "evidence must be pinned to the credential that produced it"

    second = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert second.status_code == 200, second.text

    listing = await async_client.get("/api/accounts")
    account = next(item for item in listing.json()["accounts"] if item["accountId"] == account_id)
    assert account["planType"] == "free"
    assert await _evidence_rows() == [], "confirmed evidence must not linger"


@pytest.mark.asyncio
async def test_reimport_clears_pending_downgrade_evidence(async_client, monkeypatch):
    """Re-importing onto the existing row must reset its pending downgrade.

    Product-path assertion for the replaced-credential review item on #1456:
    with overwrite-on-import enabled (`importWithoutOverwrite: false`), account
    ids are deterministic and re-importing the same account applies fresh token
    material to the existing row. The evidence gathered before the re-import
    must be discarded — otherwise the new credential's first `free` payload
    would confirm a downgrade on a single sample. Asserted through the same
    `/api/accounts` response the dashboard reads. (With the default
    import-without-overwrite behavior a re-import creates a separate row instead
    and replaces no credential, so the original row's evidence rightly stands.)
    """
    from sqlalchemy import select

    from app.db.models import AccountPlanDowngradeObservation
    from app.db.session import get_background_session

    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):  # noqa: ARG001
        return 200

    async def _fake_fetch_usage(**_kwargs):
        return UsagePayload.model_validate({"plan_type": "free"})

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fake_fetch_usage)

    settings = await async_client.put("/api/settings", json={"importWithoutOverwrite": False})
    assert settings.status_code == 200, settings.text
    assert settings.json()["importWithoutOverwrite"] is False

    account_id = await _import_test_account(
        async_client,
        email="probe-reimport-evidence@example.com",
        account_id="acc_probe_reimport_evidence",
        plan_type="plus",
    )

    async def _observation_counts() -> list[int]:
        async with get_background_session() as session:
            result = await session.execute(
                select(AccountPlanDowngradeObservation.observations).where(
                    AccountPlanDowngradeObservation.account_id == account_id
                )
            )
            return [row[0] for row in result.all()]

    first = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert first.status_code == 200, first.text
    assert await _observation_counts() == [1]

    # The operator re-imports the same account: same deterministic id, fresh
    # credential material applied to the existing row.
    reimported_id = await _import_test_account(
        async_client,
        email="probe-reimport-evidence@example.com",
        account_id="acc_probe_reimport_evidence",
        plan_type="plus",
    )
    assert reimported_id == account_id
    assert await _observation_counts() == [], "re-import must discard evidence from the previous credential"

    second = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert second.status_code == 200, second.text

    listing = await async_client.get("/api/accounts")
    account = next(item for item in listing.json()["accounts"] if item["accountId"] == account_id)
    assert account["planType"] == "plus", "the first post-re-import observation must not downgrade"
    assert await _observation_counts() == [1]

    third = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert third.status_code == 200, third.text

    listing = await async_client.get("/api/accounts")
    account = next(item for item in listing.json()["accounts"] if item["accountId"] == account_id)
    assert account["planType"] == "free", "the re-imported credential converges on its own second observation"


@pytest.mark.asyncio
async def test_probe_uses_default_model_when_body_omitted(async_client, monkeypatch):
    captured: dict = {}

    async def _fake_probe(self, *, access_token, chatgpt_account_id, model, route=None):  # noqa: ARG001
        captured["model"] = model
        return 200

    monkeypatch.setattr(AccountsService, "_send_probe_request", _fake_probe)

    account_id = await _import_test_account(
        async_client,
        email="probe-default-model@example.com",
        account_id="acc_probe_default_model",
    )

    response = await async_client.post(f"/api/accounts/{account_id}/probe")
    assert response.status_code == 200, response.text
    # The default model is service-owned; assert the helper was called with
    # *some* model string rather than coupling the test to the constant.
    assert isinstance(captured["model"], str)
    assert captured["model"]
