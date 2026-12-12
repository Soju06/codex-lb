from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, update

from app.core.auth import fallback_account_id, generate_unique_account_id
from app.core.crypto import TokenEncryptor
from app.core.usage.models import RateLimitPayload, UsagePayload
from app.core.usage.refresh_scheduler import reconcile_recoverable_account_statuses
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, AccountStatus, RequestLog, UsageHistory
from app.db.session import SessionLocal
from app.modules.accounts.deletion import run_account_deletion_pass
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.account_cache import clear_account_routing_unavailable, is_account_routing_unavailable
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import UsageRepository
from app.modules.usage.updater import UsageUpdater

pytestmark = pytest.mark.integration


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _make_auth_json(
    account_id: str | None,
    email: str,
    plan_type: str = "plus",
    *,
    workspace_id: str | None = None,
    workspace_label: str | None = None,
    seat_type: str | None = None,
) -> dict:
    auth_claims = {"chatgpt_plan_type": plan_type}
    if workspace_id:
        auth_claims["workspace_id"] = workspace_id
    if workspace_label:
        auth_claims["workspace_label"] = workspace_label
    if seat_type:
        auth_claims["seat_type"] = seat_type
    payload = {
        "email": email,
        "https://api.openai.com/auth": auth_claims,
    }
    if account_id:
        payload["chatgpt_account_id"] = account_id
    tokens: dict[str, object] = {
        "idToken": _encode_jwt(payload),
        "accessToken": "access",
        "refreshToken": "refresh",
    }
    if account_id:
        tokens["accountId"] = account_id
    return {"tokens": tokens}


def _make_account(account_id: str, email: str, plan_type: str = "plus") -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email=email,
        plan_type=plan_type,
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


def _iso_utc(epoch_seconds: int) -> str:
    return (
        datetime.fromtimestamp(epoch_seconds, tz=timezone.utc)
        .isoformat()
        .replace(
            "+00:00",
            "Z",
        )
    )


@pytest.mark.asyncio
async def test_import_invalid_json_returns_400(async_client):
    files = {"auth_json": ("auth.json", "not-json", "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == "invalid_auth_json"


@pytest.mark.asyncio
async def test_account_summary_reports_reached_and_available_usage_limit_states(async_client, db_setup):
    account = _make_account("acc_usage_limit_reached", "usage-limit-reached@example.com")
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(account)
        session.add(
            UsageHistory(
                account_id=account.id,
                window="primary",
                window_minutes=300,
                used_percent=10.0,
                reset_at=int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
                recorded_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        await session.commit()

    enabled = await async_client.put(
        f"/api/accounts/{account.id}/usage-limit",
        json={"enabled": True, "percent": 10},
    )
    assert enabled.status_code == 200

    listed = await async_client.get("/api/accounts")
    summary = next(item for item in listed.json()["accounts"] if item["accountId"] == account.id)
    assert summary["status"] == "active"
    assert summary["usageLimitEnabled"] is True
    assert summary["usageLimitState"] == "reached"

    async with SessionLocal() as session:
        stored = await session.get(Account, account.id)
        assert stored is not None
        assert stored.status is AccountStatus.ACTIVE

    async with SessionLocal() as session:
        row = await session.scalar(select(UsageHistory).where(UsageHistory.account_id == account.id))
        assert row is not None
        row.used_percent = 5.0
        await session.commit()

    listed = await async_client.get("/api/accounts")
    summary = next(item for item in listed.json()["accounts"] if item["accountId"] == account.id)
    assert summary["usageLimitState"] == "available"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"enabled": True},
        {"enabled": True, "percent": 0},
        {"enabled": True, "percent": 100.01},
    ],
)
async def test_account_usage_limit_rejects_invalid_configuration(async_client, db_setup, payload):
    account = _make_account("acc_usage_limit_invalid", "usage-limit-invalid@example.com")
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(account)

    response = await async_client.put(f"/api/accounts/{account.id}/usage-limit", json=payload)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_account_usage_limit_missing_account_returns_404(async_client):
    response = await async_client.put(
        "/api/accounts/missing/usage-limit",
        json={"enabled": True, "percent": 10},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "account_not_found"


@pytest.mark.asyncio
async def test_import_missing_tokens_returns_400(async_client):
    files = {"auth_json": ("auth.json", json.dumps({"foo": "bar"}), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == "invalid_auth_json"


@pytest.mark.asyncio
async def test_import_falls_back_to_email_based_account_id(async_client):
    email = "fallback@example.com"
    auth_json = _make_auth_json(None, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountId"] == fallback_account_id(email)
    assert payload["email"] == email


@pytest.mark.asyncio
async def test_import_pauses_until_proxy_binding_when_proxy_routing_enabled(
    async_client,
    db_setup,
    monkeypatch: pytest.MonkeyPatch,
):
    fetch_calls = 0

    async def _fetch_usage(**_kwargs):
        nonlocal fetch_calls
        fetch_calls += 1
        raise AssertionError("import must not fetch usage without a proxy route")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fetch_usage)

    settings = await async_client.put("/api/settings", json={"upstreamProxyRoutingEnabled": True})
    assert settings.status_code == 200

    email = "proxy-import@example.com"
    raw_account_id = "acc_proxy_import"
    files = {
        "auth_json": (
            "auth.json",
            json.dumps(_make_auth_json(raw_account_id, email)),
            "application/json",
        )
    }
    response = await async_client.post("/api/accounts/import", files=files)

    assert response.status_code == 200
    account_id = generate_unique_account_id(raw_account_id, email)
    payload = response.json()
    assert payload["accountId"] == account_id
    assert payload["status"] == AccountStatus.PAUSED.value
    assert fetch_calls == 0
    assert is_account_routing_unavailable(account_id) is True

    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert account.status == AccountStatus.PAUSED
        assert account.deactivation_reason == "upstream_proxy_required_on_import"

    endpoint = await async_client.post(
        "/api/settings/upstream-proxy/endpoints",
        json={"name": "import proxy", "scheme": "http", "host": "proxy.test", "port": 8080},
    )
    assert endpoint.status_code == 200
    pool = await async_client.post(
        "/api/settings/upstream-proxy/pools",
        json={"name": "import pool", "endpointIds": [endpoint.json()["id"]]},
    )
    assert pool.status_code == 200
    binding = await async_client.put(
        f"/api/settings/upstream-proxy/accounts/{account_id}/binding",
        json={"poolId": pool.json()["id"], "isActive": True},
    )

    assert binding.status_code == 200
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert account.status == AccountStatus.ACTIVE
        assert account.deactivation_reason is None
    reset_settings = await async_client.put(
        "/api/settings",
        json={"upstreamProxyRoutingEnabled": False, "upstreamProxyDefaultPoolId": None},
    )
    assert reset_settings.status_code == 200
    clear_account_routing_unavailable(account_id)


@pytest.mark.asyncio
async def test_import_overwrites_for_same_account_identity_when_overwrite_enabled(async_client):
    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "importWithoutOverwrite": False,
            "totpRequiredOnLogin": False,
        },
    )
    assert settings.status_code == 200
    assert settings.json()["importWithoutOverwrite"] is False

    email = "same-default@example.com"
    raw_account_id = "acc_same_default"

    files_one = {
        "auth_json": (
            "auth.json",
            json.dumps(_make_auth_json(raw_account_id, email, "plus")),
            "application/json",
        )
    }
    first = await async_client.post("/api/accounts/import", files=files_one)
    assert first.status_code == 200

    files_two = {
        "auth_json": (
            "auth.json",
            json.dumps(_make_auth_json(raw_account_id, email, "team")),
            "application/json",
        )
    }
    second = await async_client.post("/api/accounts/import", files=files_two)
    assert second.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    assert first.json()["accountId"] == expected_account_id
    assert second.json()["accountId"] == expected_account_id
    assert second.json()["planType"] == "team"

    accounts_response = await async_client.get("/api/accounts")
    assert accounts_response.status_code == 200
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 1
    assert accounts[0]["accountId"] == expected_account_id
    assert accounts[0]["planType"] == "team"


@pytest.mark.asyncio
async def test_import_without_overwrite_keeps_same_account_identity_separate(async_client):
    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "importWithoutOverwrite": True,
            "totpRequiredOnLogin": False,
        },
    )
    assert settings.status_code == 200
    assert settings.json()["importWithoutOverwrite"] is True

    email = "same-separate@example.com"
    raw_account_id = "acc_same_separate"

    files_one = {
        "auth_json": (
            "auth.json",
            json.dumps(_make_auth_json(raw_account_id, email, "plus")),
            "application/json",
        )
    }
    first = await async_client.post("/api/accounts/import", files=files_one)
    assert first.status_code == 200

    files_two = {
        "auth_json": (
            "auth.json",
            json.dumps(_make_auth_json(raw_account_id, email, "team")),
            "application/json",
        )
    }
    second = await async_client.post("/api/accounts/import", files=files_two)
    assert second.status_code == 200

    base_account_id = generate_unique_account_id(raw_account_id, email)
    first_id = first.json()["accountId"]
    second_id = second.json()["accountId"]
    assert first_id == base_account_id
    assert second_id != first_id
    assert second_id.startswith(f"{base_account_id}__copy")

    accounts_response = await async_client.get("/api/accounts")
    assert accounts_response.status_code == 200
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 2
    ids = {entry["accountId"] for entry in accounts}
    assert ids == {first_id, second_id}


