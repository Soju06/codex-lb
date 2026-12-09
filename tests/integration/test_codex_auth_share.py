from __future__ import annotations

import base64
import json
import time
from collections.abc import Mapping

import pytest

from app.core.config.settings import get_settings
from app.modules.accounts.auth_manager import AuthManager

pytestmark = pytest.mark.integration

_KEY = "share-key-for-tests"


def _encode_jwt(payload: Mapping[str, object]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _auth_json(account_id: str, email: str, *, access_exp: int = 4_000_000_000) -> dict[str, object]:
    return {
        "tokens": {
            "idToken": _encode_jwt(
                {
                    "email": email,
                    "chatgpt_account_id": account_id,
                    "https://api.openai.com/auth": {"chatgpt_plan_type": "team"},
                }
            ),
            "accessToken": _encode_jwt(
                {"exp": access_exp, "https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
            ),
            "refreshToken": "pool-only-refresh-token",
            "accountId": account_id,
        },
    }


async def _import(async_client, account_id: str, email: str, *, access_exp: int = 4_000_000_000) -> None:
    payload = json.dumps(_auth_json(account_id, email, access_exp=access_exp))
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", payload, "application/json")},
    )
    assert response.status_code == 200


@pytest.fixture
def share_settings(monkeypatch):
    def configure(*, key: str | None = _KEY, emails: str = "shared@example.com") -> None:
        if key is None:
            monkeypatch.delenv("CODEX_LB_CODEX_AUTH_SHARE_KEY", raising=False)
        else:
            monkeypatch.setenv("CODEX_LB_CODEX_AUTH_SHARE_KEY", key)
        monkeypatch.setenv("CODEX_LB_CODEX_AUTH_SHARE_EMAILS", emails)
        get_settings.cache_clear()

    yield configure
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_auth_share_returns_auth_json_without_refresh_token(async_client, share_settings) -> None:
    share_settings()
    await _import(async_client, "acc_shared", "shared@example.com")

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "Shared@Example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    body = response.json()
    assert body["auth_mode"] == "chatgpt"
    assert body["tokens"]["refresh_token"] == ""
    assert body["tokens"]["account_id"] == "acc_shared"
    assert body["tokens"]["access_token"].startswith("header.")
    assert body["tokens"]["id_token"].startswith("header.")
    assert body["last_refresh"].endswith("Z")
    assert "pool-only-refresh-token" not in response.text


@pytest.mark.asyncio
async def test_auth_share_rejects_wrong_key(async_client, share_settings) -> None:
    share_settings()
    await _import(async_client, "acc_shared_key", "shared@example.com")

    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {_KEY}"}):
        response = await async_client.get(
            "/api/codex/auth-share", params={"email": "shared@example.com"}, headers=headers
        )
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_auth_share_hides_accounts_outside_the_list(async_client, share_settings) -> None:
    share_settings()
    await _import(async_client, "acc_private", "private@example.com")

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "private@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_auth_share_is_off_without_a_key(async_client, share_settings) -> None:
    share_settings(key=None)
    await _import(async_client, "acc_shared_off", "shared@example.com")

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "shared@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_auth_share_refreshes_a_token_due_within_a_day(async_client, share_settings, monkeypatch) -> None:
    share_settings()
    await _import(async_client, "acc_shared_due", "shared@example.com", access_exp=int(time.time()) + 3600)
    forced: list[bool] = []

    async def fake_ensure_fresh(self, account, *, force: bool = False):
        forced.append(force)
        return account

    monkeypatch.setattr(AuthManager, "ensure_fresh", fake_ensure_fresh)

    response = await async_client.get(
        "/api/codex/auth-share",
        params={"email": "shared@example.com"},
        headers={"Authorization": f"Bearer {_KEY}"},
    )

    assert response.status_code == 200
    assert forced == [True]
