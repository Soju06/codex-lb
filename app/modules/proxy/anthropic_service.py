from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import aiohttp

from app.core import upload_admission
from app.core.anthropic.entrypoint_label import relabel_billing_block
from app.core.anthropic.extra_usage import EXTRA_USAGE_QUOTA_KEY as _ANTHROPIC_EXTRA_USAGE_QUOTA_KEY
from app.core.anthropic.extra_usage import (
    extra_usage_tripwire_error as _extra_usage_tripwire_error,
)
from app.core.anthropic.extra_usage import (
    extra_usage_tripwire_header as _extra_usage_tripwire_header,
)
from app.core.anthropic.models import (
    AnthropicErrorEvent,
    AnthropicMessageRequest,
    AnthropicUsage,
)
from app.core.anthropic.parsing import (
    AnthropicResponseMetadata,
)
from app.core.anthropic.parsing import (
    collect_response_from_chunk as _collect_response_from_chunk,
)
from app.core.anthropic.parsing import (
    parse_json_response as _parse_json_response,
)
from app.core.anthropic.quota_headers import capture_unified_headers
from app.core.anthropic.quota_headers import parse_unified_utilization as _parse_unified_utilization
from app.core.anthropic.response_observability import observe_anthropic_response, upstream_requested_model
from app.core.auth.refresh import classify_refresh_error
from app.core.balancer.error_rules import match_error_rule
from app.core.balancer.types import UpstreamError
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.eval_guard import strip_eval_web_tools
from app.core.providers import (
    ANTHROPIC_PROVIDER_NAME,
)
from app.core.providers.request_body import prepare_provider_body
from app.core.utils.request_id import ensure_request_id
from app.db.models import Account
from app.modules.accounts.subscription_status import ANTHROPIC_OAUTH_ORGANIZATION_BLOCK
from app.modules.api_keys.service_data import ApiKeyData, ApiKeyUsageReservationData
from app.modules.proxy import limit_backoff, quota_cooldown_store, selection_refusal
from app.modules.proxy._service.support import _request_log_useragent_fields
from app.modules.proxy.account_warmup import WarmupBusy, admitted_http_session
from app.modules.proxy.anthropic_account_guard import (
    AccountLeaseHolder,
    AnthropicCircuitGuard,
    CircuitBreakerOpenError,
    StallCatcher,
    UpstreamTruncatedEvent,
    anthropic_fast_mode_requested,
    anthropic_reasoning_effort,
    anthropic_request_session_id,
    close_async_iterator,
    is_client_stream_error,
    is_fable_model,
    messages_provider_name,
    messages_quota_key,
    messages_sticky_key,
    no_available_accounts_code,
    provider_label,
    release_upstream_response,
    request_id_from_headers,
    resolve_planner_model,
    sse_event_boundary,
    stall_bounded_chunks,
)
from app.modules.proxy.anthropic_account_guard import (
    messages_affinity_quota_key as _messages_affinity_quota_key,
)
from app.modules.proxy.anthropic_cache_policy import apply_cache_tier as _apply_cache_tier
from app.modules.proxy.anthropic_connect_retry import (
    ConnectRetryingResponse,
    UpstreamStallTimeout,
)
from app.modules.proxy.anthropic_count_tokens import (
    _FRAME_UNAVAILABLE_STATUSES,
    AnthropicCountTokensMixin,
    AnthropicCountTokensResult,
    AnthropicFrameResult,
    AnthropicResolvedCountTokensRequest,
    _upload_admission_error,
)
from app.modules.proxy.anthropic_eligibility import (
    _ANTHROPIC_FABLE_ACCESS_QUOTA_KEY,
    _ANTHROPIC_FABLE_ACCESS_WINDOW,
    _ANTHROPIC_FABLE_SCOPED_WEEKLY_QUOTA_KEY,
    _ANTHROPIC_FABLE_SCOPED_WEEKLY_WINDOW,
    _FABLE_SCOPED_FRESH_SECONDS,
)
from app.modules.proxy.anthropic_outbound_headers import build_anthropic_headers
from app.modules.proxy.anthropic_pool_wait import (
    POOL_WAIT_CLOCK,
    hold_for_pool_reset,
    pool_wait_should_hold,
)
from app.modules.proxy.anthropic_proxy_error import AnthropicProxyError, require_claude_code_client
from app.modules.proxy.anthropic_rate_limits import (
    kimi_monthly_rate_limit_error,
    rate_limit_error_from_response,
)
from app.modules.proxy.anthropic_retry_backoff import overloaded_backoff_jitter
from app.modules.proxy.anthropic_selection import _anthropic_sticky_key
from app.modules.proxy.anthropic_thread_anchor import ThreadAnchor
from app.modules.proxy.anthropic_transient_status import TRANSIENT_UPSTREAM_STATUSES, exhausted_error_code
from app.modules.proxy.anthropic_upstream_error_body import (
    error_type_for_status,
    read_error_details,
    read_error_message,
)
from app.modules.proxy.claude_model_identity import with_route_model_identity
from app.modules.proxy.compat_errors import (
    STOP_STATUS,
    model_ineligible_error,
    pool_exhausted,
    refresh_due,
    refuses_plan,
    rejects_key,
)
from app.modules.proxy.error_rule_actions import (
    apply_error_rule,
    rule_client_message,
    rule_error_code,
    rule_error_message,
)
from app.modules.proxy.load_balancer import LoadBalancer
from app.modules.proxy.openrouter_usage import chat_usage, collect_chat_usage
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.proxy.reserve_floor import is_owner_traffic
from app.modules.proxy.runtime_state import AccountLease
from app.modules.usage.anthropic_live_quota import observe_anthropic_quota