@pytest.mark.asyncio
async def test_import_updates_same_workspace_slot_even_when_duplicate_imports_allowed(async_client):
    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "importWithoutOverwrite": True,
            "totpRequiredOnLogin": False,
        },
    )
    assert settings.status_code == 200

    email = "workspace-same@example.com"
    raw_account_id = "acc_workspace_same"
    workspace_id = "ws_business_one"

    first = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(
                    _make_auth_json(
                        raw_account_id,
                        email,
                        "team",
                        workspace_id=workspace_id,
                        workspace_label="Business One",
                        seat_type="standard_chatgpt",
                    )
                ),
                "application/json",
            )
        },
    )
    assert first.status_code == 200

    second = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(
                    _make_auth_json(
                        raw_account_id,
                        email,
                        "business",
                        workspace_id=workspace_id,
                        workspace_label="Business One",
                        seat_type="codex",
                    )
                ),
                "application/json",
            )
        },
    )
    assert second.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email, workspace_id)
    assert first.json()["accountId"] == expected_account_id
    assert second.json()["accountId"] == expected_account_id
    assert second.json()["workspaceId"] == workspace_id
    assert second.json()["workspaceLabel"] == "Business One"
    assert second.json()["seatType"] == "codex"
    assert second.json()["planType"] == "business"

    accounts_response = await async_client.get("/api/accounts")
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 1
    assert accounts[0]["workspaceId"] == workspace_id
    assert accounts[0]["seatType"] == "codex"


@pytest.mark.asyncio
async def test_import_keeps_same_email_different_workspaces_separate(async_client):
    email = "workspace-two@example.com"
    raw_account_id = "acc_workspace_two"

    first = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json(raw_account_id, email, "business", workspace_id="ws_one")),
                "application/json",
            )
        },
    )
    second = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json(raw_account_id, email, "business", workspace_id="ws_two")),
                "application/json",
            )
        },
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["accountId"] == generate_unique_account_id(raw_account_id, email, "ws_one")
    assert second.json()["accountId"] == generate_unique_account_id(raw_account_id, email, "ws_two")

    accounts_response = await async_client.get("/api/accounts")
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 2
    assert {entry["workspaceId"] for entry in accounts} == {"ws_one", "ws_two"}


@pytest.mark.asyncio
async def test_import_updates_email_workspace_slot_when_account_id_appears_later(async_client):
    email = "workspace-late-account@example.com"
    workspace_id = "ws_late_account"

    first = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json(None, email, "business", workspace_id=workspace_id)),
                "application/json",
            )
        },
    )
    second = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json("acc_late_account", email, "business", workspace_id=workspace_id)),
                "application/json",
            )
        },
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["accountId"] == first.json()["accountId"]

    accounts_response = await async_client.get("/api/accounts")
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 1
    assert accounts[0]["workspaceId"] == workspace_id

    async with SessionLocal() as session:
        stored = (
            await session.execute(
                select(Account).where(Account.email == email).where(Account.workspace_id == workspace_id)
            )
        ).scalar_one()
        assert stored.chatgpt_account_id == "acc_late_account"


@pytest.mark.asyncio
async def test_import_overwrite_mode_updates_single_unknown_workspace_email_slot(async_client):
    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "importWithoutOverwrite": False,
            "totpRequiredOnLogin": False,
        },
    )
    assert settings.status_code == 200
    assert settings.json()["importWithoutOverwrite"] is False

    email = "overwrite-single@example.com"

    first = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json(None, email, "plus")),
                "application/json",
            )
        },
    )
    second = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json("acc_overwrite_single", email, "pro")),
                "application/json",
            )
        },
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["accountId"] == first.json()["accountId"]
    assert second.json()["planType"] == "pro"

    accounts_response = await async_client.get("/api/accounts")
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 1
    assert accounts[0]["planType"] == "pro"

    async with SessionLocal() as session:
        stored = (await session.execute(select(Account).where(Account.email == email))).scalar_one()
        assert stored.chatgpt_account_id == "acc_overwrite_single"


