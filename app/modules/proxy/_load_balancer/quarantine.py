from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from typing import Any, cast

from app.core.balancer import PERMANENT_FAILURE_CODES, handle_permanent_failure, reauth_reason_blocks_routing
from app.db.models import Account, AccountStatus
from app.modules.proxy.account_cache import (
    is_account_locally_routing_unavailable,
    mark_account_routing_unavailable_pending_persist,
    propagate_account_routing_change,
)

_UNSET = object()
_ROUTING_BLOCK_UPGRADE_STATUSES = (
    AccountStatus.ACTIVE,
    AccountStatus.REAUTH_REQUIRED,
    AccountStatus.RATE_LIMITED,
    AccountStatus.QUOTA_EXCEEDED,
)


def apply_local_routing_quarantine(excluded_ids: set[str], accounts: Collection[Account]) -> None:
    """Exclude accounts quarantined locally while the routing snapshot catches up."""
    excluded_ids.update(account.id for account in accounts if is_account_locally_routing_unavailable(account.id))


def _credential_bytes_match(
    encryptor: Any,
    expected: bytes | None,
    current: bytes | None,
) -> bool:
    if expected is None or current is None:
        return expected is current
    if expected == current:
        return True
    if encryptor is not None:
        try:
            return encryptor.decrypt(expected) == encryptor.decrypt(current)
        except Exception:
            return False
    return False


def credentials_match_snapshot(
    encryptor: Any,
    snapshot: Account,
    latest: Account,
) -> bool:
    """Return whether ``latest`` still holds the exact credential generation of ``snapshot``."""
    return _credential_bytes_match(
        encryptor,
        getattr(snapshot, "refresh_token_encrypted", None),
        getattr(latest, "refresh_token_encrypted", None),
    ) and _credential_bytes_match(
        encryptor,
        getattr(snapshot, "access_token_encrypted", None),
        getattr(latest, "access_token_encrypted", None),
    )


async def read_latest_account(accounts_repo: Any, account_id: str) -> Account | None:
    """Re-read the latest persisted account row, falling back safely for repository stubs."""
    get_fresh = getattr(accounts_repo, "get_by_id_fresh", None)
    if callable(get_fresh):
        from app.modules.accounts.repository import AccountsRepository

        bound_func = getattr(get_fresh, "__func__", None)
        if bound_func is not AccountsRepository.get_by_id_fresh or getattr(accounts_repo, "_session", None) is not None:
            return await get_fresh(account_id)
    get_by_id = getattr(accounts_repo, "get_by_id", None)
    if callable(get_by_id):
        return await get_by_id(account_id)
    return None


async def eligible_routing_block_upgrade_target(
    accounts_repo: Any,
    encryptor: Any,
    snapshot: Account,
) -> Account | None:
    """Re-read ``snapshot.id`` and return it only if its credential generation matches and is upgradeable."""
    latest = await read_latest_account(accounts_repo, snapshot.id)
    if (
        latest is None
        or getattr(latest, "delete_requested_at", None) is not None
        or latest.status not in _ROUTING_BLOCK_UPGRADE_STATUSES
        or not credentials_match_snapshot(encryptor, snapshot, latest)
    ):
        return None
    return latest


def sync_account_snapshot(
    target: Account,
    source: Account,
    *,
    deactivation_reason: str | None | object = _UNSET,
) -> None:
    """Copy persisted status/credential metadata from ``source`` onto ``target``."""
    target.status = source.status
    target.deactivation_reason = (
        source.deactivation_reason if deactivation_reason is _UNSET else cast("str | None", deactivation_reason)
    )
    target.reset_at = getattr(source, "reset_at", None)
    target.blocked_at = getattr(source, "blocked_at", None)
    refresh_token_encrypted = getattr(source, "refresh_token_encrypted", None)
    if refresh_token_encrypted is not None:
        target.refresh_token_encrypted = refresh_token_encrypted


async def quarantine_permanent_failure(load_balancer: Any, account: Account, error_code: str) -> bool:
    """Publish a guarded routing quarantine before keyed-stream settlement."""
    reason = PERMANENT_FAILURE_CODES.get(error_code)
    if reason is None:
        return False
    blocks_routing = reauth_reason_blocks_routing(reason)
    allowed_statuses = (
        _ROUTING_BLOCK_UPGRADE_STATUSES if blocks_routing else (AccountStatus.ACTIVE, AccountStatus.REAUTH_REQUIRED)
    )
    if account.status not in allowed_statuses:
        return False
    lock = await load_balancer._get_account_lock(account.id)
    async with lock:
        async with load_balancer._repo_factory() as repos:
            quarantined = await repos.accounts.update_status_if_current(
                account.id,
                account.status,
                reason,
                account.reset_at,
                blocked_at=account.blocked_at,
                expected_status=account.status,
                expected_deactivation_reason=account.deactivation_reason,
                expected_reset_at=account.reset_at,
                expected_blocked_at=account.blocked_at,
                expected_refresh_token_encrypted=account.refresh_token_encrypted,
            )
            if not quarantined and blocks_routing:
                latest = await eligible_routing_block_upgrade_target(
                    repos.accounts,
                    getattr(load_balancer, "_encryptor", None),
                    account,
                )
                if latest is not None:
                    if reauth_reason_blocks_routing(latest.deactivation_reason):
                        sync_account_snapshot(account, latest)
                        quarantined = True
                    else:
                        quarantined = await repos.accounts.update_status_if_current(
                            account.id,
                            latest.status,
                            reason,
                            latest.reset_at,
                            blocked_at=latest.blocked_at,
                            expected_status=latest.status,
                            expected_deactivation_reason=latest.deactivation_reason,
                            expected_reset_at=latest.reset_at,
                            expected_blocked_at=latest.blocked_at,
                            expected_refresh_token_encrypted=latest.refresh_token_encrypted,
                        )
                        if quarantined:
                            sync_account_snapshot(account, latest, deactivation_reason=reason)
            elif quarantined:
                account.deactivation_reason = reason
        if quarantined:
            mark_account_routing_unavailable_pending_persist(
                account.id,
                refresh_token_encrypted=getattr(account, "refresh_token_encrypted", None),
                access_token_encrypted=getattr(account, "access_token_encrypted", None),
            )
            load_balancer._selection_inputs_cache.invalidate()
            await propagate_account_routing_change()
        return quarantined


async def retry_routing_block_upgrade(
    accounts_repo: Any,
    encryptor: Any,
    account: Account,
    error_code: str,
    state_status: AccountStatus,
    *,
    state_for: Callable[[Account], Any],
    persist_state_if_current: Callable[..., Awaitable[bool]],
    sync_runtime_state: Callable[[Account, Any], Any],
) -> tuple[bool, bool]:
    """Re-read and retry a routing-block upgrade if a concurrent refresh wrote a non-blocking downgrade."""
    latest = await eligible_routing_block_upgrade_target(accounts_repo, encryptor, account)
    if latest is None:
        return False, False
    if reauth_reason_blocks_routing(latest.deactivation_reason) and latest.status == state_status:
        return False, True
    retry_state = state_for(latest)
    handle_permanent_failure(retry_state, error_code)
    downgraded = await persist_state_if_current(
        accounts_repo,
        latest,
        retry_state,
        expected_refresh_token_encrypted=latest.refresh_token_encrypted,
    )
    if downgraded:
        sync_account_snapshot(account, latest)
        sync_runtime_state(account, retry_state)
    return downgraded, False
