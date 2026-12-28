from __future__ import annotations

import time
from collections.abc import Mapping
from functools import partial

from app.core.anthropic.models import AnthropicMessageRequest
from app.core.anthropic.quota_keys import model_quota_key
from app.core.balancer import TRAFFIC_CLASS_FOREGROUND, TrafficClass
from app.core.balancer.tiers import reserve_floors
from app.core.config.settings import get_settings
from app.core.providers import ANTHROPIC_PROVIDER_NAME
from app.core.utils.time import format_reset_time
from app.db.models import Account, AccountStatus, StickySessionKind
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy import selection_refusal
from app.modules.proxy.anthropic_account_guard import (
    anthropic_session_header,
    derive_anthropic_session_material,
    hash_for_key,
    no_available_accounts_code,
    provider_label,
    quota_cooldown_code,
    sticky_prefix,
)
from app.modules.proxy.anthropic_eligibility import AnthropicEligibilityMixin
from app.modules.proxy.anthropic_selection_details import AnthropicSelectionDetails
from app.modules.proxy.anthropic_thread_anchor import thread_not_found
from app.modules.proxy.caller_policy import resolve_caller_selection_policy
from app.modules.proxy.load_balancer import LoadBalancer
from app.modules.proxy.reserve_floor import agent_eligibility, refusal_to_report, selection_passes
from app.modules.proxy.runtime_state import AccountLease, AccountLeaseKind