@pytest.mark.asyncio
async def test_import_returns_409_when_overwrite_mode_cannot_resolve_duplicate_email(async_client):
    enable_separate = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "importWithoutOverwrite": True,
            "totpRequiredOnLogin": False,
        },
    )
    assert enable_separate.status_code == 200
    assert enable_separate.json()["importWithoutOverwrite"] is True

    email = "conflict@example.com"
    raw_account_id = "acc_conflict_base"

    first = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json(raw_account_id, email, "plus")),
                "application/json",
            )
        },
    )
    assert first.status_code == 200

    second = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json(raw_account_id, email, "team")),
                "application/json",
            )
        },
    )
    assert second.status_code == 200
    assert second.json()["accountId"] != first.json()["accountId"]

    enable_overwrite = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "importWithoutOverwrite": False,
            "totpRequiredOnLogin": False,
        },
    )
    assert enable_overwrite.status_code == 200
    assert enable_overwrite.json()["importWithoutOverwrite"] is False

    conflict = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json("acc_conflict_new", email, "pro")),
                "application/json",
            )
        },
    )
    assert conflict.status_code == 409
    payload = conflict.json()
    assert payload["error"]["code"] == "duplicate_identity_conflict"

    accounts_response = await async_client.get("/api/accounts")
    assert accounts_response.status_code == 200
    accounts = [entry for entry in accounts_response.json()["accounts"] if entry["email"] == email]
    assert len(accounts) == 2
    assert all(entry["planType"] != "pro" for entry in accounts)


@pytest.mark.asyncio
async def test_delete_account_removes_from_list(async_client):
    email = "delete@example.com"
    raw_account_id = "acc_delete"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    actual_account_id = generate_unique_account_id(raw_account_id, email)
    delete = await async_client.delete(f"/api/accounts/{actual_account_id}")
    assert delete.status_code == 200
    assert delete.json()["status"] == "deleted"

    accounts = await async_client.get("/api/accounts")
    assert accounts.status_code == 200
    data = accounts.json()["accounts"]
    assert all(account["accountId"] != actual_account_id for account in data)


@pytest.mark.asyncio
async def test_delete_account_soft_deletes_request_logs(async_client, db_setup, monkeypatch):
    # The suite's inline leader election would let the API's worker wake race
    # the explicit pass below; keep the drain under test control. The
    # scheduler's own startup/interval tick is neutralized for the same
    # reason.
    monkeypatch.setattr("app.modules.accounts.service.request_account_deletion_run", lambda: None)

    async def _no_tick(self) -> None:
        return None

    monkeypatch.setattr("app.modules.accounts.deletion.AccountDeletionScheduler._run_once", _no_tick)
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_delete_logs", "delete-logs@example.com"))
        await logs_repo.add_log(
            account_id="acc_delete_logs",
            request_id="req_delete_logs_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=5,
            latency_ms=25,
            status="success",
            error_code=None,
            requested_at=utcnow(),
        )

    delete = await async_client.delete("/api/accounts/acc_delete_logs")
    assert delete.status_code == 200

    # The API only marks the account; the background worker drains the rows.
    outcomes = await run_account_deletion_pass()
    assert outcomes["acc_delete_logs"] == "finalized"

    async with SessionLocal() as session:
        row = (
            await session.execute(select(RequestLog).where(RequestLog.request_id == "req_delete_logs_1"))
        ).scalar_one()
        assert row.account_id is None
        assert row.deleted_at is not None

    request_logs = await async_client.get("/api/request-logs?limit=10")
    assert request_logs.status_code == 200
    assert request_logs.json()["total"] == 0

    options = await async_client.get("/api/request-logs/options")
    assert options.status_code == 200
    assert options.json()["accountIds"] == []


@pytest.mark.asyncio
async def test_delete_account_with_delete_history_hard_deletes_request_logs(async_client, db_setup, monkeypatch):
    # The suite's inline leader election would let the API's worker wake race
    # the explicit pass below; keep the drain under test control. The
    # scheduler's own startup/interval tick is neutralized for the same
    # reason.
    monkeypatch.setattr("app.modules.accounts.service.request_account_deletion_run", lambda: None)

    async def _no_tick(self) -> None:
        return None

    monkeypatch.setattr("app.modules.accounts.deletion.AccountDeletionScheduler._run_once", _no_tick)
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_hard_delete", "hard-delete@example.com"))
        await logs_repo.add_log(
            account_id="acc_hard_delete",
            request_id="req_hard_delete_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=5,
            latency_ms=25,
            status="success",
            error_code=None,
            requested_at=utcnow(),
        )

    delete = await async_client.delete("/api/accounts/acc_hard_delete?delete_history=true")
    assert delete.status_code == 200
    assert delete.json()["status"] == "deleted"

    # The API only marks the account; the background worker drains the rows.
    outcomes = await run_account_deletion_pass()
    assert outcomes["acc_hard_delete"] == "finalized"

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).where(RequestLog.request_id == "req_hard_delete_1"))
        assert result.scalar_one_or_none() is None

    request_logs = await async_client.get("/api/request-logs?limit=10")
    assert request_logs.status_code == 200
    assert request_logs.json()["total"] == 0


