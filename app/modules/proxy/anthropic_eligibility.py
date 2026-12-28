from __future__ import annotations

from collections.abc import Collection

from app.core.anthropic.extra_usage import EXTRA_USAGE_QUOTA_KEY as _ANTHROPIC_EXTRA_USAGE_QUOTA_KEY
from app.core.anthropic.extra_usage import extra_usage_blocked
from app.core.anthropic.model_registry import get_anthropic_model_registry
from app.core.anthropic.quota_keys import model_quota_key
from app.core.balancer.exclusions import active_model_exclusions
from app.core.config.settings import get_settings
from app.core.model_aliases import resolve_model
from app.core.providers import ANTHROPIC_PROVIDER_NAME
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.accounts.credits import (
    CREDITS_USAGE_WINDOW,
    OPENROUTER_PROVIDER_NAME,
    credits_exhausted,
    window_from_usage,
)
from app.modules.proxy import limit_backoff, quota_cooldown_store
from app.modules.proxy.anthropic_account_guard import count_tokens_quota_key, is_fable_model
from app.modules.proxy.load_balancer import selectable_accounts
from app.modules.proxy.quota_eligibility_cache import AnthropicQuotaEligibility, get_quota_eligibility_cache
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.proxy.request_policy import resolve_model_alias
from app.modules.proxy.reserve_floor import floor_block

_ANTHROPIC_FABLE_ACCESS_QUOTA_KEY = "anthropic_fable_access"
_ANTHROPIC_FABLE_ACCESS_WINDOW = "primary"
_ANTHROPIC_FABLE_SCOPED_WEEKLY_QUOTA_KEY = "anthropic_fable_scoped_weekly"
_ANTHROPIC_FABLE_SCOPED_WEEKLY_WINDOW = "primary"
_FABLE_SCOPED_FRESH_SECONDS = 21600