class AnthropicSelectionMixin(AnthropicEligibilityMixin, AnthropicSelectionDetails):
    _load_balancer: LoadBalancer

    async def _select_account(
        self,
        model: str,
        *,
        provider_name: str,
        exclude_account_ids: set[str],
        sticky_key: str | None,
        quota_key: str,
        api_key: ApiKeyData | None = None,
        traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
        lease_kind: AccountLeaseKind | None = None,
        owner_traffic: bool = False,
    ) -> tuple[Account, AccountLease | None]:
        if provider_name == ANTHROPIC_PROVIDER_NAME:
            quota_key = model_quota_key(model, quota_key)
        eligibility = await self._provider_quota_eligibility(
            provider_name, quota_key, model=model, attempted_account_ids=exclude_account_ids
        )
        if not owner_traffic:
            eligibility = agent_eligibility(eligibility)
        if provider_name == ANTHROPIC_PROVIDER_NAME and not eligibility.account_ids and eligibility.blocked_count == 0:
            if eligibility.model_ineligible_count > 0:
                raise selection_refusal.SelectionRefusal(
                    404,
                    f"No Anthropic account supports model '{model}'",
                    code="no_eligible_accounts",
                )
            async with self._repo_factory() as repos:
                has_accounts = any(
                    account.provider == provider_name for account in await repos.accounts.list_accounts()
                )
            if has_accounts:
                raise selection_refusal.SelectionRefusal(
                    429, "No selectable Anthropic account", code=no_available_accounts_code(provider_name)
                )
        if not eligibility.account_ids and eligibility.blocked_count == 0 and provider_name in {"glm", "kimi"}:
            async with self._repo_factory() as repos:
                has_no_balance = any(
                    account.provider == provider_name
                    and account.status == AccountStatus.PAUSED
                    and (account.deactivation_reason or "").startswith("balance_exhausted:")
                    for account in await repos.accounts.list_accounts()
                )
            if has_no_balance:
                raise selection_refusal.SelectionRefusal(
                    503,
                    f"No balance for {provider_label(provider_name)}; restore balance and reactivate the account.",
                    code="balance_exhausted",
                )
        if not eligibility.account_ids and eligibility.blocked_count > 0:
            reset_suffix = (
                f" Reset at {format_reset_time(eligibility.next_reset_at)}."
                if eligibility.next_reset_at is not None
                else ""
            )
            hold_suffix = (
                f" Operator holds exclude {eligibility.model_hold_count} of those accounts."
                if eligibility.model_hold_count
                else ""
            )
            weekly_suffix = (
                f" All-model weekly quota is exhausted on {eligibility.weekly_exhausted_count} of those accounts."
                if eligibility.weekly_exhausted_count
                else ""
            )
            floor_suffix = (
                " The reserve account is at its floor and kept for its owner."
                if eligibility.reserve_floor_count
                else ""
            )
            raise selection_refusal.SelectionRefusal(
                429,
                (
                    f"All {provider_label(provider_name)} accounts are cooling down "
                    f"for quota '{quota_key}'.{reset_suffix}"
                    if eligibility.cooldown_blocked_count == eligibility.blocked_count
                    else f"No {provider_label(provider_name)} accounts are currently eligible "
                    f"for quota '{quota_key}'.{weekly_suffix}{hold_suffix}{floor_suffix}{reset_suffix}"
                ),
                code=quota_cooldown_code(provider_name),
                retry_at=eligibility.next_reset_at,
            )
        app_settings = get_settings()
        caller_policy = resolve_caller_selection_policy(
            api_key, traffic_class=traffic_class, owner_traffic=owner_traffic
        )
        scoped_account_ids = caller_policy.scoped_account_ids

        hold_until_exhausted = app_settings.anthropic_sticky_hold_until_exhausted
        select = partial(
            self._load_balancer.select_account,
            model=model,
            provider=provider_name,
            exclude_account_ids=exclude_account_ids,
            ignore_primary_quota_account_ids=eligibility.paid_fallback_account_ids,
            burn_first_account_ids=eligibility.burn_first_account_ids,
            burn_first_sticky_drain=bool(eligibility.burn_first_account_ids)
            and app_settings.anthropic_fable_sticky_drain_enabled
            and not hold_until_exhausted,
            sticky_key=sticky_key,
            sticky_kind=StickySessionKind.CODEX_SESSION if sticky_key else None,
            prefer_earlier_reset_accounts=True,
            prefer_earlier_reset_window="secondary",
            routing_strategy="usage_weighted",
            budget_threshold_pct=100.0 if hold_until_exhausted else 95.0,
            headroom_reallocate=app_settings.anthropic_sticky_headroom_reallocation_enabled
            and not hold_until_exhausted,
            caller_policy=caller_policy,
            lease_kind=lease_kind,
        )
        eligible_account_ids = (
            [account_id for account_id in eligibility.account_ids if account_id in scoped_account_ids]
            if scoped_account_ids is not None
            else eligibility.account_ids
        )
        preferred = (
            [account_id for account_id in eligibility.preferred_account_ids if account_id in scoped_account_ids]
            if scoped_account_ids is not None
            else eligibility.preferred_account_ids
        )
        first_pass, *later_passes = selection_passes(list(preferred), eligible_account_ids) or [eligible_account_ids]
        selection = await select(account_ids=first_pass)
        failures = [selection]
        for account_ids in later_passes:
            if selection.account is not None:
                break
            selection = await select(account_ids=account_ids)
            failures.append(selection)
        if selection.account is None:
            selection = refusal_to_report(failures)
        if selection.account is None:
            labeled = f"No available {provider_label(provider_name)} accounts"
            raw_fallback = selection.error_message or labeled
            fallback = labeled if raw_fallback.startswith("No available accounts") else raw_fallback
            message, retry_at = await self._selection_failure_details(
                model=model,
                quota_key=quota_key,
                provider_name=provider_name,
                fallback=fallback,
                quota_reset_at=eligibility.next_reset_at,
                quota_blocked_count=eligibility.blocked_count,
                quota_candidate_count=len(eligibility.account_ids),
                quota_cooldown_blocked_count=eligibility.cooldown_blocked_count,
                quota_cooldown_reset_at=eligibility.cooldown_reset_at,
                model_hold_count=eligibility.model_hold_count,
                weekly_exhausted_count=eligibility.weekly_exhausted_count,
                selection_error_code=selection.error_code,
                selection_error_message=selection.error_message,
                selection_retry_at=int(selection.retry_at.timestamp()) if selection.retry_at is not None else None,
                selection_cooldown_count=sum(
                    1
                    for excluded in selection.excluded_accounts
                    if excluded.cooldown_until is not None and excluded.cooldown_until.timestamp() > time.time()
                ),
            )
            raise selection_refusal.SelectionRefusal(
                503,
                message,
                code=selection.error_code or no_available_accounts_code(provider_name),
                retry_at=retry_at,
            )
        return selection.account, selection.lease

    async def _require_anchor_allowed(
        self, account_id: str, model: str, *, provider_name: str, quota_key: str, api_key: ApiKeyData | None
    ) -> None:
        floored = reserve_floors()
        if account_id not in floored:
            return
        eligibility = await self._provider_quota_eligibility(provider_name, quota_key, model=model)
        if account_id not in eligibility.reserve_floor_blocks:
            try:
                _, lease = await self._select_account(
                    model,
                    provider_name=provider_name,
                    exclude_account_ids=set(floored),
                    sticky_key=None,
                    quota_key=quota_key,
                    api_key=api_key,
                    lease_kind="stream",
                )
            except selection_refusal.SelectionRefusal:
                return
            await self._load_balancer.release_account_lease(lease)
        raise thread_not_found()

    async def claim_session_route(
        self,
        *,
        session_id: str,
        model: str,
        quota_key: str,
        affinity_quota_key: str | None = None,
        provider_name: str = ANTHROPIC_PROVIDER_NAME,
        api_key: ApiKeyData | None = None,
    ) -> Account:
        sticky_quota_key = affinity_quota_key or quota_key
        sticky_key = f"{sticky_prefix(provider_name)}:{sticky_quota_key}:session:{hash_for_key(session_id)}"
        account, _ = await self._select_account(
            model,
            provider_name=provider_name,
            exclude_account_ids=set(),
            sticky_key=sticky_key,
            quota_key=quota_key,
            api_key=api_key,
            lease_kind=None,
        )
        async with self._repo_factory() as repos:
            await repos.sticky_sessions.upsert(sticky_key, account.id, kind=StickySessionKind.CODEX_SESSION)
        return account


def _anthropic_sticky_key(
    payload: AnthropicMessageRequest,
    headers: Mapping[str, str],
    *,
    quota_key: str,
) -> str | None:
    header_value = anthropic_session_header(headers)
    if header_value:
        return f"claude:{quota_key}:session:{hash_for_key(header_value)}"
    derived = derive_anthropic_session_material(payload)
    if not derived:
        return None
    return f"claude:{quota_key}:derived:{hash_for_key(derived)}"
