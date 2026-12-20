from __future__ import annotations

import base64
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.balancer import PERMANENT_FAILURE_CODES, AccountState, select_account
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus
from app.modules.proxy._service.http_bridge.helpers import _http_bridge_session_account_active
from app.modules.proxy.account_eligibility import (
    all_accounts_require_reauthentication,
    reauth_account_is_routing_blocked,
    stored_access_token_expires_at,
)
from app.modules.proxy.load_balancer import _build_states

pytestmark = pytest.mark.unit


def _jwt(*, expires_at: int) -> str:
    def encode(payload: dict[str, object]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode({'exp': expires_at})}."


def test_stored_access_token_expiry_is_derived_from_encrypted_jwt() -> None:
    encryptor = TokenEncryptor()

    expires_at = stored_access_token_expires_at(
        encryptor.encrypt(_jwt(expires_at=1_700_000_123)),
        encryptor,
    )

    assert expires_at == 1_700_000_123.0


def test_build_states_carries_reauth_access_token_expiry() -> None:
    encryptor = TokenEncryptor()
    account = Account(
        id="reauth",
        chatgpt_account_id="chatgpt-reauth",
        email="reauth@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt(_jwt(expires_at=1_700_000_123)),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime(2026, 1, 1),
        status=AccountStatus.REAUTH_REQUIRED,
    )

    states, _ = _build_states(
        accounts=[account],
        latest_primary={},
        latest_secondary={},
        latest_monthly={},
        runtime={},
        encryptor=encryptor,
    )

    assert states[0].access_token_expires_at == 1_700_000_123.0


def test_selection_skips_expired_reauth_account() -> None:
    now = 1_700_000_000.0
    states = [
        AccountState(
            "expired",
            AccountStatus.REAUTH_REQUIRED,
            used_percent=1.0,
            access_token_expires_at=now,
        ),
        AccountState("active", AccountStatus.ACTIVE, used_percent=50.0),
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "active"


def test_all_expired_reauth_accounts_report_reauthentication() -> None:
    now = 1_700_000_000.0
    states = [
        AccountState(
            "expired-a",
            AccountStatus.REAUTH_REQUIRED,
            access_token_expires_at=now - 1,
        ),
        AccountState(
            "expired-b",
            AccountStatus.REAUTH_REQUIRED,
            access_token_expires_at=now,
        ),
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_message == "All accounts require re-authentication"


def test_http_bridge_rejects_expired_reauth_session() -> None:
    session = SimpleNamespace(
        account=SimpleNamespace(
            id="expired-bridge-owner",
            status=AccountStatus.REAUTH_REQUIRED,
        ),
        access_token_expires_at=0.0,
    )

    assert not _http_bridge_session_account_active(cast(Any, session))


@pytest.mark.parametrize(
    "raw_payload",
    [
        b'{"exp":1e309}',
        b'{"exp":-1e309}',
        b'{"exp":1e306}',
        b'{"exp":NaN}',
        b'{"exp":"' + (b"9" * 400) + b'"}',
        b'{"exp":"' + (b"9" * 5000) + b'"}',
    ],
)
def test_stored_access_token_expiry_treats_numeric_overflow_as_unknown(raw_payload: bytes) -> None:
    encryptor = TokenEncryptor()
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(raw_payload).rstrip(b"=").decode()
    token = f"{header}.{body}."

    assert stored_access_token_expires_at(encryptor.encrypt(token), encryptor) is None


def test_token_expired_reauth_account_is_routing_blocked_despite_future_jwt_exp() -> None:
    now = 1_700_000_000.0
    future_exp = now + 7 * 24 * 3600
    encryptor = TokenEncryptor()
    token_expired_reason = PERMANENT_FAILURE_CODES["token_expired"]
    refresh_only_reason = PERMANENT_FAILURE_CODES["refresh_token_expired"]

    assert reauth_account_is_routing_blocked(
        AccountStatus.REAUTH_REQUIRED,
        token_expired_reason,
        future_exp,
        now=now,
    )
    assert not reauth_account_is_routing_blocked(
        AccountStatus.REAUTH_REQUIRED,
        refresh_only_reason,
        future_exp,
        now=now,
    )

    blocked_account = Account(
        id="token-expired-reauth",
        chatgpt_account_id="chatgpt-token-expired",
        email="expired@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt(_jwt(expires_at=int(future_exp))),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime(2026, 1, 1),
        status=AccountStatus.REAUTH_REQUIRED,
        deactivation_reason=token_expired_reason,
    )
    refresh_only_account = Account(
        id="refresh-only-reauth",
        chatgpt_account_id="chatgpt-refresh-only",
        email="refresh-only@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt(_jwt(expires_at=int(future_exp))),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime(2026, 1, 1),
        status=AccountStatus.REAUTH_REQUIRED,
        deactivation_reason=refresh_only_reason,
    )

    assert all_accounts_require_reauthentication([blocked_account], encryptor, now=now)
    assert not all_accounts_require_reauthentication([refresh_only_account], encryptor, now=now)

    states, _ = _build_states(
        accounts=[blocked_account, refresh_only_account],
        latest_primary={},
        latest_secondary={},
        latest_monthly={},
        runtime={},
        now=now,
        encryptor=encryptor,
    )
    assert states[0].blocks_routing is True
    assert states[1].blocks_routing is False

    result = select_account(states, now=now)
    assert result.account is not None
    assert result.account.account_id == refresh_only_account.id

    bridge_session = SimpleNamespace(
        account=SimpleNamespace(
            id=blocked_account.id,
            status=AccountStatus.REAUTH_REQUIRED,
            deactivation_reason=token_expired_reason,
        ),
        access_token_expires_at=future_exp,
    )
    assert not _http_bridge_session_account_active(cast(Any, bridge_session))
