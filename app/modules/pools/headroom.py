from __future__ import annotations

import math
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request

from app.core.auth.dependencies import validate_dashboard_session
from app.core.balancer.tiers import account_tier
from app.core.config.settings import get_settings
from app.core.providers import normalize_provider_name
from app.core.request_locality import is_dashboard_keyless_client, is_local_request, is_unauthenticated_client_allowed
from app.core.utils.time import utcnow
from app.db.models import AccountStatus
from app.dependencies import AccountsContext, get_accounts_context
from app.modules.accounts.schemas import AccountSummary
from app.modules.pools.account_rows import (
    agent_windows,
    build_rows,
    codex_fallback_eligible,
    codex_windows,
    headroom_usable,
)
from app.modules.pools.gemini_quota import gemini_pool
from app.modules.pools.neon_pick import build_neon_pick
from app.modules.pools.pace_curve import CODEX_WEEKLY_FLOOR
from app.modules.pools.schemas import PoolSummary
from app.modules.pools.service import is_owner_push_rejected, is_owner_stale, is_pool_usable

CLIENTS = {"openai": ["codex"], "anthropic": ["claude"], "gemini": ["antigravity", "gemini"]}
_LIMITED = {AccountStatus.RATE_LIMITED.value, AccountStatus.QUOTA_EXCEEDED.value}


async def validate_headroom_access(request: Request) -> None:
    if is_local_request(request) or is_unauthenticated_client_allowed(request) or is_dashboard_keyless_client(request):
        return
    await validate_dashboard_session(request)


router = APIRouter(prefix="/api/pools", tags=["dashboard"], dependencies=[Depends(validate_headroom_access)])


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _first(summary: AccountSummary, kind: str) -> float | None:
    return next((remaining for name, remaining, _ in agent_windows(summary) if name == kind), None)


def _recovery_at(summary: AccountSummary, now: datetime) -> datetime | None:
    blocking = [reset for _, remaining, reset in agent_windows(summary) if remaining is not None and remaining <= 0]
    if summary.status in _LIMITED and summary.rate_limit_reset_at is not None:
        blocking.append(_utc(summary.rate_limit_reset_at))
    future = [reset for reset in blocking if reset is not None and reset > now]
    if len(future) != len(blocking) or not future:
        return None
    return max(future)


def _share(values: list[float]) -> float | None:
    return round(sum(values) / len(values) / 100.0, 4) if values else None


