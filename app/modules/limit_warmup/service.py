from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import AsyncContextManager, Callable, Protocol

from app.core import usage as usage_core
from app.core.auth.refresh import RefreshError
from app.core.clients.proxy import UpstreamProxyRouteTrace, override_stream_timeouts, stream_responses
from app.core.crypto import TokenEncryptor
from app.core.openai.model_registry import get_model_registry
from app.core.openai.models import OpenAIError, ResponseUsage
from app.core.openai.parsing import parse_sse_event
from app.core.openai.requests import ResponsesRequest
from app.core.plan_types import account_plan_matches_allowed, normalize_account_plan_type
from app.core.resilience.toggles import bind_resilience_toggles
from app.core.upstream_proxy import ResolvedUpstreamRoute, UpstreamProxyRouteError, resolve_upstream_route
from app.core.usage.pricing import get_pricing_for_model
from app.core.usage.refresh_policy import USAGE_REFRESH_INTERVAL_SECONDS
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import Account, AccountLimitWarmup, AccountStatus, DashboardSettings, UsageHistory
from app.db.snapshot import clone_row
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.repository import AccountsRepository
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind, load_owner_authorization
from app.modules.usage.mappers import evaluate_account_usage_limit, usage_history_to_window_row
from app.modules.usage.repository import UsageRepository

logger = logging.getLogger(__name__)

LIMIT_WARMUP_SOURCE = "limit_warmup"
LIMIT_WARMUP_REQUEST_KIND = "warmup"
_DEFAULT_WARMUP_INSTRUCTIONS = "Reply with OK only."
_DEFAULT_WARMUP_PROMPT = "Say OK."
_WARMUP_PROMPT_CHOICES_PREFIX = "choices:"
_TERMINAL_ERROR_EVENTS = {"response.failed", "response.incomplete", "error"}
_QUOTA_ERROR_CODES = {"insufficient_quota", "quota_exceeded", "rate_limit_exceeded", "usage_limit_reached"}
_MAX_CONCURRENT_WARMUP_SENDS = 4
_ROLLING_WINDOW_SECONDS = 300 * 60
_SHORT_WINDOW_MAX_MINUTES = 24 * 60
_STAGGER_SLOT_GRACE_SECONDS = 60
_SLIDING_RESET_TOLERANCE_SECONDS = 30
_IDLE_PRIMARY_WINDOW = "primary_idle"
# Minimum reset_at forward jump (in seconds) to confirm a real quota window reset.
# Upstream timestamp jitter under 60 seconds must not trigger a warm-up.
RESET_CONFIRMED_MIN_JUMP_SECONDS = 60
# Persist the upstream value, but treat any same-window jitter (< 60s) as the
# same reset across recovery searches and attempt claims without blocking a 60s jump.
RESET_AT_JITTER_TOLERANCE_SECONDS = RESET_CONFIRMED_MIN_JUMP_SECONDS - 1


@dataclass(frozen=True, slots=True)
class UsageResetEvidence:
    before: UsageHistory
    after: UsageHistory


@dataclass(frozen=True, slots=True)
class LimitWarmupSendResult:
    request_id: str
    success: bool
    latency_ms: int
    usage: ResponseUsage | None = None
    error_code: str | None = None
    error_message: str | None = None
    upstream_proxy_route_mode: str | None = None
    upstream_proxy_pool_id: str | None = None
    upstream_proxy_endpoint_id: str | None = None
    upstream_proxy_fallback_used: bool | None = None
    upstream_proxy_fail_closed_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LimitWarmupSendOutcome:
    attempt: AccountLimitWarmup
    account: Account
    model: str
    result: LimitWarmupSendResult | None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class _LimitWarmupAuthorization:
    account: Account | None
    decision: OwnerAuthorization


class LimitWarmupSender(Protocol):
    async def send(self, account: Account, *, model: str, prompt: str) -> LimitWarmupSendResult: ...