class AnthropicEligibilityMixin:
    _repo_factory: ProxyRepoFactory

    async def _provider_quota_eligibility(
        self,
        provider_name: str,
        quota_key: str,
        *,
        model: str | None = None,
        attempted_account_ids: Collection[str] = (),
    ) -> AnthropicQuotaEligibility:
        if provider_name == ANTHROPIC_PROVIDER_NAME:
            quota_key = model_quota_key(model, quota_key)
        if provider_name == OPENROUTER_PROVIDER_NAME:
            return await self._openrouter_credit_eligibility()
        quota_as_of = utcnow()
        now = naive_utc_to_epoch(quota_as_of)
        cache = get_quota_eligibility_cache()
        key = (provider_name, quota_key, model)
        cached = cache.get(key, now=now, attempted_account_ids=attempted_account_ids)
        if cached is not None:
            return cached
        gen = cache.generation
        settings = get_settings()
        fable_routing = provider_name == ANTHROPIC_PROVIDER_NAME and settings.anthropic_fable_routing_enabled
        extra_usage_gate = provider_name == ANTHROPIC_PROVIDER_NAME and quota_key != count_tokens_quota_key(
            provider_name
        )
        async with self._repo_factory() as repos:
            provider_accounts = [
                account for account in await repos.accounts.list_accounts() if account.provider.lower() == provider_name
            ]
            selectable = selectable_accounts(provider_accounts)
            model_ineligible_count = 0
            if provider_name == ANTHROPIC_PROVIDER_NAME and model:
                resolved_model = resolve_model(resolve_model_alias(model) or model)
                anthropic_registry = get_anthropic_model_registry()
                before_count = len(selectable)
                selectable = [
                    account
                    for account in selectable
                    if anthropic_registry.is_account_eligible_for_model(account.id, resolved_model)
                ]
                model_ineligible_count = before_count - len(selectable)
            account_ids = [account.id for account in selectable]
            request_quota_cooldowns = await quota_cooldown_store.latest(
                repos.additional_usage, quota_key, account_ids, seat_wide=extra_usage_gate
            )
            extra_usage_tripwires: dict[str, AdditionalUsageHistory] = {}
            if extra_usage_gate:
                extra_usage_tripwires = await repos.additional_usage.latest_by_account(
                    _ANTHROPIC_EXTRA_USAGE_QUOTA_KEY,
                    quota_cooldown_store.COOLDOWN_WINDOW,
                    account_ids=account_ids,
                )
            primary_usage: dict[str, UsageHistory] = {}
            primary_exhaustion: dict[str, int] = {}
            primary_headroom_recorded_at: dict[str, int] = {}
            credit_enabled_exhausted_account_ids: frozenset[str] = frozenset()
            if extra_usage_gate:
                primary_usage = await repos.usage.latest_by_account(window="primary", account_ids=account_ids)
                primary_headroom_recorded_at = {
                    account_id: naive_utc_to_epoch(entry.recorded_at)
                    for account_id, entry in primary_usage.items()
                    if entry.used_percent is not None and float(entry.used_percent) < 100.0
                }
                primary_exhaustion = {
                    account_id: int(entry.reset_at)
                    for account_id, entry in primary_usage.items()
                    if entry.used_percent is not None
                    and float(entry.used_percent) >= 100.0
                    and entry.reset_at is not None
                    and int(entry.reset_at) > now
                }
                credit_enabled_exhausted_account_ids = frozenset(
                    account_id
                    for account_id, entry in primary_usage.items()
                    if account_id in primary_exhaustion
                    and (
                        entry.credits_unlimited is True
                        or (
                            entry.credits_has is True
                            and entry.credits_balance is not None
                            and float(entry.credits_balance) > 0.0
                        )
                    )
                )
            weekly_usage_used_percent: dict[str, float] = {}
            secondary_exhaustion: dict[str, int | None] = {}
            secondary_usage: dict[str, UsageHistory] = {}
            if extra_usage_gate or fable_routing:
                secondary_usage = await repos.usage.latest_by_account(window="secondary", account_ids=account_ids)
                weekly_usage_used_percent = {
                    account_id: float(entry.used_percent) for account_id, entry in secondary_usage.items()
                }
                secondary_exhaustion = {
                    account_id: int(entry.reset_at) if entry.reset_at is not None else None
                    for account_id, entry in secondary_usage.items()
                    if entry.used_percent is not None
                    and float(entry.used_percent) >= 100.0
                    and (entry.reset_at is None or int(entry.reset_at) > now)
                }
            extra_usage_blocks = {
                account_id: tripwire.reset_at
                for account_id, tripwire in extra_usage_tripwires.items()
                if extra_usage_blocked(
                    tripwire,
                    primary_usage.get(account_id),
                    secondary_usage.get(account_id),
                    now=quota_as_of,
                    route_paid_extra=settings.anthropic_route_to_extra_usage,
                )
            }
            reserve_floor_blocks = {
                account_id: block.until
                for account_id in account_ids
                if extra_usage_gate
                and (
                    block := floor_block(
                        account_id, (primary_usage.get(account_id), secondary_usage.get(account_id)), now=now
                    )
                )
            }
            fable_access_markers: dict[str, tuple[float, int | None]] = {}
            fable_scoped_markers: dict[str, tuple[float, int | None, int]] = {}
            if fable_routing:
                fable_access = await repos.additional_usage.latest_by_account(
                    _ANTHROPIC_FABLE_ACCESS_QUOTA_KEY,
                    _ANTHROPIC_FABLE_ACCESS_WINDOW,
                    account_ids=account_ids,
                )
                fable_access_markers = {
                    account_id: (float(entry.used_percent), entry.reset_at)
                    for account_id, entry in fable_access.items()
                }
                fable_scoped = await repos.additional_usage.latest_by_account(
                    _ANTHROPIC_FABLE_SCOPED_WEEKLY_QUOTA_KEY,
                    _ANTHROPIC_FABLE_SCOPED_WEEKLY_WINDOW,
                    account_ids=account_ids,
                )
                if is_fable_model(model):
                    for account_id in account_ids:
                        if block := floor_block(account_id, (fable_scoped.get(account_id),), now=now):
                            reserve_floor_blocks[account_id] = block.until
                fable_scoped_markers = {
                    account_id: (
                        float(entry.used_percent),
                        entry.reset_at,
                        naive_utc_to_epoch(entry.recorded_at),
                    )
                    for account_id, entry in fable_scoped.items()
                }

        fable_request = fable_routing and is_fable_model(model)
        model_holds = active_model_exclusions(resolve_model_alias(model), now) if fable_request else {}
        threshold = settings.anthropic_fable_weekly_max_used_percent if fable_routing else 0.0
        scoped_threshold = settings.anthropic_fable_scoped_max_used_percent if fable_routing else 0.0

        def _weekly_used(account_id: str) -> float:
            return weekly_usage_used_percent.get(account_id, 0.0)

        def _fresh_scoped_percent(account_id: str) -> float | None:
            marker = fable_scoped_markers.get(account_id)
            if marker is None:
                return None
            scoped_used_percent, _scoped_reset_at, recorded_epoch = marker
            if now - recorded_epoch >= _FABLE_SCOPED_FRESH_SECONDS:
                return None
            return scoped_used_percent

        def _has_fresh_capable_fable_marker(account_id: str) -> bool:
            marker = fable_access_markers.get(account_id)
            if marker is None:
                return False
            marker_used_percent, marker_reset_at = marker
            if marker_used_percent >= 100.0:
                return False
            return marker_reset_at is None or marker_reset_at > now

        model_scope_account_ids = account_ids
        preferred_fable_account_ids: frozenset[str] = frozenset()
        if fable_request:
            model_scope_account_ids = []
            preferred_ids: set[str] = set()
            for account_id in account_ids:
                scoped_percent = _fresh_scoped_percent(account_id)
                model_scope_account_ids.append(account_id)
                if (
                    scoped_percent is not None
                    or _weekly_used(account_id) < threshold
                    or _has_fresh_capable_fable_marker(account_id)
                ):
                    preferred_ids.add(account_id)
            preferred_fable_account_ids = frozenset(preferred_ids)

        eligible_ids: list[str] = []
        blocked_reset_by_account_id: dict[str, int] = {}
        blocked_count = 0
        model_hold_count = 0
        weekly_exhausted_count = 0
        request_quota_blocked_account_ids: set[str] = set()
        route_paid_extra = settings.anthropic_route_to_extra_usage

        for account_id in model_scope_account_ids:
            if account_id in model_holds:
                model_hold_count += 1
                blocked_count += 1
                blocked_reset_by_account_id[account_id] = int(model_holds[account_id])
                continue
            held = limit_backoff.hold_until(
                account_id, request_quota_cooldowns.get(account_id), now, primary_headroom_recorded_at.get(account_id)
            )
            if held is not None:
                blocked_count += 1
                request_quota_blocked_account_ids.add(account_id)
                blocked_reset_by_account_id[account_id] = held
                continue
            if extra_usage_gate and not route_paid_extra and account_id in secondary_exhaustion:
                blocked_count += 1
                if fable_request:
                    weekly_exhausted_count += 1
                weekly_reset = secondary_exhaustion[account_id]
                if weekly_reset is not None:
                    blocked_reset_by_account_id[account_id] = int(weekly_reset)
                continue
            tripwire_reset = extra_usage_blocks.get(account_id)
            if tripwire_reset is not None:
                blocked_count += 1
                blocked_reset_by_account_id[account_id] = tripwire_reset
                continue
            eligible_ids.append(account_id)

        pool_primary_exhausted = bool(model_scope_account_ids) and all(
            account_id in primary_exhaustion for account_id in model_scope_account_ids
        )
        paid_fallback_account_ids: frozenset[str] = frozenset()
        if not eligible_ids and pool_primary_exhausted and settings.anthropic_route_to_extra_usage:
            paid_candidates = [
                account_id
                for account_id in model_scope_account_ids
                if account_id in credit_enabled_exhausted_account_ids
                and account_id not in model_holds
                and account_id not in request_quota_blocked_account_ids
                and account_id not in secondary_exhaustion
            ]
            eligible_ids = paid_candidates
            paid_fallback_account_ids = frozenset(paid_candidates)
            blocked_count -= len(eligible_ids)
            for account_id in eligible_ids:
                blocked_reset_by_account_id.pop(account_id, None)

        burn_first_account_ids: frozenset[str] = frozenset()
        if fable_routing and settings.anthropic_fable_burn_first_enabled and not fable_request and eligible_ids:

            def _is_over_fable_threshold(account_id: str) -> bool:
                scoped_percent = _fresh_scoped_percent(account_id)
                if scoped_percent is not None:
                    return scoped_percent >= scoped_threshold
                return _weekly_used(account_id) >= threshold

            burn_first_account_ids = frozenset(
                account_id for account_id in eligible_ids if _is_over_fable_threshold(account_id)
            )

        cooling_account_ids = request_quota_blocked_account_ids - set(eligible_ids)
        cooldown_resets = [
            blocked_reset_by_account_id[account_id]
            for account_id in cooling_account_ids
            if account_id in blocked_reset_by_account_id
        ]
        return cache.store_and_filter(
            key,
            AnthropicQuotaEligibility(
                account_ids=eligible_ids,
                preferred_account_ids=tuple(
                    account_id for account_id in eligible_ids if account_id in preferred_fable_account_ids
                ),
                blocked_count=blocked_count,
                next_reset_at=min(blocked_reset_by_account_id.values()) if blocked_reset_by_account_id else None,
                cooldown_blocked_count=len(cooling_account_ids),
                cooldown_reset_at=min(cooldown_resets) if cooldown_resets else None,
                model_hold_count=model_hold_count,
                model_ineligible_count=model_ineligible_count,
                weekly_exhausted_count=weekly_exhausted_count,
                paid_fallback_account_ids=paid_fallback_account_ids,
                burn_first_account_ids=burn_first_account_ids,
                reserve_floor_blocks=reserve_floor_blocks,
            ),
            gen,
            attempted_account_ids,
        )

    async def _openrouter_credit_eligibility(self) -> AnthropicQuotaEligibility:
        async with self._repo_factory() as repos:
            provider_accounts = [
                account
                for account in await repos.accounts.list_accounts()
                if account.provider.lower() == OPENROUTER_PROVIDER_NAME
            ]
            selectable = selectable_accounts(provider_accounts)
            account_ids = [account.id for account in selectable]
            credits_usage = await repos.usage.latest_by_account(
                window=CREDITS_USAGE_WINDOW,
                account_ids=account_ids,
            )
            eligible: list[str] = []
            blocked = 0
            for account in selectable:
                if account.status == AccountStatus.QUOTA_EXCEEDED:
                    blocked += 1
                    continue
                window = window_from_usage(credits_usage.get(account.id))
                if window is not None and credits_exhausted(window):
                    blocked += 1
                    continue
                eligible.append(account.id)
            return AnthropicQuotaEligibility(account_ids=eligible, blocked_count=blocked)