def provider_headroom(
    summaries: list[AccountSummary],
    *,
    now: datetime,
    workers_per_account: int,
    provider: str | None = None,
    background_weekly_floor_share: float = 0.05,
) -> dict:
    routable = [summary for summary in summaries if is_pool_usable(summary)]
    usable = [summary for summary in routable if headroom_usable(summary)]
    usable_ids = {summary.account_id for summary in usable}
    reauth_required = sum(1 for summary in summaries if summary.status == AccountStatus.REAUTH_REQUIRED.value)
    owner_push_rejected = sum(1 for summary in summaries if is_owner_push_rejected(summary))
    owner_stale = sum(1 for summary in summaries if is_owner_stale(summary) and not is_owner_push_rejected(summary))
    rate_limited = sum(1 for summary in summaries if summary.status in _LIMITED)
    five_hour: list[float] = []
    weekly: list[float] = []
    for summary in routable:
        limited = summary.account_id not in usable_ids
        if (reading := _first(summary, "5h")) is not None:
            five_hour.append(0.0 if limited else reading)
        if (reading := _first(summary, "weekly")) is not None:
            weekly.append(reading)
    if five_hour:
        for summary in usable:
            if _first(summary, "5h") is None:
                five_hour.append(100.0)
    capacity = sum(
        min([remaining for _, remaining, _ in agent_windows(summary) if remaining is not None] or [100.0]) / 100.0
        for summary in usable
    )
    workers = math.floor(capacity * workers_per_account)
    recoveries = [
        at for summary in routable if summary.account_id not in usable_ids and (at := _recovery_at(summary, now))
    ]
    weekly_resets = [
        reset
        for summary in routable
        for kind, _, reset in agent_windows(summary)
        if kind == "weekly" and reset is not None and reset > now
    ]
    five_hour_resets = [
        reset
        for summary in routable
        for kind, _, reset in agent_windows(summary)
        if kind == "5h" and reset is not None and reset > now
    ]
    weekly_resets_at = min(weekly_resets, default=None)
    five_hour_resets_at = min(five_hour_resets, default=None)
    resets_at = min(recoveries, default=None) or weekly_resets_at or five_hour_resets_at
    five_hour_share = _share(five_hour)
    weekly_share = _share(weekly)
    if usable:
        unhealthy_reason = None
    elif reauth_required > 0:
        unhealthy_reason = "reauth_required"
    elif owner_push_rejected > 0:
        unhealthy_reason = "owner_push_rejected"
    elif owner_stale > 0:
        unhealthy_reason = "owner_stale"
    elif rate_limited > 0:
        unhealthy_reason = "rate_limited"
    else:
        unhealthy_reason = "no_usable_accounts"
    decision_share = weekly_share
    codex_fields = {}
    fallback_eligible = bool(usable)
    if provider == "openai":
        readings = [r for s in usable if (r := codex_windows(s, now)) is not None]
        best = max(readings, key=lambda r: r[0], default=None)
        if best and best[0] < CODEX_WEEKLY_FLOOR and len(readings) != len(usable):
            best = None
        decision_share = best[0] / 100 if best else None
        codex_fields = {
            "best_usable_weekly_remaining_share": decision_share,
            "best_usable_weekly_resets_at": best[1].isoformat().replace("+00:00", "Z") if best else None,
        }
        fallback_eligible = any(codex_fallback_eligible(week, five) for week, _, five in readings)
    return {
        "accounts": len(summaries),
        "usable": len(usable),
        "reauth_required": reauth_required,
        "rate_limited": rate_limited,
        "owner_push_rejected": owner_push_rejected,
        "owner_stale": owner_stale,
        "auth_healthy": len(summaries) > 0
        and (bool(routable) or (reauth_required == 0 and owner_push_rejected == 0 and owner_stale == 0)),
        "unhealthy_reason": unhealthy_reason,
        **codex_fields,
        "fallback_eligible": fallback_eligible,
        "exhausted": not usable,
        "background_downgrade": (not usable) or (
            decision_share is not None and decision_share <= background_weekly_floor_share
        ),
        "five_hour_remaining_share": five_hour_share,
        "weekly_remaining_share": weekly_share,
        "resets_at": resets_at.isoformat().replace("+00:00", "Z") if resets_at else None,
        "resets_in_seconds": max(0, math.ceil((resets_at - now).total_seconds())) if resets_at else None,
        "weekly_resets_at": weekly_resets_at.isoformat().replace("+00:00", "Z") if weekly_resets_at else None,
        "five_hour_resets_at": five_hour_resets_at.isoformat().replace("+00:00", "Z") if five_hour_resets_at else None,
        "recommended_max_workers": max(workers, 1) if usable else 0,
        "personal_accounts": sum(1 for summary in summaries if account_tier(summary.account_id) == "personal"),
    }