logger = logging.getLogger(__name__)

_STREAM_CHUNK_SIZE = 8192
_MAX_SELECTION_ATTEMPTS = 4

_OVERLOADED_RETRY_SLEEP: Callable[[float], Awaitable[None]] = asyncio.sleep
_CONNECT_RETRY_SLEEP: Callable[[float], Awaitable[None]] = asyncio.sleep
_OVERLOADED_RETRY_JITTER: Callable[[], float] = overloaded_backoff_jitter


def _overloaded_backoff_seconds(attempt: int) -> float:
    base = min(0.25 * (2**attempt), 2.0)
    return base + _OVERLOADED_RETRY_JITTER()


@dataclass(frozen=True, slots=True)
class AnthropicProxyStream:
    body: AsyncIterator[bytes]
    media_type: str


@dataclass(frozen=True, slots=True)
class AnthropicResolvedMessageRequest:
    payload: AnthropicMessageRequest
    provider_name: str
    quota_key: str


class AnthropicProxyService(AnthropicCountTokensMixin):
    def __init__(self, repo_factory: ProxyRepoFactory) -> None:
        self._repo_factory = repo_factory
        self._load_balancer = LoadBalancer(repo_factory)
        self._encryptor = TokenEncryptor()
        self._pending_bookkeeping: set[asyncio.Task[None]] = set()

    async def stream_messages(
        self,
        payload: AnthropicMessageRequest,
        inbound_headers: Mapping[str, str],
        *,
        openai_body: dict[str, Any] | None = None,
        api_key: ApiKeyData | None = None,
        api_key_reservation: ApiKeyUsageReservationData | None = None,
    ) -> AnthropicProxyStream:
        resolved_request = await self.resolve_message_request(payload)
        payload = resolved_request.payload
        reasoning_effort = anthropic_reasoning_effort(payload)
        provider_name = resolved_request.provider_name
        quota_key = resolved_request.quota_key

        request_id = ensure_request_id(request_id_from_headers(inbound_headers))
        started_at = time.monotonic()
        selected_account_ids: set[str] = set()
        auth_retried_account_ids: set[str] = set()
        media_type = "text/event-stream" if payload.stream else "application/json"
        affinity_quota_key = _messages_affinity_quota_key(payload, provider_name=provider_name)
        session_id = anthropic_request_session_id(payload, inbound_headers)
        useragent, useragent_group = _request_log_useragent_fields(inbound_headers)
        if provider_name == ANTHROPIC_PROVIDER_NAME:
            require_claude_code_client(useragent_group)
        owner_traffic = is_owner_traffic(useragent)
        sticky_key = messages_sticky_key(
            payload,
            inbound_headers,
            provider_name=provider_name,
            quota_key=affinity_quota_key,
        )
        anchor = ThreadAnchor(payload, self._repo_factory, enabled=provider_name == ANTHROPIC_PROVIDER_NAME)
        upload_class = upload_admission.upload_class(inbound_headers)
        wait_enabled = (
            bool(payload.stream)
            and provider_name == ANTHROPIC_PROVIDER_NAME
            and get_settings().anthropic_pool_exhausted_wait_enabled
        )
        first_account: Account | None = None
        first_lease: AccountLease | None = None
        initial_wait_error: AnthropicProxyError | None = None
        refuse = selection_refusal.recorder(
            self._persist_request_log,
            provider_name=provider_name,
            request_id=request_id,
            model=payload.model,
            reasoning_effort=reasoning_effort,
            started_at=started_at,
            api_key=api_key,
            session_id=session_id,
            useragent=useragent,
            useragent_group=useragent_group,
        )
        try:
            pinned_account = await anchor.pinned()
            if pinned_account is not None:
                if not owner_traffic:
                    await self._require_anchor_allowed(
                        pinned_account.id,
                        payload.model,
                        provider_name=provider_name,
                        quota_key=quota_key,
                        api_key=api_key,
                    )
                first_account = pinned_account
            else:
                first_account, first_lease = await self._select_account(
                    payload.model,
                    provider_name=provider_name,
                    exclude_account_ids=selected_account_ids,
                    sticky_key=sticky_key,
                    quota_key=quota_key,
                    api_key=api_key,
                    lease_kind="stream",
                    owner_traffic=owner_traffic,
                )
        except AnthropicProxyError as exc:
            if not wait_enabled or exc.retry_at is None:
                await refuse(exc)
                raise

            first_account = None
            first_lease = None
            initial_wait_error = exc
        lease_holder = AccountLeaseHolder(self._load_balancer, first_lease)

        async def _stream_body() -> AsyncIterator[bytes]:
            usage: AnthropicUsage | None = None
            last_account: Account | None = None
            mirror_error: AnthropicProxyError | None = None
            model_error: AnthropicProxyError | None = None
            last_error_status: int | None = None
            last_error_message: str | None = None
            streamed_bytes = False

            last_stall: UpstreamStallTimeout | None = None
            latency_first_token_ms: int | None = None
            wait_deadline = (
                POOL_WAIT_CLOCK() + get_settings().anthropic_pool_exhausted_wait_max_seconds if wait_enabled else None
            )
            account_override = first_account
            pending_wait_error = initial_wait_error
            while True:
                if pending_wait_error is not None:
                    await lease_holder.release()
                    await hold_for_pool_reset(pending_wait_error, deadline=wait_deadline)
                    pending_wait_error = None
                    selected_account_ids.clear()
                    last_error_status = None
                    last_error_message = None
                    last_stall = None
                    mirror_error = None
                    model_error = None
                try:
                    wake_eligibility = await self._provider_quota_eligibility(
                        provider_name, quota_key, model=payload.model
                    )
                    max_attempts = max(_MAX_SELECTION_ATTEMPTS, len(wake_eligibility.account_ids))
                    for attempt in range(max_attempts):
                        circuit_guard: AnthropicCircuitGuard | None = None
                        keep_lease = False
                        try:
                            if account_override is not None:
                                account = account_override
                                account_override = None
                            else:
                                anchor.no_failover()
                                account, lease = await self._select_account(
                                    payload.model,
                                    provider_name=provider_name,
                                    exclude_account_ids=selected_account_ids,
                                    sticky_key=sticky_key,
                                    quota_key=quota_key,
                                    api_key=api_key,
                                    lease_kind="stream",
                                    owner_traffic=owner_traffic,
                                )
                                lease_holder.set(lease)
                                selected_account_ids.add(account.id)
                            if not limit_backoff.claim(account.id):
                                continue
                            last_account = anchor.serving(account)
                            last_stall = None
                            circuit_guard = AnthropicCircuitGuard(account.id, provider_name)
                            try:
                                await circuit_guard.enter()
                            except CircuitBreakerOpenError:
                                last_error_status = 503
                                last_error_message = f"Circuit breaker open for {provider_label(provider_name)} account"
                                continue
                            try:
                                access_token = await self._fresh_access_token(account)
                            except AnthropicProxyError as exc:
                                if exc.code == "mirror_token_unavailable":
                                    mirror_error = exc
                                    continue
                                if exc.status_code != 401 or not classify_refresh_error(exc.code):
                                    raise
                                await self._persist_request_log(
                                    account=account,
                                    provider_name=provider_name,
                                    request_id=request_id,
                                    model=payload.model,
                                    reasoning_effort=reasoning_effort,
                                    started_at=started_at,
                                    status="error",
                                    error_code=exc.code,
                                    error_message=exc.message,
                                    api_key=api_key,
                                    session_id=session_id,
                                    useragent=useragent,
                                    useragent_group=useragent_group,
                                )
                                last_error_status = exc.status_code
                                last_error_message = exc.message
                                continue
                            headers = build_anthropic_headers(
                                inbound_headers,
                                access_token,
                                provider_name=provider_name,
                                fast_mode=anthropic_fast_mode_requested(payload),
                            )
                            body_payload = (
                                openai_body
                                if openai_body is not None
                                else payload.model_dump(mode="json", exclude_none=True)
                            )
                            body_payload = prepare_provider_body(provider_name, payload.model, body_payload, headers)

                            unified_headers: dict[str, str] | None = None
                            quota_observed_at: datetime | None = None
                            unified_5h_utilization: float | None = None
                            unified_7d_utilization: float | None = None
                            response_metadata = AnthropicResponseMetadata()
                            cache_creation_tier = _apply_cache_tier(
                                body_payload, headers, inbound_headers, provider_name
                            )

                            if openai_body is None:
                                body_payload, _ = strip_eval_web_tools(body_payload, "anthropic")
                            if provider_name == ANTHROPIC_PROVIDER_NAME:
                                relabel_billing_block(body_payload, get_settings().anthropic_entrypoint_label)
                            raw = self._encode_json_body(body_payload)
                            nbytes = len(raw)

                            first_byte_seconds = get_settings().anthropic_first_byte_timeout_seconds
                            idle_seconds = (
                                get_settings().anthropic_stream_idle_timeout_seconds if payload.stream else 0.0
                            )
                            stall_catcher = StallCatcher()
                            async with (
                                stall_catcher,
                                admitted_http_session(account, session_id or sticky_key, nbytes, upload_class) as (
                                    session,
                                    admission_stack,
                                ),
                            ):
                                first_byte_deadline = (
                                    asyncio.get_running_loop().time() + first_byte_seconds
                                    if payload.stream and first_byte_seconds > 0
                                    else None
                                )
                                async with ConnectRetryingResponse(
                                    lambda: self._open_messages(
                                        session,
                                        provider_name=provider_name,
                                        headers=headers,
                                        json_body=body_payload,
                                        raw_bytes=raw,
                                        openai_chat=openai_body is not None,
                                    ),
                                    attempts=get_settings().upstream_connect_attempts,
                                    label=provider_label(provider_name),
                                    first_byte_deadline=first_byte_deadline,
                                    first_byte_seconds=first_byte_seconds,
                                    sleep_fn=_CONNECT_RETRY_SLEEP,
                                ) as resp:
                                    await admission_stack.aclose()
                                    quota_observed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                                    unified_headers = (
                                        capture_unified_headers(resp.headers)
                                        if provider_name == ANTHROPIC_PROVIDER_NAME
                                        else None
                                    )
                                    unified_5h_utilization = None
                                    unified_7d_utilization = None
                                    if provider_name == ANTHROPIC_PROVIDER_NAME:
                                        unified_5h_utilization = _parse_unified_utilization(
                                            resp.headers.get("anthropic-ratelimit-unified-5h-utilization")
                                        )
                                        unified_7d_utilization = _parse_unified_utilization(
                                            resp.headers.get("anthropic-ratelimit-unified-7d-utilization")
                                        )
                                        await observe_anthropic_quota(account.id, resp.headers)
                                    err_log_ctx: dict[str, Any] = dict(
                                        account=account,
                                        provider_name=provider_name,
                                        request_id=request_id,
                                        model=payload.model,
                                        reasoning_effort=reasoning_effort,
                                        started_at=started_at,
                                        status="error",
                                        api_key=api_key,
                                        session_id=session_id,
                                        useragent=useragent,
                                        useragent_group=useragent_group,
                                        unified_5h_utilization=unified_5h_utilization,
                                        unified_7d_utilization=unified_7d_utilization,
                                        unified_headers=unified_headers,
                                        quota_observed_at=quota_observed_at,
                                    )
                                    if resp.status >= 400:
                                        raw_error = await resp.read()
                                        try:
                                            error_payload = json.loads(raw_error)
                                        except (UnicodeDecodeError, json.JSONDecodeError):
                                            error_payload = None
                                        rule = match_error_rule(
                                            provider_name,
                                            resp.status,
                                            error_payload,
                                            get_settings().upstream_error_rules,
                                        )
                                        if rule is not None:
                                            await circuit_guard.record_http_status(resp.status)
                                            await apply_error_rule(
                                                rule, account, self._repo_factory, self._load_balancer
                                            )
                                            await self._persist_request_log(
                                                **err_log_ctx,
                                                error_code=rule_error_code(rule),
                                                error_message=rule_error_message(rule),
                                            )
                                            if rule.action == "fail_request":
                                                raise AnthropicProxyError(
                                                    resp.status, rule.reason, code="upstream_rule"
                                                )
                                            last_error_status = None
                                            last_error_message = rule_client_message(
                                                rule, provider_label(provider_name)
                                            )
                                            continue
                                    if resp.status in {401, 403}:
                                        error_message = await read_error_message(resp)
                                        error_code = f"upstream_{resp.status}"
                                        if refresh_due(
                                            provider_name, resp.status, account.id, auth_retried_account_ids
                                        ):
                                            auth_retried_account_ids.add(account.id)
                                            try:
                                                await self._fresh_access_token(
                                                    account, rejected_access_token=access_token
                                                )
                                            except AnthropicProxyError as exc:
                                                error_code = exc.code or error_code
                                                error_message = exc.message
                                            else:
                                                account_override = account
                                                keep_lease = attempt + 1 < max_attempts
                                                continue
                                        if rejects_key(provider_name, resp.status, error_code):
                                            error_code = "invalid_api_key"
                                            await self._load_balancer.mark_permanent_failure(account, error_code)
                                        elif resp.status == 403 and (
                                            "oauth authentication is currently not allowed for this organization"
                                            in error_message.lower()
                                        ):
                                            async with self._repo_factory() as repos:
                                                await repos.accounts.update_status_if_current(
                                                    account.id,
                                                    account.status,
                                                    ANTHROPIC_OAUTH_ORGANIZATION_BLOCK,
                                                    account.reset_at,
                                                    blocked_at=account.blocked_at,
                                                    expected_status=account.status,
                                                    expected_deactivation_reason=account.deactivation_reason,
                                                    expected_reset_at=account.reset_at,
                                                    expected_blocked_at=account.blocked_at,
                                                )
                                        elif refuses_plan(provider_name, resp.status, error_message):
                                            error_code = "permission_error"
                                        elif error_code == "mirror_token_unavailable":
                                            mirror_error = AnthropicProxyError(503, error_message, code=error_code)
                                            continue
                                        elif (
                                            me := model_ineligible_error(
                                                provider_name,
                                                resp.status,
                                                account.id,
                                                payload.model,
                                                error_message,
                                                error_type_for_status(resp.status),
                                            )
                                        ) is not None:
                                            model_error = me
                                        else:
                                            await self._load_balancer.record_error(account)
                                        await self._persist_request_log(
                                            **err_log_ctx, error_code=error_code, error_message=error_message
                                        )
                                        if error_code in STOP_STATUS:
                                            raise AnthropicProxyError(
                                                STOP_STATUS[error_code], error_message, code=error_code
                                            )
                                        last_error_status = resp.status
                                        last_error_message = error_message
                                        continue
                                    if resp.status == 429:
                                        error_message = await read_error_message(resp)
                                        rate_limit_error = rate_limit_error_from_response(resp, error_message)
                                        if provider_name == "kimi":
                                            rate_limit_error = await kimi_monthly_rate_limit_error(
                                                account, rate_limit_error, self._repo_factory
                                            )
                                        if not rate_limit_error.get("monthly_quota"):
                                            await quota_cooldown_store.record(
                                                self._repo_factory,
                                                account.id,
                                                quota_key=quota_key,
                                                error=rate_limit_error,
                                            )
                                        try:
                                            await self._load_balancer.mark_rate_limit(account, rate_limit_error)
                                        except Exception:
                                            logger.warning("Could not persist rate limit account_id=%s", account.id)
                                        await self._persist_request_log(
                                            **err_log_ctx, error_code="rate_limit_exceeded", error_message=error_message
                                        )
                                        last_error_status = resp.status
                                        last_error_message = error_message
                                        continue
                                    if resp.status in TRANSIENT_UPSTREAM_STATUSES:
                                        error_message = await read_error_message(resp)
                                        await self._load_balancer.record_error(account)
                                        await circuit_guard.record_http_status(resp.status)
                                        await self._persist_request_log(
                                            **err_log_ctx,
                                            error_code=f"upstream_{resp.status}",
                                            error_message=error_message,
                                        )
                                        last_error_status = resp.status
                                        last_error_message = error_message
                                        if attempt + 1 < _MAX_SELECTION_ATTEMPTS:
                                            await _OVERLOADED_RETRY_SLEEP(_overloaded_backoff_seconds(attempt))
                                        elif resp.status != 529:
                                            break
                                        continue
                                    if resp.status >= 400:
                                        error_details = await read_error_details(resp)
                                        if resp.status >= 500:
                                            await self._load_balancer.record_error(account)
                                        await circuit_guard.record_http_status(resp.status)
                                        await self._persist_request_log(
                                            **err_log_ctx,
                                            error_code=f"upstream_{resp.status}",
                                            error_message=error_details.message,
                                        )
                                        code = error_details.error_type or error_type_for_status(resp.status)
                                        if (
                                            me := model_ineligible_error(
                                                provider_name,
                                                resp.status,
                                                account.id,
                                                payload.model,
                                                error_details.message,
                                                code,
                                                error_details.details,
                                            )
                                        ) is not None:
                                            model_error, last_error_status, last_error_message = (
                                                me,
                                                resp.status,
                                                error_details.message,
                                            )
                                            continue
                                        raise AnthropicProxyError(
                                            resp.status, error_details.message, code=code, details=error_details.details
                                        )

                                    tripwire_error: UpstreamError | None = None
                                    if provider_name == ANTHROPIC_PROVIDER_NAME:
                                        tripwire_error = _extra_usage_tripwire_error(resp.headers)
                                    paid_fallback = account.id in wake_eligibility.paid_fallback_account_ids
                                    if (
                                        tripwire_error is not None
                                        and not paid_fallback
                                        and not get_settings().anthropic_route_to_extra_usage
                                    ):
                                        await circuit_guard.record_success()
                                        header_name = _extra_usage_tripwire_header(resp.headers) or "unknown"
                                        logger.warning(
                                            "Anthropic extra-usage response refused account_id_prefix=%s "
                                            "header=%s reset_at=%s",
                                            account.id[:8],
                                            header_name,
                                            tripwire_error.get("resets_at"),
                                        )
                                        await quota_cooldown_store.record(
                                            self._repo_factory,
                                            account.id,
                                            quota_key=_ANTHROPIC_EXTRA_USAGE_QUOTA_KEY,
                                            error=tripwire_error,
                                        )
                                        await release_upstream_response(resp)
                                        await self._persist_request_log(
                                            account=account,
                                            provider_name=provider_name,
                                            request_id=request_id,
                                            model=payload.model,
                                            reasoning_effort=reasoning_effort,
                                            started_at=started_at,
                                            status="error",
                                            error_code="extra_usage_refused",
                                            error_message="Anthropic response billed extra usage",
                                            api_key=api_key,
                                            session_id=session_id,
                                            useragent=useragent,
                                            useragent_group=useragent_group,
                                            unified_5h_utilization=unified_5h_utilization,
                                            unified_7d_utilization=unified_7d_utilization,
                                            unified_headers=unified_headers,
                                            quota_observed_at=quota_observed_at,
                                        )
                                        last_error_status = 429
                                        last_error_message = "Anthropic response billed extra usage"
                                        continue
                                    if tripwire_error is not None:
                                        logger.warning(
                                            "Anthropic response reports extra-usage billing; recording quota "
                                            "cooldown account_id=%s quota_key=%s request_id=%s",
                                            account.id,
                                            _ANTHROPIC_EXTRA_USAGE_QUOTA_KEY,
                                            request_id,
                                        )
                                        await quota_cooldown_store.record(
                                            self._repo_factory,
                                            account.id,
                                            quota_key=_ANTHROPIC_EXTRA_USAGE_QUOTA_KEY,
                                            error=tripwire_error,
                                        )

                                    text_buffer = ""
                                    stream_error: AnthropicErrorEvent | None = None

                                    raw_body = bytearray() if not payload.stream else None

                                    unsent = bytearray()
                                    scanned = 0
                                    stream_log_ctx: dict[str, Any] = dict(
                                        account=account, reservation=api_key_reservation, provider_name=provider_name,
                                        request_id=request_id, model=payload.model, reasoning_effort=reasoning_effort,
                                        started_at=started_at, api_key=api_key, session_id=session_id,
                                        useragent=useragent, useragent_group=useragent_group,
                                        cache_creation_tier=cache_creation_tier, unified_headers=unified_headers,
                                        quota_observed_at=quota_observed_at,
                                        unified_5h_utilization=unified_5h_utilization,
                                        unified_7d_utilization=unified_7d_utilization,
                                    )
                                    try:
                                        async for chunk in stall_bounded_chunks(
                                            resp.content.iter_chunked(_STREAM_CHUNK_SIZE),
                                            first_byte_deadline=first_byte_deadline,
                                            first_byte_seconds=first_byte_seconds,
                                            idle_seconds=idle_seconds,
                                        ):
                                            if not chunk:
                                                continue
                                            chunk_bytes = bytes(chunk)
                                            if raw_body is not None:
                                                raw_body.extend(chunk_bytes)
                                            else:
                                                if openai_body is not None:
                                                    text_buffer, usage, chunk_error, saw_output = collect_chat_usage(
                                                        text_buffer, chunk_bytes, usage
                                                    )
                                                else:
                                                    (
                                                        text_buffer,
                                                        usage,
                                                        chunk_error,
                                                        saw_output,
                                                        response_metadata,
                                                    ) = _collect_response_from_chunk(
                                                        text_buffer, chunk_bytes, usage, response_metadata
                                                    )
                                                if latency_first_token_ms is None and saw_output:
                                                    latency_first_token_ms = int((time.monotonic() - started_at) * 1000)
                                                if chunk_error is not None:
                                                    stream_error = chunk_error
                                                unsent.extend(chunk_bytes)
                                                cut = sse_event_boundary(unsent, scanned)
                                                if cut:
                                                    chunk_bytes = bytes(unsent[:cut])
                                                    del unsent[:cut]
                                                scanned = len(unsent)
                                                if not cut:
                                                    continue
                                            streamed_bytes = True
                                            yield chunk_bytes
                                    except (asyncio.CancelledError, GeneratorExit):
                                        await self._record_stream_outcome(
                                            **stream_log_ctx,
                                            status="canceled",
                                            error_code="client_cancelled",
                                            usage=usage,
                                            latency_first_token_ms=latency_first_token_ms,
                                            response_metadata=response_metadata,
                                            shielded=True,
                                        )
                                        raise
                                    if unsent.strip(b"\r\n"):
                                        raise UpstreamTruncatedEvent()
                                    if unsent:
                                        yield bytes(unsent)
                                    if raw_body is not None:
                                        if openai_body is not None:
                                            usage = chat_usage(json.loads(raw_body)) or usage
                                        else:
                                            parsed_usage, response_metadata = _parse_json_response(bytes(raw_body))
                                            usage = parsed_usage or usage
                                    if openai_body is None:
                                        observe_anthropic_response(
                                            request_id=request_id,
                                            account_id=account.id,
                                            provider_name=provider_name,
                                            requested_model=upstream_requested_model(body_payload, payload.model),
                                            metadata=response_metadata,
                                        )

                                    if stream_error is not None:
                                        stream_error_type = stream_error.error.type or "unknown"
                                        logger.warning(
                                            "anthropic_stream_error_event request_id=%s account_id=%s "
                                            "error_type=%s message=%s",
                                            request_id,
                                            account.id,
                                            stream_error_type,
                                            stream_error.error.message,
                                        )
                                        if stream_error_type in (
                                            "rate_limit_error",
                                            "rate_limit_exceeded",
                                            "usage_limit_reached",
                                        ):
                                            await self._load_balancer.mark_rate_limit(
                                                account, UpstreamError(message=stream_error.error.message)
                                            )
                                        elif stream_error_type in ("insufficient_quota", "quota_exceeded"):
                                            await self._load_balancer.mark_quota_exceeded(
                                                account, UpstreamError(message=stream_error.error.message)
                                            )
                                        elif is_client_stream_error(stream_error_type):
                                            await circuit_guard.record_success()
                                        else:
                                            await self._load_balancer.record_error(account)
                                        await self._record_stream_outcome(
                                            **stream_log_ctx,
                                            status="error",
                                            error_code=f"stream_error_{stream_error_type}",
                                            error_message=stream_error.error.message,
                                            usage=usage,
                                            latency_first_token_ms=latency_first_token_ms,
                                            response_metadata=response_metadata,
                                        )
                                        return

                                    await circuit_guard.record_success()
                                    await self._load_balancer.record_success(account)
                                    if tripwire_error is None:
                                        await quota_cooldown_store.clear(
                                            self._repo_factory, account.id, quota_key=quota_key
                                        )
                                    completion_status = (
                                        "interrupted"
                                        if response_metadata.stop_reason in ("tool_use", "pause_turn")
                                        else "success"
                                    )
                                    await self._record_stream_outcome(
                                        **stream_log_ctx,
                                        status=completion_status,
                                        usage=usage,
                                        latency_first_token_ms=latency_first_token_ms,
                                        response_metadata=response_metadata,
                                    )
                                    return
                            stall = stall_catcher.stall
                            if stall is None:
                                continue

                            await circuit_guard.record_failure(stall)
                            logger.warning(
                                "anthropic_upstream_stall request_id=%s account_id=%s phase=%s bound_seconds=%g "
                                "streamed_bytes=%s",
                                request_id,
                                account.id,
                                stall.phase,
                                stall.seconds,
                                streamed_bytes,
                            )

                            await self._shielded(
                                self._record_stall(
                                    account,
                                    stall,
                                    reservation=api_key_reservation if streamed_bytes else None,
                                    provider_name=provider_name,
                                    request_id=request_id,
                                    model=payload.model,
                                    reasoning_effort=reasoning_effort,
                                    started_at=started_at,
                                    api_key=api_key,
                                    session_id=session_id,
                                    useragent=useragent,
                                    useragent_group=useragent_group,
                                    usage=usage,
                                    latency_first_token_ms=latency_first_token_ms,
                                    cache_creation_tier=cache_creation_tier,
                                    unified_headers=unified_headers,
                                    quota_observed_at=quota_observed_at,
                                    unified_5h_utilization=unified_5h_utilization,
                                    unified_7d_utilization=unified_7d_utilization,
                                    response_metadata=response_metadata,
                                )
                            )
                            if not streamed_bytes:
                                last_stall = stall
                                last_error_status = 529
                                last_error_message = str(stall)
                                continue

                            error_event = json.dumps(
                                {"type": "error", "error": {"type": "overloaded_error", "message": str(stall)}},
                                separators=(",", ":"),
                            )
                            yield f"event: error\ndata: {error_event}\n\n".encode()
                            return
                        except (aiohttp.ClientError, TimeoutError, UpstreamStallTimeout) as exc:
                            if circuit_guard is not None:
                                await circuit_guard.record_failure(exc)
                            raise
                        except AnthropicProxyError as exc:
                            if circuit_guard is not None and exc.code == "upstream_unreachable":
                                await circuit_guard.record_failure(exc)
                            raise
                        finally:
                            if circuit_guard is not None:
                                await circuit_guard.release()
                            if not keep_lease:
                                await lease_holder.release()
                except WarmupBusy:
                    continue
                except upload_admission.UploadAdmissionTimeout as exc:
                    code, message = _upload_admission_error(exc)
                    await self._persist_request_log(
                        account=last_account,
                        provider_name=provider_name,
                        request_id=request_id,
                        model=payload.model,
                        reasoning_effort=reasoning_effort,
                        started_at=started_at,
                        status="error",
                        error_code=code,
                        error_message=message,
                        api_key=api_key,
                        session_id=session_id,
                        useragent=useragent,
                        useragent_group=useragent_group,
                    )
                    raise AnthropicProxyError(503, message, code=code) from exc
                except AnthropicProxyError as exc:
                    fallback = model_error or (mirror_error if last_error_message is None else None)
                    if fallback is not None and pool_exhausted(exc, provider_name):
                        await self._release_api_key_reservation(api_key_reservation)
                        raise fallback from exc
                    if exc.code == "upstream_request_timeout":
                        raise
                    if last_stall is not None:
                        raise AnthropicProxyError(529, str(last_stall), code="overloaded_error") from exc
                    if last_error_status in TRANSIENT_UPSTREAM_STATUSES:
                        raise AnthropicProxyError(
                            last_error_status,
                            last_error_message or "Upstream unavailable",
                            code=exhausted_error_code(last_error_status, no_available_accounts_code(provider_name)),
                        ) from exc
                    if last_error_status == 403 and pool_exhausted(exc, provider_name):
                        await self._release_api_key_reservation(api_key_reservation)
                        raise AnthropicProxyError(
                            403,
                            last_error_message or "Permission denied",
                            code=error_type_for_status(403),
                        ) from exc
                    if not streamed_bytes and pool_wait_should_hold(
                        exc, wait_enabled=wait_enabled, deadline=wait_deadline
                    ):
                        pending_wait_error = exc
                        account_override = None
                        continue
                    raise

                fallback = model_error or (mirror_error if last_error_message is None else None)
                if fallback is not None:
                    await self._release_api_key_reservation(api_key_reservation)
                    raise fallback
                if last_stall is not None:
                    await self._release_api_key_reservation(api_key_reservation)
                    raise AnthropicProxyError(529, str(last_stall), code="overloaded_error")
                message = last_error_message or f"No available {provider_label(provider_name)} accounts"
                eligibility = await self._provider_quota_eligibility(provider_name, quota_key, model=payload.model)
                exhausted_error = AnthropicProxyError(
                    last_error_status or 503,
                    message,
                    code=exhausted_error_code(last_error_status, no_available_accounts_code(provider_name)),
                    retry_at=None if last_error_status in TRANSIENT_UPSTREAM_STATUSES else eligibility.next_reset_at,
                )
                if pool_wait_should_hold(exhausted_error, wait_enabled=wait_enabled, deadline=wait_deadline):
                    pending_wait_error = exhausted_error
                    account_override = None
                    continue
                await self._release_api_key_reservation(api_key_reservation)
                await self._persist_request_log(
                    account=last_account,
                    provider_name=provider_name,
                    request_id=request_id,
                    model=payload.model,
                    reasoning_effort=reasoning_effort,
                    started_at=started_at,
                    status="error",
                    error_code=exhausted_error.code,
                    error_message=message,
                    api_key=api_key,
                    session_id=session_id,
                    useragent=useragent,
                    useragent_group=useragent_group,
                )
                raise exhausted_error

        async def body() -> AsyncIterator[bytes]:
            stream = _stream_body()
            try:
                async for chunk in stream:
                    yield chunk
            finally:
                await close_async_iterator(stream)
                await lease_holder.release()

        try:
            if first_account is not None:
                selected_account_ids.add(first_account.id)
            raw_body = body()
            return AnthropicProxyStream(
                body=self._release_on_early_disconnect(
                    selection_refusal.watch(anchor.watch(raw_body), refuse),
                    api_key_reservation,
                    lease_holder=lease_holder,
                    close_target=raw_body,
                ),
                media_type=media_type,
            )
        except BaseException:
            await lease_holder.release()
            raise

    async def resolve_message_request(
        self,
        payload: AnthropicMessageRequest,
    ) -> AnthropicResolvedMessageRequest:
        requested_model = payload.model
        effective_model = resolve_planner_model(requested_model)
        if effective_model != requested_model:
            payload = payload.model_copy(update={"model": effective_model})
        provider_name = messages_provider_name(payload)
        quota_key = messages_quota_key(payload, provider_name=provider_name)
        return AnthropicResolvedMessageRequest(
            payload=with_route_model_identity(payload),
            provider_name=provider_name,
            quota_key=quota_key,
        )

__all__ = [
    "AnthropicCountTokensResult",
    "AnthropicFrameResult",
    "AnthropicProxyService",
    "AnthropicProxyStream",
    "AnthropicResolvedCountTokensRequest",
    "AnthropicResolvedMessageRequest",
    "_ANTHROPIC_EXTRA_USAGE_QUOTA_KEY",
    "_ANTHROPIC_FABLE_ACCESS_QUOTA_KEY",
    "_ANTHROPIC_FABLE_ACCESS_WINDOW",
    "_ANTHROPIC_FABLE_SCOPED_WEEKLY_QUOTA_KEY",
    "_ANTHROPIC_FABLE_SCOPED_WEEKLY_WINDOW",
    "_FABLE_SCOPED_FRESH_SECONDS",
    "_FRAME_UNAVAILABLE_STATUSES",
    "_anthropic_sticky_key",
    "_upload_admission_error",
    "anthropic_request_session_id",
    "is_fable_model",
]