@pytest.mark.asyncio
async def test_accounts_list_includes_per_account_reset_times(async_client, db_setup):
    now_epoch = int(utcnow().replace(tzinfo=timezone.utc).timestamp())
    primary_a = now_epoch + 300
    primary_b = now_epoch + 3900
    secondary_a = now_epoch + 5 * 24 * 3600
    secondary_b = now_epoch + 6 * 24 * 3600

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_reset_a", "a@example.com"))
        await accounts_repo.upsert(_make_account("acc_reset_b", "b@example.com"))

        await usage_repo.add_entry(
            "acc_reset_a",
            10.0,
            window="primary",
            reset_at=primary_a,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            "acc_reset_b",
            20.0,
            window="primary",
            reset_at=primary_b,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            "acc_reset_a",
            30.0,
            window="secondary",
            reset_at=secondary_a,
            window_minutes=10080,
        )
        await usage_repo.add_entry(
            "acc_reset_b",
            40.0,
            window="secondary",
            reset_at=secondary_b,
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    assert accounts["acc_reset_a"]["resetAtPrimary"] == _iso_utc(primary_a)
    assert accounts["acc_reset_b"]["resetAtPrimary"] == _iso_utc(primary_b)
    assert accounts["acc_reset_a"]["resetAtSecondary"] == _iso_utc(secondary_a)
    assert accounts["acc_reset_b"]["resetAtSecondary"] == _iso_utc(secondary_b)
    assert accounts["acc_reset_a"]["windowMinutesPrimary"] == 300
    assert accounts["acc_reset_b"]["windowMinutesPrimary"] == 300
    assert accounts["acc_reset_a"]["windowMinutesSecondary"] == 10080
    assert accounts["acc_reset_b"]["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_includes_request_usage_cost_rollup(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)

        await accounts_repo.upsert(_make_account("acc_cost", "cost@example.com"))
        await accounts_repo.upsert(_make_account("acc_other", "other@example.com"))

        await logs_repo.add_log(
            account_id="acc_cost",
            request_id="req_cost_1",
            model="gpt-5.3-codex",
            input_tokens=100_000,
            output_tokens=20_000,
            cached_input_tokens=90_000,
            latency_ms=200,
            status="success",
            error_code=None,
        )
        await logs_repo.add_log(
            account_id="acc_cost",
            request_id="req_cost_2",
            model="gpt-5.1-codex",
            input_tokens=50_000,
            output_tokens=10_000,
            cached_input_tokens=0,
            latency_ms=180,
            status="success",
            error_code=None,
        )
        await logs_repo.add_log(
            account_id="acc_other",
            request_id="req_other_1",
            model="gpt-5.1-codex-mini",
            input_tokens=1_000,
            output_tokens=500,
            cached_input_tokens=0,
            latency_ms=150,
            status="success",
            error_code=None,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    request_usage = accounts["acc_cost"]["requestUsage"]
    assert request_usage is not None
    assert request_usage["requestCount"] == 2
    assert request_usage["totalTokens"] == 180_000
    assert request_usage["cachedInputTokens"] == 90_000
    assert request_usage["totalCostUsd"] == pytest.approx(0.47575, abs=1e-6)

    other_usage = accounts["acc_other"]["requestUsage"]
    assert other_usage is not None
    assert other_usage["requestCount"] == 1
    assert other_usage["totalTokens"] == 1_500


@pytest.mark.asyncio
async def test_accounts_list_request_usage_cost_rollup_respects_service_tier(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)

        await accounts_repo.upsert(_make_account("acc_priority_cost", "priority-cost@example.com"))

        await logs_repo.add_log(
            account_id="acc_priority_cost",
            request_id="req_priority_cost_1",
            model="gpt-5.4",
            service_tier="priority",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            latency_ms=200,
            status="success",
            error_code=None,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    request_usage = accounts["acc_priority_cost"]["requestUsage"]
    assert request_usage is not None
    assert request_usage["requestCount"] == 1
    assert request_usage["totalTokens"] == 2_000_000
    assert request_usage["cachedInputTokens"] == 0
    assert request_usage["totalCostUsd"] == pytest.approx(35.0, abs=1e-6)


@pytest.mark.asyncio
async def test_accounts_list_request_usage_uses_persisted_cost(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)

        await accounts_repo.upsert(_make_account("acc_persisted_cost", "persisted-cost@example.com"))

        log = await logs_repo.add_log(
            account_id="acc_persisted_cost",
            request_id="req_persisted_cost_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=5,
            latency_ms=50,
            status="success",
            error_code=None,
        )
        await session.execute(update(log.__class__).where(log.__class__.id == log.id).values(cost_usd=12.345678))
        await session.commit()

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    request_usage = accounts["acc_persisted_cost"]["requestUsage"]
    assert request_usage is not None
    assert request_usage["totalCostUsd"] == pytest.approx(12.345678, abs=1e-6)


@pytest.mark.asyncio
async def test_accounts_list_request_usage_deduplicates_request_id_rows(async_client, db_setup):
    requested_at = utcnow()

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)

        await accounts_repo.upsert(_make_account("acc_replayed", "replayed@example.com"))

        first_attempt = await logs_repo.add_log(
            account_id="acc_replayed",
            request_id="req_repeat_1",
            model="gpt-5.1-codex",
            input_tokens=50_000,
            output_tokens=20_000,
            cached_input_tokens=10_000,
            latency_ms=180,
            status="success",
            error_code=None,
            requested_at=requested_at,
        )
        second_attempt = await logs_repo.add_log(
            account_id="acc_replayed",
            request_id="req_repeat_1",
            model="gpt-5.1-codex",
            input_tokens=5_000,
            output_tokens=1_000,
            cached_input_tokens=0,
            latency_ms=140,
            status="success",
            error_code=None,
            requested_at=requested_at,
        )
        await session.execute(update(RequestLog).where(RequestLog.id == first_attempt.id).values(cost_usd=5.0))
        await session.execute(update(RequestLog).where(RequestLog.id == second_attempt.id).values(cost_usd=2.0))
        await session.commit()

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    request_usage = accounts["acc_replayed"]["requestUsage"]
    assert request_usage is not None
    assert request_usage["requestCount"] == 1
    assert request_usage["totalTokens"] == 6_000
    assert request_usage["cachedInputTokens"] == 0
    assert request_usage["totalCostUsd"] == pytest.approx(2.0, abs=1e-6)


@pytest.mark.asyncio
async def test_accounts_list_request_usage_counts_repeated_request_id_by_requested_at(async_client, db_setup):
    requested_at = utcnow()
    repeated_request_time = requested_at + timedelta(seconds=30)

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)

        await accounts_repo.upsert(_make_account("acc_replayed_time", "replayed-time@example.com"))

        newer_attempt = await logs_repo.add_log(
            account_id="acc_replayed_time",
            request_id="req_repeat_time",
            model="gpt-5.1-codex",
            input_tokens=8_000,
            output_tokens=2_000,
            cached_input_tokens=1_000,
            latency_ms=180,
            status="success",
            error_code=None,
            requested_at=repeated_request_time,
        )
        older_backfill = await logs_repo.add_log(
            account_id="acc_replayed_time",
            request_id="req_repeat_time",
            model="gpt-5.1-codex",
            input_tokens=50_000,
            output_tokens=20_000,
            cached_input_tokens=10_000,
            latency_ms=140,
            status="success",
            error_code=None,
            requested_at=requested_at,
        )
        await session.execute(update(RequestLog).where(RequestLog.id == newer_attempt.id).values(cost_usd=3.0))
        await session.execute(update(RequestLog).where(RequestLog.id == older_backfill.id).values(cost_usd=9.0))
        await session.commit()

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    request_usage = accounts["acc_replayed_time"]["requestUsage"]
    assert request_usage is not None
    assert request_usage["requestCount"] == 2
    assert request_usage["totalTokens"] == 80_000
    assert request_usage["cachedInputTokens"] == 11_000
    assert request_usage["totalCostUsd"] == pytest.approx(12.0, abs=1e-6)


@pytest.mark.asyncio
async def test_accounts_list_maps_weekly_only_primary_to_secondary(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_free_like", "free@example.com", plan_type="free"))
        await usage_repo.add_entry(
            "acc_free_like",
            24.0,
            window="primary",
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account = accounts["acc_free_like"]
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account["windowMinutesPrimary"] is None
    assert account["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_type", ["free", "team"])
@pytest.mark.parametrize("older_window", [None, "primary", "secondary"])
async def test_accounts_list_exposes_monthly_only_quota(async_client, db_setup, plan_type, older_window):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_free_monthly", "free-monthly@example.com", plan_type=plan_type))
        if older_window is not None:
            await usage_repo.add_entry(
                "acc_free_monthly",
                10.0,
                window=older_window,
                window_minutes=300 if older_window == "primary" else 10080,
            )
        await usage_repo.add_entry(
            "acc_free_monthly",
            24.0,
            window="monthly",
            window_minutes=43200,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account = accounts["acc_free_monthly"]
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["usage"]["secondaryRemainingPercent"] is None
    assert account["usage"]["monthlyRemainingPercent"] == pytest.approx(76.0)
    assert account["windowMinutesPrimary"] is None
    assert account["windowMinutesSecondary"] is None
    assert account["windowMinutesMonthly"] == 43200


@pytest.mark.asyncio
async def test_accounts_list_hides_expired_primary_window(async_client, db_setup):
    now_epoch = int(utcnow().replace(tzinfo=timezone.utc).timestamp())
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_expired_display", "expired-display@example.com"))
        # Upstream stopped reporting the short window: the frozen 87% sample
        # with an elapsed reset must display as absent, not stale.
        await usage_repo.add_entry(
            "acc_expired_display",
            87.0,
            window="primary",
            reset_at=now_epoch - 7200,
            window_minutes=300,
            recorded_at=utcnow() - timedelta(hours=3),
        )
        await usage_repo.add_entry(
            "acc_expired_display",
            40.0,
            window="secondary",
            reset_at=now_epoch + 5 * 24 * 3600,
            window_minutes=10080,
            recorded_at=utcnow(),
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    accounts = {item["accountId"]: item for item in response.json()["accounts"]}

    account = accounts["acc_expired_display"]
    assert account["status"] == AccountStatus.ACTIVE.value
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["remainingCreditsPrimary"] is None
    assert account["resetAtPrimary"] is None
    assert account["windowMinutesPrimary"] is None
    assert account["usage"]["secondaryRemainingPercent"] == pytest.approx(60.0)
    assert account["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_expired_exhausted_primary_does_not_show_rate_limited(async_client, db_setup):
    now_epoch = int(utcnow().replace(tzinfo=timezone.utc).timestamp())
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_expired_exhausted", "expired-exhausted@example.com"))
        # A frozen 100% sample whose window already reset: routing zeroes it
        # before status decisions, so the badge must not infer rate-limited.
        await usage_repo.add_entry(
            "acc_expired_exhausted",
            100.0,
            window="primary",
            reset_at=now_epoch - 7200,
            window_minutes=300,
            recorded_at=utcnow() - timedelta(hours=3),
        )
        await usage_repo.add_entry(
            "acc_expired_exhausted",
            40.0,
            window="secondary",
            reset_at=now_epoch + 5 * 24 * 3600,
            window_minutes=10080,
            recorded_at=utcnow(),
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    accounts = {item["accountId"]: item for item in response.json()["accounts"]}

    account = accounts["acc_expired_exhausted"]
    assert account["status"] == AccountStatus.ACTIVE.value
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["resetAtPrimary"] is None
    assert account["windowMinutesPrimary"] is None


@pytest.mark.asyncio
async def test_accounts_list_missing_primary_row_is_not_optimistic(async_client, db_setup):
    now_epoch = int(utcnow().replace(tzinfo=timezone.utc).timestamp())
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_no_primary", "no-primary@example.com"))
        await usage_repo.add_entry(
            "acc_no_primary",
            40.0,
            window="secondary",
            reset_at=now_epoch + 5 * 24 * 3600,
            window_minutes=10080,
            recorded_at=utcnow(),
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    accounts = {item["accountId"]: item for item in response.json()["accounts"]}

    account = accounts["acc_no_primary"]
    # No primary sample exists: display absent instead of an optimistic 100%.
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["usage"]["secondaryRemainingPercent"] == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_accounts_list_ignores_stale_monthly_quota_after_upgrade(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(
            _make_account("acc_upgraded_monthly", "upgraded-monthly@example.com", plan_type="plus")
        )
        await usage_repo.add_entry(
            "acc_upgraded_monthly",
            100.0,
            window="monthly",
            window_minutes=43200,
            recorded_at=now - timedelta(minutes=2),
        )
        await usage_repo.add_entry(
            "acc_upgraded_monthly",
            10.0,
            window="primary",
            window_minutes=300,
            recorded_at=now,
        )
        await usage_repo.add_entry(
            "acc_upgraded_monthly",
            20.0,
            window="secondary",
            window_minutes=10080,
            recorded_at=now,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account = accounts["acc_upgraded_monthly"]
    assert account["status"] == AccountStatus.ACTIVE.value
    assert account["usage"]["primaryRemainingPercent"] == pytest.approx(90.0)
    assert account["usage"]["secondaryRemainingPercent"] == pytest.approx(80.0)
    assert account["usage"]["monthlyRemainingPercent"] is None
    assert account["windowMinutesPrimary"] == 300
    assert account["windowMinutesSecondary"] == 10080
    assert account["windowMinutesMonthly"] is None


@pytest.mark.asyncio
async def test_accounts_list_ignores_hidden_zero_capacity_primary_for_status(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_free_dirty_primary", "free-dirty@example.com", plan_type="free"))
        await usage_repo.add_entry(
            "acc_free_dirty_primary",
            100.0,
            window="primary",
            window_minutes=300,
        )
        await usage_repo.add_entry(
            "acc_free_dirty_primary",
            24.0,
            window="secondary",
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account = accounts["acc_free_dirty_primary"]
    assert account["status"] == "active"
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account["windowMinutesPrimary"] is None
    assert account["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_ignores_hidden_zero_capacity_primary_without_weekly_for_active_account(
    async_client, db_setup
):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(
            _make_account("acc_free_active_primary_only", "free-primary-only@example.com", plan_type="free")
        )
        await usage_repo.add_entry(
            "acc_free_active_primary_only",
            100.0,
            window="primary",
            window_minutes=43200,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account = accounts["acc_free_active_primary_only"]
    assert account["status"] == "active"
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["usage"]["secondaryRemainingPercent"] is None
    assert account["windowMinutesPrimary"] is None
    assert account["windowMinutesSecondary"] is None


@pytest.mark.asyncio
async def test_accounts_list_recovers_zero_capacity_rate_limited_status(async_client, db_setup):
    expired_reset = naive_utc_to_epoch(utcnow() - timedelta(minutes=5))
    account = _make_account("acc_free_recovered_primary", "free-recovered@example.com", plan_type="free")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = expired_reset

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_recovered_primary",
            24.0,
            window="primary",
            window_minutes=300,
        )
        await usage_repo.add_entry(
            "acc_free_recovered_primary",
            24.0,
            window="secondary",
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_recovered_primary"]
    assert account_payload["status"] == "active"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_preserves_credit_backed_rate_limited_reset_guard(async_client, db_setup):
    future_reset = int((utcnow() + timedelta(hours=2)).replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc_credit_rate_limited", "credit-rate-limited@example.com")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = future_reset
    account.blocked_at = int((utcnow() - timedelta(minutes=10)).replace(tzinfo=timezone.utc).timestamp())

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_credit_rate_limited",
            100.0,
            window="secondary",
            reset_at=future_reset,
            window_minutes=10080,
            credits_has=True,
            credits_unlimited=False,
            credits_balance=5.0,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    assert accounts["acc_credit_rate_limited"]["status"] == "rate_limited"


@pytest.mark.asyncio
async def test_accounts_list_ignores_zero_capacity_monthly_primary_status(async_client, db_setup):
    future_reset = int((utcnow() + timedelta(days=14)).replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc_free_monthly_primary", "free-monthly@example.com", plan_type="free")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = future_reset

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_monthly_primary",
            100.0,
            window="primary",
            reset_at=future_reset,
            window_minutes=43200,
        )
        await usage_repo.add_entry(
            "acc_free_monthly_primary",
            24.0,
            window="secondary",
            reset_at=future_reset,
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_monthly_primary"]
    assert account_payload["status"] == "active"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
@pytest.mark.parametrize("weekly_slot", ["primary", "secondary"])
@pytest.mark.parametrize("monthly_newer,monthly_elapsed", [(False, True), (False, False), (True, False)])
async def test_accounts_reserve_window_matches_policy(
    async_client, db_setup, weekly_slot, monthly_newer, monthly_elapsed
):
    now = utcnow()
    account = _make_account("window-change", "window-change@example.com", plan_type="free")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 50
    account.usage_limit_weekly_percent = 80
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(account)
        session.add_all(
            [
                UsageHistory(
                    account_id=account.id,
                    window=weekly_slot,
                    window_minutes=10080,
                    used_percent=85,
                    recorded_at=now - timedelta(seconds=30 if monthly_newer else 0),
                    reset_at=naive_utc_to_epoch(now + timedelta(days=6)),
                ),
                UsageHistory(
                    account_id=account.id,
                    window="monthly",
                    window_minutes=43200,
                    used_percent=10,
                    recorded_at=now - timedelta(seconds=0 if monthly_newer else 60),
                    reset_at=naive_utc_to_epoch(now + timedelta(days=-1 if monthly_elapsed else 20)),
                ),
            ]
        )
        await session.commit()

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    summary = next(item for item in response.json()["accounts"] if item["accountId"] == account.id)
    assert summary["windowMinutesPrimary"] is None
    if monthly_newer:
        assert summary["usageLimitState"] == "available"
        assert summary["windowMinutesMonthly"] == 43200
        assert summary["effectiveLimitMonthly"] == 50
        assert summary["windowMinutesSecondary"] is None
    else:
        assert summary["usageLimitState"] == "reached"
        assert summary["windowMinutesMonthly"] is None
        assert summary["usage"]["monthlyRemainingPercent"] is None
        assert summary["windowMinutesSecondary"] == 10080
        assert summary["effectiveLimitSecondary"] == 80
        assert summary["usage"]["secondaryRemainingPercent"] == 15
        updated = await async_client.put(
            f"/api/accounts/{account.id}/usage-limit", json={"enabled": True, "percentWeekly": 90}
        )
        assert updated.status_code == 200
        refreshed = await async_client.get("/api/accounts")
        summary = next(item for item in refreshed.json()["accounts"] if item["accountId"] == account.id)
        assert summary["effectiveLimitSecondary"] == 90
        assert summary["usageLimitState"] == "available"


@pytest.mark.asyncio
async def test_accounts_list_recovers_weekly_only_primary_rate_limited_status(async_client, db_setup):
    future_reset = int((utcnow() + timedelta(days=7)).replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc_free_weekly_primary_only", "free-weekly-primary@example.com", plan_type="free")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = future_reset

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_weekly_primary_only",
            24.0,
            window="primary",
            reset_at=future_reset,
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_weekly_primary_only"]
    assert account_payload["status"] == "active"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_keeps_legacy_unknown_primary_rate_limited_until_known_window(async_client, db_setup):
    future_reset = int((utcnow() + timedelta(days=14)).replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc_free_legacy_unknown_primary", "free-legacy@example.com", plan_type="free")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = future_reset

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_legacy_unknown_primary",
            100.0,
            window="primary",
            reset_at=future_reset,
            window_minutes=None,
        )
        await usage_repo.add_entry(
            "acc_free_legacy_unknown_primary",
            24.0,
            window="secondary",
            reset_at=future_reset,
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_legacy_unknown_primary"]
    assert account_payload["status"] == "rate_limited"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_keeps_free_rate_limited_until_weekly_quota_available(async_client, db_setup):
    future_reset = int((utcnow() + timedelta(days=14)).replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc_free_monthly_without_weekly", "free-monthly-no-weekly@example.com", plan_type="free")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = future_reset

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_monthly_without_weekly",
            100.0,
            window="primary",
            reset_at=future_reset,
            window_minutes=43200,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_monthly_without_weekly"]
    assert account_payload["status"] == "rate_limited"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] is None
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] is None


@pytest.mark.asyncio
async def test_accounts_list_keeps_rate_limited_without_reset_signal(async_client, db_setup):
    account = _make_account("acc_free_rate_limited_no_reset", "free-no-reset@example.com", plan_type="free")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = None
    account.blocked_at = int(utcnow().replace(tzinfo=timezone.utc).timestamp())

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_rate_limited_no_reset",
            24.0,
            window="primary",
            window_minutes=300,
        )
        await usage_repo.add_entry(
            "acc_free_rate_limited_no_reset",
            24.0,
            window="secondary",
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_rate_limited_no_reset"]
    assert account_payload["status"] == "rate_limited"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_keeps_quota_exceeded_reset_when_ignoring_monthly_primary(async_client, db_setup):
    future_reset = int((utcnow() + timedelta(days=14)).replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc_free_quota_exceeded_monthly", "free-quota-monthly@example.com", plan_type="free")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = future_reset

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_free_quota_exceeded_monthly",
            100.0,
            window="primary",
            reset_at=future_reset,
            window_minutes=43200,
        )
        await usage_repo.add_entry(
            "acc_free_quota_exceeded_monthly",
            24.0,
            window="secondary",
            reset_at=future_reset,
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_free_quota_exceeded_monthly"]
    assert account_payload["status"] == "quota_exceeded"
    assert account_payload["usage"]["primaryRemainingPercent"] is None
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(76.0)
    assert account_payload["windowMinutesPrimary"] is None
    assert account_payload["windowMinutesSecondary"] == 10080


@pytest.mark.asyncio
async def test_accounts_list_prefers_newer_weekly_primary_over_stale_secondary(async_client, db_setup):
    now = utcnow()
    stale_reset = 1735689600
    weekly_reset = 1735862400

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_weekly_stale", "weekly-stale@example.com", plan_type="free"))
        await usage_repo.add_entry(
            "acc_weekly_stale",
            15.0,
            window="secondary",
            reset_at=stale_reset,
            window_minutes=10080,
            recorded_at=now - timedelta(days=2),
        )
        await usage_repo.add_entry(
            "acc_weekly_stale",
            80.0,
            window="primary",
            reset_at=weekly_reset,
            window_minutes=10080,
            recorded_at=now,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account = accounts["acc_weekly_stale"]
    assert account["usage"]["primaryRemainingPercent"] is None
    assert account["usage"]["secondaryRemainingPercent"] == pytest.approx(20.0)
    assert account["windowMinutesPrimary"] is None
    assert account["windowMinutesSecondary"] == 10080
    assert account["resetAtSecondary"] == _iso_utc(weekly_reset)


@pytest.mark.asyncio
async def test_accounts_list_recovers_quota_exceeded_status_from_secondary_usage(async_client, db_setup):
    expired_reset = naive_utc_to_epoch(utcnow() - timedelta(minutes=5))
    blocked_at = naive_utc_to_epoch(utcnow() - timedelta(hours=2))
    account = _make_account("acc_quota_recovered_secondary", "quota-recovered@example.com")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = expired_reset
    account.blocked_at = blocked_at

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            "acc_quota_recovered_secondary",
            42.0,
            window="secondary",
            reset_at=naive_utc_to_epoch(utcnow() + timedelta(days=1)),
            window_minutes=10080,
        )

    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    payload = response.json()
    accounts = {item["accountId"]: item for item in payload["accounts"]}

    account_payload = accounts["acc_quota_recovered_secondary"]
    assert account_payload["status"] == "active"
    assert account_payload["usage"]["secondaryRemainingPercent"] == pytest.approx(58.0)


@pytest.mark.asyncio
async def test_accounts_list_stale_rate_limited_status_recovers_after_background_reconcile(
    async_client,
    db_setup,
    monkeypatch: pytest.MonkeyPatch,
):
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.utcnow",
        lambda: datetime.fromtimestamp(now, tz=timezone.utc).replace(tzinfo=None),
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)

        await accounts_repo.upsert(_make_account("acc_stuck_status", "stuck@example.com"))
        await session.execute(
            update(Account)
            .where(Account.id == "acc_stuck_status")
            .values(
                status=AccountStatus.RATE_LIMITED,
                reset_at=past_reset,
                blocked_at=blocked_at,
                deactivation_reason=None,
            )
        )
        await session.commit()

        await usage_repo.add_entry(
            "acc_stuck_status",
            10.0,
            window="primary",
            reset_at=past_reset,
            window_minutes=300,
            recorded_at=datetime.fromtimestamp(now - 10, tz=timezone.utc).replace(tzinfo=None),
        )
        await usage_repo.add_entry(
            "acc_stuck_status",
            20.0,
            window="secondary",
            reset_at=int(now + 7200),
            window_minutes=10080,
            recorded_at=datetime.fromtimestamp(now - 10, tz=timezone.utc).replace(tzinfo=None),
        )

    stale = await async_client.get("/api/accounts")
    assert stale.status_code == 200
    stale_account = next(item for item in stale.json()["accounts"] if item["accountId"] == "acc_stuck_status")
    assert stale_account["status"] == "rate_limited"
    # The sample's reset elapsed, so the display shows the window as absent
    # even while the stale status awaits reconciliation.
    assert stale_account["usage"]["primaryRemainingPercent"] is None

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        account = await accounts_repo.get_by_id("acc_stuck_status")
        assert account is not None
        recovered = await reconcile_recoverable_account_statuses(
            accounts_repo=accounts_repo,
            usage_repo=usage_repo,
            accounts=[account],
        )
        assert recovered == 1

    reconciled = await async_client.get("/api/accounts")
    assert reconciled.status_code == 200
    reconciled_account = next(item for item in reconciled.json()["accounts"] if item["accountId"] == "acc_stuck_status")
    assert reconciled_account["status"] == "active"
    # The recovered account's only sample still has an elapsed reset; the
    # display stays absent until a fresh sample arrives.
    assert reconciled_account["usage"]["primaryRemainingPercent"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("restricted_window", "override_field"), [("primary", "percent5H"), ("secondary", "percentWeekly")]
)
async def test_combined_usage_policy_persists_and_authorizes_fresh_owner(
    async_client, db_setup, restricted_window, override_field
):
    from app.modules.usage.authorization import load_owner_authorization

    account = _make_account("combined-policy", "combined@example.test")
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(account)
        session.add_all(
            [
                UsageHistory(
                    account_id=account.id,
                    window=window,
                    window_minutes=minutes,
                    used_percent=used,
                    recorded_at=utcnow(),
                    reset_at=int(naive_utc_to_epoch(utcnow() + timedelta(hours=1))),
                )
                for window, minutes, used in [("primary", 300, 65), ("secondary", 10080, 75)]
            ]
        )
        await session.commit()
    path = f"/api/accounts/{account.id}/usage-limit"
    policy = {"enabled": True, "percent": 80, "percent5H": 70, "percentWeekly": 90}
    response = await async_client.put(path, json=policy)
    assert response.status_code == 200
    assert response.json() == {"accountId": account.id, **policy}
    summary = next(
        item for item in (await async_client.get("/api/accounts")).json()["accounts"] if item["accountId"] == account.id
    )
    assert summary["effectiveLimitPrimary"] == 70
    assert summary["effectiveLimitSecondary"] == 90
    assert summary["usageLimitState"] == "available"
    async with SessionLocal() as session:
        assert (
            await load_owner_authorization(UsageRepository(session), account.id, refresh_interval_seconds=60)
        ).allowed
    response = await async_client.put(path, json={**policy, "percentWeekly": 70})
    assert response.status_code == 200
    async with SessionLocal() as session:
        assert not (
            await load_owner_authorization(UsageRepository(session), account.id, refresh_interval_seconds=60)
        ).allowed
    # Omitting thresholds (e.g. a stale dashboard toggling only the flag) retains the newer stored values.
    disabled = await async_client.put(path, json={"enabled": False})
    assert disabled.json() == {"accountId": account.id, **policy, "enabled": False, "percentWeekly": 70}
    summary = next(
        item for item in (await async_client.get("/api/accounts")).json()["accounts"] if item["accountId"] == account.id
    )
    assert summary["usageLimitState"] == "disabled"
    removed = await async_client.put(
        path,
        json={
            "enabled": False,
            "percent": None,
            "percent5H": None,
            "percentWeekly": None,
        },
    )
    assert removed.status_code == 200
    assert removed.json()["percent5H"] is None
    standalone = await async_client.put(path, json={"enabled": True, override_field: 90})
    assert standalone.status_code == 200
    assert standalone.json()["percent"] is None
    assert (await async_client.put(path, json={"enabled": False})).status_code == 200
    reenabled = await async_client.put(path, json={"enabled": True})
    assert reenabled.status_code == 200
    assert reenabled.json()["percent"] is None
    assert reenabled.json()[override_field] == 90
    rejected = await async_client.put(path, json={"enabled": True, override_field: None})
    assert rejected.status_code == 422
    async with SessionLocal() as session:
        assert (
            await load_owner_authorization(UsageRepository(session), account.id, refresh_interval_seconds=60)
        ).allowed

    async with SessionLocal() as session:
        await session.execute(
            update(UsageHistory)
            .where(UsageHistory.account_id == account.id, UsageHistory.window != restricted_window)
            .values(used_percent=0, window_minutes=None, reset_at=None)
        )
        await session.commit()
        assert (
            await load_owner_authorization(UsageRepository(session), account.id, refresh_interval_seconds=60)
        ).allowed
    summary = next(
        item for item in (await async_client.get("/api/accounts")).json()["accounts"] if item["accountId"] == account.id
    )
    assert summary["usageLimitState"] == "available"

    async with SessionLocal() as session:
        await session.execute(
            delete(UsageHistory).where(UsageHistory.account_id == account.id, UsageHistory.window == restricted_window)
        )
        await session.commit()
        assert not (
            await load_owner_authorization(UsageRepository(session), account.id, refresh_interval_seconds=60)
        ).allowed
    summary = next(
        item for item in (await async_client.get("/api/accounts")).json()["accounts"] if item["accountId"] == account.id
    )
    assert summary["usageLimitState"] == "data_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_during_poll", [False, True])
@pytest.mark.parametrize(
    ("plan_type", "policy", "empty_rate_limit"),
    [
        ("plus", "scalar", None),
        ("free", "scalar", RateLimitPayload()),
        ("plus", "5h", RateLimitPayload()),
        ("plus", "weekly", None),
    ],
    ids=["plus-scalar-omitted", "free-scalar-empty", "plus-5h-empty", "plus-weekly-omitted"],
)
async def test_empty_poll_supersedes_usage_limit_telemetry(
    async_client,
    db_setup,
    monkeypatch,
    plan_type,
    policy,
    empty_rate_limit,
    disable_during_poll,
) -> None:
    account = _make_account("acc_empty_policy_poll", "empty-policy-poll@example.com", plan_type=plan_type)
    account.usage_limit_enabled = True
    account.usage_limit_percent = 50.0 if policy == "scalar" else None
    account.usage_limit_5h_percent = 50.0 if policy == "5h" else None
    account.usage_limit_weekly_percent = 50.0 if policy == "weekly" else None
    async with SessionLocal() as session:
        await AccountsRepository(session).upsert(account)
        usage = UsageRepository(session)
        for window, minutes in (("primary", 300), ("secondary", 10080), ("monthly", 43200)):
            await usage.add_entry(
                account.id,
                5.0,
                window=window,
                window_minutes=minutes,
                reset_at=naive_utc_to_epoch(utcnow()) + minutes * 60,
            )
    before = await async_client.get("/api/accounts")
    assert before.json()["accounts"][0]["usageLimitState"] == "available"

    async def empty_poll(**_kwargs):
        if disable_during_poll:
            disabled = await async_client.put(f"/api/accounts/{account.id}/usage-limit", json={"enabled": False})
            assert disabled.status_code == 200
        return UsagePayload(plan_type=plan_type, rate_limit=empty_rate_limit)

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", empty_poll)
    async with SessionLocal() as session:
        updater = UsageUpdater(UsageRepository(session), accounts_repo=AccountsRepository(session))
        result = await updater._refresh_account(account, usage_account_id=None)
    assert result.usage_written is (not disable_during_poll)
    after = await async_client.get("/api/accounts")
    assert after.status_code == 200
    if disable_during_poll:
        assert after.json()["accounts"][0]["usageLimitState"] == "disabled"
        assert after.json()["accounts"][0]["usage"] == before.json()["accounts"][0]["usage"]
        return
    assert after.json()["accounts"][0]["usageLimitState"] == "data_unavailable"
    for stream in (False, True):
        denied = await async_client.post(
            "/v1/responses", json={"model": "gpt-5.1", "input": "blocked", "stream": stream}
        )
        assert denied.status_code == 429
        assert denied.json()["error"]["code"] == "account_usage_limit_reached"
        assert denied.json()["error"]["type"] == "rate_limit_error"