def _gemini_headroom(
    pool: PoolSummary,
    *,
    now: datetime,
    workers_per_account: int,
    background_weekly_floor_share: float = 0.05,
) -> dict:
    usable = pool.eligible_accounts
    resets_at = _utc(pool.reset_at)
    capacity = (pool.headroom_percent / 100.0) if pool.headroom_percent is not None else (1.0 if usable else 0.0)
    workers = math.floor(capacity * workers_per_account) if usable else 0
    weekly_share = (
        round(pool.weekly_remaining_percent / 100.0, 4) if pool.weekly_remaining_percent is not None else None
    )
    return {
        "provider": "gemini",
        "clients": CLIENTS.get("gemini", []),
        "accounts": pool.accounts,
        "usable": usable,
        "reauth_required": 0,
        "rate_limited": 0,
        "auth_healthy": pool.unavailable_reason != "credential_unavailable",
        "unhealthy_reason": pool.unavailable_reason if usable == 0 else None,
        "fallback_eligible": usable > 0,
        "exhausted": usable == 0,
        "background_downgrade": (not usable) or (weekly_share is not None and weekly_share <= background_weekly_floor_share),
        "five_hour_remaining_share": (
            round(pool.five_hour_remaining_percent / 100.0, 4) if pool.five_hour_remaining_percent is not None else None
        ),
        "weekly_remaining_share": weekly_share,
        "resets_at": resets_at.isoformat().replace("+00:00", "Z") if resets_at else None,
        "resets_in_seconds": max(0, math.ceil((resets_at - now).total_seconds())) if resets_at else None,
        "weekly_resets_at": resets_at.isoformat().replace("+00:00", "Z") if resets_at else None,
        "five_hour_resets_at": None,
        "recommended_max_workers": max(workers, 1) if usable else 0,
        "personal_accounts": 0,
    }


def build_headroom(
    summaries: list[AccountSummary],
    *,
    now: datetime,
    workers_per_account: int,
    gemini: PoolSummary | None = None,
    background_weekly_floor_share: float = 0.05,
) -> dict:
    by_provider: dict[str, list[AccountSummary]] = {}
    for summary in summaries:
        by_provider.setdefault(normalize_provider_name(summary.provider), []).append(summary)
    pools = {
        provider: {
            "provider": provider,
            "clients": CLIENTS.get(provider, []),
            **provider_headroom(
                members,
                now=now,
                workers_per_account=workers_per_account,
                provider=provider,
                background_weekly_floor_share=background_weekly_floor_share,
            ),
        }
        for provider, members in sorted(by_provider.items())
    }
    if gemini is not None and "gemini" not in pools:
        pools["gemini"] = _gemini_headroom(
            gemini,
            now=now,
            workers_per_account=workers_per_account,
            background_weekly_floor_share=background_weekly_floor_share,
        )
    return {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "pools": dict(sorted(pools.items())),
    }


def _now() -> datetime:
    return utcnow().replace(tzinfo=timezone.utc)


def headroom_body(summaries: list[AccountSummary], now: datetime) -> dict:
    settings = get_settings()
    return build_headroom(
        summaries,
        now=now,
        workers_per_account=settings.pool_headroom_workers_per_account,
        gemini=gemini_pool(now=now),
        background_weekly_floor_share=settings.gemini_background_weekly_floor_share,
    )


@router.get("/headroom")
async def pools_headroom(
    include: str = Query(default="", max_length=64),
    task_class: str | None = Query(default=None, max_length=64),
    allow_opus: bool | None = Query(default=None),
    context: AccountsContext = Depends(get_accounts_context),
) -> dict:
    now = _now()
    summaries = await context.service.list_accounts()
    parts = {part.strip() for part in include.split(",") if part.strip()}
    body = headroom_body(summaries, now)
    if "accounts" in parts:
        body["accounts"] = build_rows(summaries, now=now)
    if "neon" in parts:
        body["neon_pick"] = build_neon_pick(summaries, now=now, task_class=task_class, allow_opus=allow_opus)
    return body


@router.get("/neon-pick")
async def pools_neon_pick(
    task_class: str | None = Query(default=None, max_length=64),
    allow_opus: bool | None = Query(default=None),
    context: AccountsContext = Depends(get_accounts_context),
) -> dict:
    return build_neon_pick(
        await context.service.list_accounts(),
        now=_now(),
        task_class=task_class,
        allow_opus=allow_opus,
    )


@router.get("/accounts")
async def pools_accounts(context: AccountsContext = Depends(get_accounts_context)) -> dict:
    now = _now()
    return {
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "accounts": build_rows(await context.service.list_accounts(), now=now),
    }