class LimitWarmupAttemptsRepository(Protocol):
    async def latest_by_account(self, account_ids: list[str]) -> dict[str, AccountLimitWarmup]: ...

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
    ) -> AccountLimitWarmup | None: ...

    async def complete_attempt(
        self,
        attempt_id: int,
        *,
        status: str,
        completed_at,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> AccountLimitWarmup | None: ...


class LimitWarmupRequestLogRepository(Protocol):
    async def add_log(
        self,
        *,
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
    ) -> object: ...


class StreamingLimitWarmupSender:
    def __init__(
        self,
        accounts_repo: AccountsRepository,
        *,
        accounts_repo_factory: Callable[[], AsyncContextManager[AccountsRepository]] | None = None,
    ) -> None:
        self._accounts_repo = accounts_repo
        self._accounts_repo_factory = accounts_repo_factory
        self._auth_manager = AuthManager(accounts_repo)
        self._encryptor = TokenEncryptor()
        self._auth_lock = asyncio.Lock()

    async def send(self, account: Account, *, model: str, prompt: str) -> LimitWarmupSendResult:
        request_id = str(uuid.uuid4())
        started = time.monotonic()
        try:
            async with self._auth_lock:
                fresh_account = await self._ensure_fresh(account)
                if (
                    fresh_account is None
                    or not _account_is_safe_candidate(fresh_account)
                    or not fresh_account.limit_warmup_enabled
                ):
                    if fresh_account is None:
                        error_message = "Account no longer exists"
                    elif not fresh_account.limit_warmup_enabled:
                        error_message = "Limit warm-up is disabled for this account"
                    else:
                        error_message = f"Account status is {fresh_account.status.value}"
                    return LimitWarmupSendResult(
                        request_id=request_id,
                        success=False,
                        latency_ms=_elapsed_ms(started),
                        error_code="account_not_active",
                        error_message=error_message,
                    )
        except RefreshError as exc:
            return LimitWarmupSendResult(
                request_id=request_id,
                success=False,
                latency_ms=_elapsed_ms(started),
                error_code=f"auth_refresh_{exc.code}",
                error_message=exc.message,
            )

        try:
            route = await self._resolve_upstream_route(fresh_account)
        except UpstreamProxyRouteError as exc:
            return LimitWarmupSendResult(
                request_id=request_id,
                success=False,
                latency_ms=_elapsed_ms(started),
                error_code="upstream_proxy_unavailable",
                error_message=f"Upstream proxy route unavailable: {exc.reason}",
                upstream_proxy_fail_closed_reason=exc.reason,
            )

        try:
            authorization = await self._load_fresh_usage_authorization(fresh_account.id)
        except Exception:
            logger.warning(
                "Final limit warm-up usage authorization failed closed",
                extra={"account_id": fresh_account.id},
                exc_info=True,
            )
            authorization = _LimitWarmupAuthorization(
                account=None, decision=OwnerAuthorization(OwnerAuthorizationKind.AUTHORIZATION_FAILED)
            )
        if authorization.decision.kind is OwnerAuthorizationKind.AUTHORIZATION_FAILED:
            return LimitWarmupSendResult(
                request_id=request_id,
                success=False,
                latency_ms=_elapsed_ms(started),
                error_code="account_usage_limit_authorization_failed",
                error_message="Account usage-limit authorization failed",
            )
        fresh_account = authorization.account
        if (
            fresh_account is None
            or not _account_is_safe_candidate(fresh_account)
            or not fresh_account.limit_warmup_enabled
        ):
            if fresh_account is None:
                error_message = "Account no longer exists"
            elif not fresh_account.limit_warmup_enabled:
                error_message = "Limit warm-up is disabled for this account"
            else:
                error_message = f"Account status is {fresh_account.status.value}"
            return LimitWarmupSendResult(
                request_id=request_id,
                success=False,
                latency_ms=_elapsed_ms(started),
                error_code="account_not_active",
                error_message=error_message,
            )
        if authorization.decision.kind is OwnerAuthorizationKind.USAGE_POLICY_BLOCKED:
            return LimitWarmupSendResult(
                request_id=request_id,
                success=False,
                latency_ms=_elapsed_ms(started),
                error_code="account_usage_limit_reached",
                error_message="Account usage limit reached or usage data unavailable",
            )

        access_token = self._encryptor.decrypt(fresh_account.access_token_encrypted)
        chatgpt_account_id = fresh_account.chatgpt_account_id
        payload = ResponsesRequest.model_validate(
            {
                "model": model,
                "instructions": _DEFAULT_WARMUP_INSTRUCTIONS,
                "input": prompt,
                "tools": [],
                "parallel_tool_calls": False,
                "stream": True,
                "store": False,
                "max_output_tokens": 4,
            }
        )
        headers = {
            "x-request-id": request_id,
        }
        usage: ResponseUsage | None = None
        route_trace = UpstreamProxyRouteTrace()
        with override_stream_timeouts(
            connect_timeout_seconds=5.0,
            idle_timeout_seconds=10.0,
            total_timeout_seconds=30.0,
        ):
            async for event_block in stream_responses(
                payload,
                headers,
                access_token,
                chatgpt_account_id,
                upstream_stream_transport_override="http",
                route=route,
                route_trace=route_trace,
                allow_direct_egress=route is None,
                codex_lb_account_id=fresh_account.id,
            ):
                event = parse_sse_event(event_block)
                if event is None:
                    continue
                if event.response is not None and event.response.usage is not None:
                    usage = event.response.usage
                if event.type == "response.completed":
                    return LimitWarmupSendResult(
                        request_id=request_id,
                        success=True,
                        latency_ms=_elapsed_ms(started),
                        usage=usage,
                        upstream_proxy_route_mode=route_trace.mode,
                        upstream_proxy_pool_id=route_trace.pool_id,
                        upstream_proxy_endpoint_id=route_trace.endpoint_id,
                        upstream_proxy_fallback_used=route_trace.fallback_used,
                    )
                if event.type in _TERMINAL_ERROR_EVENTS:
                    error = _event_error(event.error, event.response.error if event.response is not None else None)
                    return LimitWarmupSendResult(
                        request_id=request_id,
                        success=False,
                        latency_ms=_elapsed_ms(started),
                        usage=usage,
                        error_code=error.code or event.type,
                        error_message=error.message or event.type,
                        upstream_proxy_route_mode=route_trace.mode,
                        upstream_proxy_pool_id=route_trace.pool_id,
                        upstream_proxy_endpoint_id=route_trace.endpoint_id,
                        upstream_proxy_fallback_used=route_trace.fallback_used,
                    )

        return LimitWarmupSendResult(
            request_id=request_id,
            success=False,
            latency_ms=_elapsed_ms(started),
            usage=usage,
            error_code="stream_incomplete",
            error_message="Warm-up stream ended without a terminal event",
            upstream_proxy_route_mode=route_trace.mode,
            upstream_proxy_pool_id=route_trace.pool_id,
            upstream_proxy_endpoint_id=route_trace.endpoint_id,
            upstream_proxy_fallback_used=route_trace.fallback_used,
        )

    async def _ensure_fresh(self, account: Account) -> Account | None:
        if self._accounts_repo_factory is None:
            current = await self._accounts_repo.get_by_id_fresh(account.id)
            if current is None or not _account_is_safe_candidate(current) or not current.limit_warmup_enabled:
                return current
            await self._auth_manager.ensure_fresh(current)
            return await self._accounts_repo.get_by_id_fresh(account.id)
        async with self._accounts_repo_factory() as accounts_repo:
            current = await accounts_repo.get_by_id_fresh(account.id)
            if current is None or not _account_is_safe_candidate(current) or not current.limit_warmup_enabled:
                return current
            await AuthManager(
                accounts_repo,
                refresh_repo_factory=self._accounts_repo_factory,
            ).ensure_fresh(current)
        async with self._accounts_repo_factory() as accounts_repo:
            return await accounts_repo.get_by_id_fresh(account.id)

    async def _load_fresh_usage_authorization(self, account_id: str) -> _LimitWarmupAuthorization:
        if self._accounts_repo_factory is None:
            return await self._load_usage_authorization(self._accounts_repo, account_id)
        async with self._accounts_repo_factory() as accounts_repo:
            return await self._load_usage_authorization(accounts_repo, account_id)

    @staticmethod
    async def _load_usage_authorization(
        accounts_repo: AccountsRepository,
        account_id: str,
    ) -> _LimitWarmupAuthorization:
        account = await accounts_repo.get_by_id_fresh(account_id)
        if account is None or account.status != AccountStatus.ACTIVE:
            return _LimitWarmupAuthorization(
                account=account,
                decision=OwnerAuthorization(
                    OwnerAuthorizationKind.OWNER_UNAVAILABLE,
                    owner_status=account.status if account is not None else None,
                ),
            )
        decision = await load_owner_authorization(
            UsageRepository(accounts_repo.session),
            account_id,
            refresh_interval_seconds=USAGE_REFRESH_INTERVAL_SECONDS,
            require_active=True,
        )
        snapshot = decision.snapshot
        if snapshot is None:
            return _LimitWarmupAuthorization(account=None, decision=decision)
        account = clone_row(account)
        account.status = snapshot.status
        account.plan_type = snapshot.plan_type
        account.usage_limit_enabled = snapshot.enabled
        account.usage_limit_percent = snapshot.limit_percent
        account.usage_limit_weekly_percent = snapshot.limit_weekly_percent
        account.usage_limit_5h_percent = snapshot.limit_5h_percent
        return _LimitWarmupAuthorization(account=account, decision=decision)

    async def _resolve_upstream_route(self, account: Account) -> ResolvedUpstreamRoute | None:
        if self._accounts_repo_factory is not None:
            async with self._accounts_repo_factory() as accounts_repo:
                return await resolve_upstream_route(
                    accounts_repo.session,
                    account_id=account.id,
                    operation="limit_warmup",
                    scope="account",
                    encryptor=self._encryptor,
                )
        return await resolve_upstream_route(
            self._accounts_repo.session,
            account_id=account.id,
            operation="limit_warmup",
            scope="account",
            encryptor=self._encryptor,
        )


class LimitWarmupService:
    def __init__(
        self,
        warmup_repo: LimitWarmupAttemptsRepository,
        request_logs_repo: LimitWarmupRequestLogRepository,
        *,
        sender: LimitWarmupSender | None = None,
    ) -> None:
        self._warmup_repo = warmup_repo
        self._request_logs_repo = request_logs_repo
        self._sender = sender

    async def run_after_usage_refresh(
        self,
        *,
        accounts: list[Account],
        stagger_accounts: list[Account] | None = None,
        settings: DashboardSettings,
        before_primary: dict[str, UsageHistory],
        before_secondary: dict[str, UsageHistory],
        after_primary: dict[str, UsageHistory],
        after_secondary: dict[str, UsageHistory],
        usage_limit_secondary: dict[str, UsageHistory] | None = None,
        usage_limit_monthly: dict[str, UsageHistory] | None = None,
        previous_plan_types: dict[str, str | None] | None = None,
        refresh_started_at: datetime | None = None,
        usage_refresh_interval_seconds: int = _STAGGER_SLOT_GRACE_SECONDS,
        reset_evidence: dict[tuple[str, str], UsageResetEvidence] | None = None,
        usage_written: bool = True,
    ) -> None:
        if not settings.limit_warmup_enabled:
            return
        # C2-3 resilience toggles: bound before the warmup fan-out so the
        # upstream probes gate their breaker on the dashboard value.
        bind_resilience_toggles(settings)
        selected_windows = selected_warmup_windows(settings.limit_warmup_windows)
        if not selected_windows:
            return

        account_ids = [account.id for account in accounts]
        latest_attempts = await self._warmup_repo.latest_by_account(account_ids)
        sender = self._sender
        if sender is None:
            raise RuntimeError("LimitWarmupService requires a sender")
        send_tasks: dict[asyncio.Task[LimitWarmupSendOutcome], AccountLimitWarmup] = {}
        send_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_WARMUP_SENDS)
        stagger_source = accounts if stagger_accounts is None else stagger_accounts
        staggered_accounts = [
            account
            for account in stagger_source
            if _account_is_safe_candidate(account)
            and account.limit_warmup_enabled
            and is_short_window_primary_sample(
                account.id,
                primary=after_primary,
                secondary=after_secondary,
            )
            is not False
        ]
        now = utcnow()

        for account in accounts:
            if not _account_is_safe_candidate(account):
                continue
            if not account.limit_warmup_enabled:
                continue
            limit_state = evaluate_account_usage_limit(
                account,
                primary=after_primary.get(account.id),
                secondary=None if usage_limit_secondary is None else usage_limit_secondary.get(account.id),
                monthly=None if usage_limit_monthly is None else usage_limit_monthly.get(account.id),
                now=now,
                refresh_interval_seconds=usage_refresh_interval_seconds,
            )
            if limit_state.blocks_account_use:
                continue
            latest_attempt = latest_attempts.get(account.id)

            windows_to_evaluate = list(selected_windows)
            if usage_written and settings.limit_warmup_staggered_idle_enabled and "primary" not in windows_to_evaluate:
                windows_to_evaluate.append("primary")
            for window in windows_to_evaluate:
                candidate = None
                if window in selected_windows:
                    candidate = _build_candidate(
                        account=account,
                        window=window,
                        before_primary=before_primary,
                        before_secondary=before_secondary,
                        after_primary=after_primary,
                        after_secondary=after_secondary,
                        exhausted_threshold_percent=settings.limit_warmup_exhausted_threshold_percent,
                        min_available_percent=settings.limit_warmup_min_available_percent,
                        reset_evidence=reset_evidence,
                    )
                if usage_written and candidate is None and window == "secondary":
                    candidate = _build_paid_to_free_transition_candidate(
                        account=account,
                        previous_plan_type=(previous_plan_types or {}).get(account.id),
                        before_secondary=before_secondary,
                        after_secondary=after_secondary,
                        refresh_started_at=refresh_started_at,
                        exhausted_threshold_percent=settings.limit_warmup_exhausted_threshold_percent,
                        min_available_percent=settings.limit_warmup_min_available_percent,
                    )
                if usage_written and candidate is None and window == "secondary":
                    candidate = _build_initial_free_quota_candidate(
                        account=account,
                        previous_plan_type=(previous_plan_types or {}).get(account.id),
                        latest_attempt=latest_attempt,
                        before_secondary=before_secondary,
                        after_secondary=after_secondary,
                        refresh_started_at=refresh_started_at,
                        exhausted_threshold_percent=settings.limit_warmup_exhausted_threshold_percent,
                    )
                if (
                    usage_written
                    and candidate is None
                    and _account_is_safe_candidate(account)
                    and settings.limit_warmup_staggered_idle_enabled
                    and window == "primary"
                ):
                    candidate = _build_staggered_idle_candidate(
                        account=account,
                        accounts=staggered_accounts,
                        now=now,
                        after_primary=after_primary,
                        latest_attempt=latest_attempt,
                        refresh_started_at=refresh_started_at,
                        usage_refresh_interval_seconds=usage_refresh_interval_seconds,
                        idle_threshold_percent=settings.limit_warmup_idle_threshold_percent,
                    )
                if candidate is None:
                    continue
                if candidate.window == _IDLE_PRIMARY_WINDOW and _in_cooldown(
                    latest_attempt,
                    cooldown_seconds=settings.limit_warmup_cooldown_seconds,
                ):
                    continue

                model = self._resolve_model(settings.limit_warmup_model, account)
                if model is None:
                    skipped = await self._warmup_repo.try_create_attempt(
                        account_id=account.id,
                        window=candidate.window,
                        reset_at=candidate.reset_at,
                        model="auto",
                        attempted_at=utcnow(),
                        reset_at_tolerance_seconds=_attempt_reset_at_tolerance(candidate),
                        require_no_prior_attempt=candidate.require_no_prior_attempt,
                    )
                    if skipped is not None:
                        completed = await self._warmup_repo.complete_attempt(
                            skipped.id,
                            status="skipped",
                            completed_at=utcnow(),
                            error_code="model_unavailable",
                            error_message="No eligible priced text model was available for warm-up",
                        )
                        latest_attempt = completed or skipped
                        latest_attempts[account.id] = latest_attempt
                    elif candidate.require_no_prior_attempt:
                        break
                    continue

                attempt = await self._warmup_repo.try_create_attempt(
                    account_id=account.id,
                    window=candidate.window,
                    reset_at=candidate.reset_at,
                    model=model,
                    attempted_at=utcnow(),
                    reset_at_tolerance_seconds=_attempt_reset_at_tolerance(candidate),
                    require_no_prior_attempt=candidate.require_no_prior_attempt,
                )
                if attempt is None:
                    if candidate.require_no_prior_attempt:
                        break
                    continue
                latest_attempt = attempt
                latest_attempts[account.id] = attempt

                send_task = asyncio.create_task(
                    self._send_warmup(
                        attempt,
                        account=account,
                        model=model,
                        prompt=_select_warmup_prompt(settings.limit_warmup_prompt),
                        sender=sender,
                        semaphore=send_semaphore,
                    ),
                    name=f"limit-warmup:{attempt.id}",
                )
                send_tasks[send_task] = attempt

        pending_send_tasks = set(send_tasks)
        try:
            while pending_send_tasks:
                completed_send_tasks, pending_send_tasks = await asyncio.wait(
                    pending_send_tasks,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                completion_error: BaseException | None = None
                for send_task in completed_send_tasks:
                    outcome = await send_task
                    try:
                        completed = await self._complete_warmup(outcome)
                    except Exception as exc:
                        completion_error = completion_error or exc
                        await self._mark_aborted_warmup(
                            outcome.attempt,
                            error_code="warmup_completion_failed",
                            error_message="Limit warm-up completion failed",
                        )
                        continue
                    latest_attempts[outcome.account.id] = completed or outcome.attempt
                if completion_error is not None:
                    raise completion_error
        finally:
            if pending_send_tasks:
                for send_task in pending_send_tasks:
                    send_task.cancel()
                drained_results = await asyncio.gather(*pending_send_tasks, return_exceptions=True)
                for send_task, drained_result in zip(pending_send_tasks, drained_results, strict=True):
                    if isinstance(drained_result, LimitWarmupSendOutcome):
                        try:
                            completed = await self._complete_warmup(drained_result)
                        except Exception:
                            await self._mark_aborted_warmup(
                                drained_result.attempt,
                                error_code="warmup_completion_failed",
                                error_message="Limit warm-up completion failed",
                            )
                            continue
                        latest_attempts[drained_result.account.id] = completed or drained_result.attempt
                        continue
                    await self._mark_aborted_warmup(
                        send_tasks[send_task],
                        error_code=(
                            "warmup_cancelled"
                            if isinstance(drained_result, asyncio.CancelledError)
                            else "warmup_send_failed"
                        ),
                        error_message=(
                            "Limit warm-up cancelled after another warm-up completion failed"
                            if isinstance(drained_result, asyncio.CancelledError)
                            else (_truncate(str(drained_result)) or "Limit warm-up send failed")
                        ),
                    )

    def _resolve_model(self, configured_model: str, account: Account) -> str | None:
        normalized = configured_model.strip()
        if normalized and normalized.lower() != "auto":
            return normalized

        candidates: list[tuple[float, str]] = []
        for model in get_model_registry().get_models_with_fallback().values():
            if not model.supported_in_api:
                continue
            if model.input_modalities and "text" not in {modality.lower() for modality in model.input_modalities}:
                continue
            if model.available_in_plans and not account_plan_matches_allowed(
                account.plan_type, model.available_in_plans
            ):
                continue
            resolved_price = get_pricing_for_model(model.slug)
            if resolved_price is None:
                continue
            _, price = resolved_price
            candidates.append((price.input_per_1m + price.output_per_1m, model.slug))
        if not candidates:
            return None
        return min(candidates, key=lambda item: (item[0], item[1]))[1]

    async def _send_warmup(
        self,
        attempt: AccountLimitWarmup,
        *,
        account: Account,
        model: str,
        prompt: str,
        sender: LimitWarmupSender,
        semaphore: asyncio.Semaphore,
    ) -> LimitWarmupSendOutcome:
        try:
            async with semaphore:
                result = await sender.send(account, model=model, prompt=prompt)
        except Exception as exc:
            logger.warning(
                "Limit warm-up send failed account_id=%s window=%s", account.id, attempt.window, exc_info=True
            )
            return LimitWarmupSendOutcome(
                attempt=attempt,
                account=account,
                model=model,
                result=None,
                error_message=str(exc),
            )

        return LimitWarmupSendOutcome(attempt=attempt, account=account, model=model, result=result)

    async def _complete_warmup(self, outcome: LimitWarmupSendOutcome) -> AccountLimitWarmup | None:
        if outcome.result is None:
            return await self._warmup_repo.complete_attempt(
                outcome.attempt.id,
                status="failed",
                completed_at=utcnow(),
                error_code="warmup_send_failed",
                error_message=_truncate(outcome.error_message),
            )

        result = outcome.result
        await self._record_request_log(
            account=outcome.account,
            model=outcome.model,
            result=result,
        )
        status = "succeeded" if result.success else "failed"
        error_code = result.error_code
        if error_code in _QUOTA_ERROR_CODES:
            error_code = "quota_still_exhausted"
        return await self._warmup_repo.complete_attempt(
            outcome.attempt.id,
            status=status,
            completed_at=utcnow(),
            error_code=error_code,
            error_message=_truncate(result.error_message),
        )

    async def _mark_aborted_warmup(
        self,
        attempt: AccountLimitWarmup,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        try:
            await self._warmup_repo.complete_attempt(
                attempt.id,
                status="failed",
                completed_at=utcnow(),
                error_code=error_code,
                error_message=error_message,
            )
        except Exception:
            logger.warning(
                "Failed to mark aborted limit warm-up attempt_id=%s error_code=%s",
                attempt.id,
                error_code,
                exc_info=True,
            )

    async def _record_request_log(
        self,
        *,
        account: Account,
        model: str,
        result: LimitWarmupSendResult,
    ) -> None:
        usage = result.usage
        input_tokens = usage.input_tokens if usage is not None else None
        output_tokens = usage.output_tokens if usage is not None else None
        cached_input_tokens = (
            usage.input_tokens_details.cached_tokens
            if usage is not None and usage.input_tokens_details is not None
            else None
        )
        cache_write_input_tokens = (
            usage.input_tokens_details.cache_write_tokens
            if usage is not None and usage.input_tokens_details is not None
            else None
        )
        reasoning_tokens = (
            usage.output_tokens_details.reasoning_tokens
            if usage is not None and usage.output_tokens_details is not None
            else None
        )
        await self._request_logs_repo.add_log(
            account_id=account.id,
            request_id=result.request_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_input_tokens=cache_write_input_tokens,
            reasoning_tokens=reasoning_tokens,
            latency_ms=result.latency_ms,
            status="success" if result.success else "error",
            error_code=result.error_code,
            error_message=_truncate(result.error_message),
            transport="http",
            plan_type=account.plan_type,
            source=LIMIT_WARMUP_SOURCE,
            request_kind=LIMIT_WARMUP_REQUEST_KIND,
            upstream_proxy_route_mode=result.upstream_proxy_route_mode,
            upstream_proxy_pool_id=result.upstream_proxy_pool_id,
            upstream_proxy_endpoint_id=result.upstream_proxy_endpoint_id,
            upstream_proxy_fallback_used=result.upstream_proxy_fallback_used,
            upstream_proxy_fail_closed_reason=result.upstream_proxy_fail_closed_reason,
        )


@dataclass(frozen=True, slots=True)
class _WarmupCandidate:
    reset_at: int
    window: str
    require_no_prior_attempt: bool = False


def selected_warmup_windows(value: str) -> tuple[str, ...]:
    normalized = value.strip().lower()
    if normalized == "both":
        return ("primary", "secondary")
    if normalized in {"primary", "secondary"}:
        return (normalized,)
    return ()


def _account_is_safe_candidate(account: Account) -> bool:
    return account.status == AccountStatus.ACTIVE


def _in_cooldown(attempt: AccountLimitWarmup | None, *, cooldown_seconds: int) -> bool:
    if attempt is None:
        return False
    return utcnow() - attempt.attempted_at < timedelta(seconds=cooldown_seconds)


def has_reset_warmup_availability(entry: UsageHistory, min_available_percent: float) -> bool:
    # The default 100 disables the optional availability floor.
    return entry.used_percent < 100.0 and (
        min_available_percent >= 100.0 or 100.0 - entry.used_percent >= min_available_percent
    )


def _build_candidate(
    *,
    account: Account,
    window: str,
    before_primary: dict[str, UsageHistory],
    before_secondary: dict[str, UsageHistory],
    after_primary: dict[str, UsageHistory],
    after_secondary: dict[str, UsageHistory],
    exhausted_threshold_percent: float,
    min_available_percent: float,
    reset_evidence: dict[tuple[str, str], UsageResetEvidence] | None = None,
) -> _WarmupCandidate | None:
    before = effective_warmup_usage_entry(
        account.id,
        window=window,
        primary=before_primary,
        secondary=before_secondary,
    )
    after = effective_warmup_usage_entry(
        account.id,
        window=window,
        primary=after_primary,
        secondary=after_secondary,
    )
    if after is None or not has_reset_warmup_availability(after, min_available_percent):
        return None
    evidence = (reset_evidence or {}).get((account.id, after.window or "primary"))
    if (
        evidence is not None
        and after.reset_at is not None
        and evidence.after.reset_at is not None
        and abs(after.reset_at - evidence.after.reset_at) <= RESET_AT_JITTER_TOLERANCE_SECONDS
    ):
        before, after = evidence.before, evidence.after
    if before is None or before.used_percent < exhausted_threshold_percent:
        return None
    if not usage_reset_confirmed(before=before, after=after):
        return None
    assert after.reset_at is not None
    candidate_window = "monthly" if after.window == "monthly" else window
    return _WarmupCandidate(reset_at=after.reset_at, window=candidate_window)


def usage_reset_confirmed(*, before: UsageHistory | None, after: UsageHistory | None) -> bool:
    """Return whether consecutive samples prove a real, newly available quota window."""
    if before is None or after is None:
        return False
    if before.reset_at is None or after.reset_at is None:
        return False
    if (before.window or "primary") != (after.window or "primary"):
        return False
    if after.used_percent >= 100.0:
        return False
    reset_at_jump = after.reset_at - before.reset_at
    if reset_at_jump < RESET_CONFIRMED_MIN_JUMP_SECONDS:
        return False
    # Either request can straddle the boundary. The first request start and
    # last response receipt enclose both upstream observations.
    interval_start = naive_utc_to_epoch(before.recorded_at)
    interval_end = naive_utc_to_epoch(after.response_received_at or after.recorded_at)
    window_started_at = after.reset_at - _rolling_window_seconds(after)
    quota_recovered = after.used_percent < before.used_percent
    crossed_previous_reset = interval_start <= before.reset_at <= interval_end < after.reset_at
    reanchored_between_samples = (
        quota_recovered and interval_start <= window_started_at <= interval_end < after.reset_at
    )
    # Scheduled resets cross the previous boundary. Early resets can happen
    # when upstream restores quota and reanchors a complete window from the
    # sampling interval. A reset_at update outside that interval is not a reset.
    if not crossed_previous_reset and not reanchored_between_samples:
        return False
    return True


def _build_paid_to_free_transition_candidate(
    *,
    account: Account,
    previous_plan_type: str | None,
    before_secondary: dict[str, UsageHistory],
    after_secondary: dict[str, UsageHistory],
    refresh_started_at: datetime | None,
    exhausted_threshold_percent: float,
    min_available_percent: float,
) -> _WarmupCandidate | None:
    normalized_previous_plan = normalize_account_plan_type(previous_plan_type)
    if normalized_previous_plan is None or normalized_previous_plan == "free":
        return None
    if normalize_account_plan_type(account.plan_type) != "free":
        return None
    if refresh_started_at is None:
        return None
    after = after_secondary.get(account.id)
    if after is None or after.window != "monthly" or after.reset_at is None:
        return None
    if after.recorded_at < refresh_started_at:
        return None
    before = before_secondary.get(account.id)
    if exhausted_threshold_percent > 0.0:
        if before is None or before.window != "monthly":
            return None
        if before.used_percent < exhausted_threshold_percent:
            return None
    if after.used_percent >= 100.0:
        return None
    available_percent = 100.0 - after.used_percent
    if min_available_percent < 100.0 and available_percent < min_available_percent:
        return None
    return _WarmupCandidate(reset_at=after.reset_at, window="monthly")


def _build_initial_free_quota_candidate(
    *,
    account: Account,
    previous_plan_type: str | None,
    latest_attempt: AccountLimitWarmup | None,
    before_secondary: dict[str, UsageHistory],
    after_secondary: dict[str, UsageHistory],
    refresh_started_at: datetime | None,
    exhausted_threshold_percent: float = 0.0,
) -> _WarmupCandidate | None:
    if latest_attempt is not None:
        return None
    if normalize_account_plan_type(account.plan_type) != "free":
        return None
    if normalize_account_plan_type(previous_plan_type) != "free":
        return None
    if refresh_started_at is None:
        return None
    after = after_secondary.get(account.id)
    if after is None or after.window != "monthly" or after.reset_at is None:
        return None
    if after.recorded_at < refresh_started_at:
        return None
    if after.used_percent != 0.0:
        return None
    if exhausted_threshold_percent > 0.0:
        before = before_secondary.get(account.id)
        if (
            before is not None
            and before.window == "monthly"
            and 0.0 < before.used_percent < exhausted_threshold_percent
        ):
            return None
    return _WarmupCandidate(
        reset_at=after.reset_at,
        window="monthly",
        require_no_prior_attempt=True,
    )


def is_short_window_primary_sample(
    account_id: str,
    *,
    primary: Mapping[str, UsageHistory],
    secondary: Mapping[str, UsageHistory],
) -> bool | None:
    """Return whether observed usage proves short-window stagger eligibility, or None if unknown."""
    primary_entry = primary.get(account_id)
    if primary_entry is not None:
        return primary_entry.window_minutes is None or primary_entry.window_minutes <= _SHORT_WINDOW_MAX_MINUTES
    if account_id in secondary:
        return False
    return None


def _is_sliding_reset_at(
    entry: UsageHistory,
    *,
    now: datetime,
    window_seconds: int,
    grace_seconds: int,
) -> bool:
    """Detect an unstarted rolling window whose reset_at slides forward with observation time."""
    if entry.reset_at is None:
        return False
    observed_at = entry.response_received_at or entry.recorded_at
    if observed_at is None:
        return False
    observed_epoch = naive_utc_to_epoch(observed_at)
    now_epoch = naive_utc_to_epoch(now)
    if entry.reset_at_is_absolute is not False and now_epoch - observed_epoch > max(
        _SLIDING_RESET_TOLERANCE_SECONDS, grace_seconds
    ):
        return False
    return abs((entry.reset_at - observed_epoch) - window_seconds) <= _SLIDING_RESET_TOLERANCE_SECONDS


def _sliding_cycle_already_attempted(
    latest_attempt: AccountLimitWarmup | None,
    *,
    now: datetime,
    cycle_end: int,
    window_seconds: int,
) -> bool:
    if latest_attempt is None or latest_attempt.window != _IDLE_PRIMARY_WINDOW:
        return False
    cycle_start = cycle_end - window_seconds
    attempted_epoch = naive_utc_to_epoch(latest_attempt.attempted_at)
    now_epoch = naive_utc_to_epoch(now)
    return cycle_start <= attempted_epoch < cycle_end and latest_attempt.reset_at > now_epoch


def _build_staggered_idle_candidate(
    *,
    account: Account,
    accounts: list[Account],
    now: datetime,
    after_primary: dict[str, UsageHistory],
    refresh_started_at: datetime | None,
    usage_refresh_interval_seconds: int,
    idle_threshold_percent: float = 1.0,
    latest_attempt: AccountLimitWarmup | None = None,
) -> _WarmupCandidate | None:
    after = after_primary.get(account.id)
    if after is None:
        return None
    if after.reset_at is None:
        return None
    if after.window_minutes is not None and after.window_minutes > _SHORT_WINDOW_MAX_MINUTES:
        # Any long window (weekly, monthly, or a nonstandard duration over
        # 24h) has no short phase to pre-start.
        return None
    if after.used_percent > idle_threshold_percent:
        return None

    window_seconds = _rolling_window_seconds(after)
    grace_seconds = max(_STAGGER_SLOT_GRACE_SECONDS, usage_refresh_interval_seconds)
    sliding = _is_sliding_reset_at(
        after,
        now=now,
        window_seconds=window_seconds,
        grace_seconds=grace_seconds,
    )
    due = _staggered_idle_due(
        account.id,
        [candidate.id for candidate in accounts],
        now=now,
        reset_at=after.reset_at,
        interval_started_at=refresh_started_at,
        usage_refresh_interval_seconds=usage_refresh_interval_seconds,
        window_seconds=window_seconds,
        sliding=sliding,
    )
    if due is None:
        return None
    if not _usage_entry_refreshed_for_cycle(
        after,
        refresh_started_at=refresh_started_at,
        cycle_end=due.cycle_end,
        window_seconds=window_seconds,
    ):
        return None
    if sliding and _sliding_cycle_already_attempted(
        latest_attempt,
        now=now,
        cycle_end=due.cycle_end,
        window_seconds=window_seconds,
    ):
        return None
    return _WarmupCandidate(reset_at=after.reset_at, window=_IDLE_PRIMARY_WINDOW)


@dataclass(frozen=True, slots=True)
class _StaggeredIdleDue:
    cycle_end: int
    slot_offset_seconds: int


def _rolling_window_seconds(entry: UsageHistory) -> int:
    # Derive the rolling cycle from the observed primary window duration so
    # the stagger tracks whatever short window upstream reports; 300 minutes
    # remains the fallback when duration metadata is missing.
    if entry.window_minutes is not None and entry.window_minutes > 0:
        return int(entry.window_minutes) * 60
    return _ROLLING_WINDOW_SECONDS


def _staggered_idle_due(
    account_id: str,
    account_ids: list[str],
    *,
    now: datetime,
    reset_at: int,
    interval_started_at: datetime | None = None,
    usage_refresh_interval_seconds: int = _STAGGER_SLOT_GRACE_SECONDS,
    window_seconds: int = _ROLLING_WINDOW_SECONDS,
    sliding: bool = False,
) -> _StaggeredIdleDue | None:
    if not account_ids:
        return None
    ordered_account_ids = sorted(set(account_ids))
    try:
        account_index = ordered_account_ids.index(account_id)
    except ValueError:
        return None

    now_epoch = naive_utc_to_epoch(now)
    if sliding:
        cycle_start = (now_epoch // window_seconds) * window_seconds
        cycle_end = cycle_start + window_seconds
    else:
        cycle_start = reset_at - window_seconds
        cycle_end = reset_at
        if now_epoch < cycle_start or now_epoch >= reset_at:
            return None
    elapsed = now_epoch - cycle_start
    slot_offset = int(account_index * window_seconds / len(ordered_account_ids))
    grace_seconds = max(_STAGGER_SLOT_GRACE_SECONDS, usage_refresh_interval_seconds)
    interval_start_epoch = naive_utc_to_epoch(interval_started_at) if interval_started_at is not None else now_epoch
    interval_start_epoch = min(interval_start_epoch, now_epoch)
    interval_start_elapsed = max(0, interval_start_epoch - cycle_start)
    if not slot_offset <= elapsed:
        return None
    if slot_offset + grace_seconds <= interval_start_elapsed:
        return None
    return _StaggeredIdleDue(
        cycle_end=cycle_end,
        slot_offset_seconds=slot_offset,
    )


def _usage_entry_refreshed_for_cycle(
    entry: UsageHistory,
    *,
    refresh_started_at: datetime | None,
    cycle_end: int | None,
    window_seconds: int = _ROLLING_WINDOW_SECONDS,
) -> bool:
    if entry.recorded_at is None:
        return False
    if cycle_end is not None:
        cycle_start = cycle_end - window_seconds
        if entry.recorded_at < datetime.fromtimestamp(cycle_start, tz=timezone.utc).replace(tzinfo=None):
            return False
        if entry.reset_at is not None and entry.reset_at <= cycle_start:
            return False
    if refresh_started_at is None:
        return True
    return entry.recorded_at >= refresh_started_at


def effective_warmup_usage_entry(
    account_id: str,
    *,
    window: str,
    primary: dict[str, UsageHistory],
    secondary: dict[str, UsageHistory],
) -> UsageHistory | None:
    if window == "primary":
        primary_entry = primary.get(account_id)
        if primary_entry is None or usage_core.is_weekly_window_minutes(primary_entry.window_minutes):
            return None
        return primary_entry

    primary_entry = primary.get(account_id)
    secondary_entry = secondary.get(account_id)
    if primary_entry is not None and usage_core.is_weekly_window_minutes(primary_entry.window_minutes):
        if secondary_entry is None:
            return primary_entry
        if usage_core.should_use_weekly_primary(
            usage_history_to_window_row(primary_entry),
            usage_history_to_window_row(secondary_entry),
        ):
            return primary_entry
    return secondary_entry


def _event_error(*errors: OpenAIError | None) -> OpenAIError:
    for error in errors:
        if error is not None:
            return error
    return OpenAIError(message=None, code=None)


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _select_warmup_prompt(configured: str) -> str:
    trimmed = configured.strip()
    if not trimmed.startswith(_WARMUP_PROMPT_CHOICES_PREFIX):
        # Prompt values stored before choice lists existed remain a single verbatim prompt,
        # even when they contain pipes or line breaks.
        return configured
    choices = [
        prompt.strip()
        for line in trimmed[len(_WARMUP_PROMPT_CHOICES_PREFIX) :].splitlines()
        for prompt in line.split("|")
    ]
    choices = [prompt for prompt in choices if prompt]
    if not choices:
        return _DEFAULT_WARMUP_PROMPT
    if len(choices) == 1:
        return choices[0]
    return random.choice(choices)


def _truncate(value: str | None, limit: int = 1000) -> str | None:
    if value is None:
        return None
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "..."


def _attempt_reset_at_tolerance(candidate: _WarmupCandidate) -> int:
    return RESET_AT_JITTER_TOLERANCE_SECONDS
