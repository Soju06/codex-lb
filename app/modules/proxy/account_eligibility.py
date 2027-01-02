from __future__ import annotations

import math
import time
from collections.abc import Collection

from app.core.auth import token_expiry_epoch_ms
from app.core.balancer import reauth_reason_blocks_routing
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus

ROUTABLE_STATUSES = (AccountStatus.ACTIVE, AccountStatus.REAUTH_REQUIRED)
"""Statuses whose sessions keep serving requests (reauth stays routable until expiry)."""

HARD_OWNER_UNAVAILABLE_STATUSES = frozenset(
    {
        AccountStatus.PAUSED,
        AccountStatus.DEACTIVATED,
        AccountStatus.RATE_LIMITED,
        AccountStatus.QUOTA_EXCEEDED,
        AccountStatus.REAUTH_REQUIRED,
    }
)
"""Statuses a hard continuity owner can sit in while it cannot serve its thread.

Usable directly in SQL, unlike :func:`reauth_access_token_is_expired`, which
needs a decrypted token. ``REAUTH_REQUIRED`` belongs here only because every
consumer pairs the set with a long inactivity grace: an owner that has been
warning about reauthentication for hours without serving its thread is not
coming back on its own, whatever its stored token claims. Anything deciding
routability *now* must use :data:`ROUTABLE_STATUSES` plus the expiry check
instead.
"""


def stored_access_token_expires_at(
    encrypted_access_token: bytes | None,
    encryptor: TokenEncryptor,
) -> float | None:
    """Return the stored access token's JWT expiry in epoch seconds when known."""
    if not encrypted_access_token:
        return None
    try:
        access_token = encryptor.decrypt(encrypted_access_token)
    except Exception:
        return None
    try:
        expires_ms = token_expiry_epoch_ms(access_token)
        if expires_ms is None:
            return None
        expires_seconds = expires_ms / 1000.0
    except (OverflowError, ValueError):
        return None
    return expires_seconds if math.isfinite(expires_seconds) else None


def account_access_token_expires_at(account: Account, encryptor: TokenEncryptor) -> float | None:
    """Return an account snapshot's known access-token expiry."""
    encrypted_access_token = getattr(account, "access_token_encrypted", None)
    return stored_access_token_expires_at(encrypted_access_token, encryptor)


def reauth_access_token_is_expired(
    status: AccountStatus,
    access_token_expires_at: float | None,
    *,
    now: float | None = None,
) -> bool:
    """Return whether a reauthentication-warning account is known unusable."""
    return (
        status == AccountStatus.REAUTH_REQUIRED
        and access_token_expires_at is not None
        and access_token_expires_at <= (time.time() if now is None else now)
    )


def reauth_account_is_routing_blocked(
    status: AccountStatus,
    deactivation_reason: str | None,
    access_token_expires_at: float | None,
    *,
    now: float | None = None,
) -> bool:
    """Return whether a re-auth account must be excluded from new routing."""
    return status == AccountStatus.REAUTH_REQUIRED and (
        reauth_reason_blocks_routing(deactivation_reason)
        or reauth_access_token_is_expired(status, access_token_expires_at, now=now)
    )


def account_is_routing_eligible(
    status: AccountStatus,
    deactivation_reason: str | None,
    encrypted_access_token: bytes | None,
    encryptor: TokenEncryptor,
    *,
    now: float,
) -> bool:
    """Return whether stored state alone lets an account take new requests.

    Covers status, a blocking re-auth reason and known token expiry. Quota,
    cooldown, concurrency and request-specific filters are left to selection.
    """
    if status not in ROUTABLE_STATUSES or reauth_reason_blocks_routing(deactivation_reason):
        return False
    if status != AccountStatus.REAUTH_REQUIRED:
        return True
    expires_at = stored_access_token_expires_at(encrypted_access_token, encryptor)
    return not reauth_access_token_is_expired(status, expires_at, now=now)


def all_accounts_require_reauthentication(
    accounts: Collection[Account],
    encryptor: TokenEncryptor,
    *,
    now: float,
) -> bool:
    """Return whether every candidate is reauthentication-blocked by known expiry.

    ``now`` is the caller's epoch clock sample (the balancer passes
    ``self._clock.time()``) so selection never mixes clock domains.
    """
    return bool(accounts) and all(
        reauth_account_is_routing_blocked(
            account.status,
            account.deactivation_reason,
            account_access_token_expires_at(account, encryptor),
            now=now,
        )
        for account in accounts
    )
