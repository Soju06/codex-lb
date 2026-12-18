from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeVar, cast

import aiohttp

from app.core.auth.refresh import RefreshError
from app.core.balancer import (
    TRAFFIC_CLASS_FOREGROUND,
    TRAFFIC_CLASS_OPPORTUNISTIC,
    ResetPreferenceWindow,
    RoutingStrategy,
    TrafficClass,
)
from app.core.clients.proxy import (
    CodexControlRequestPrivacyPolicy,
    CodexControlResponse,
    ProxyResponseError,
    UpstreamProxyRouteTrace,
    filter_inbound_headers,
)
from app.core.clients.proxy import codex_control_request as core_codex_control_request
from app.core.clock import clock_for, scheduler_for
from app.core.config.settings import get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.errors import openai_error
from app.core.openai.images import V1ImageUsage
from app.core.resilience.toggles import bind_resilience_toggles
from app.core.types import JsonValue
from app.core.upstream_proxy import ResolvedUpstreamRoute, UpstreamProxyRouteError
from app.core.utils.request_id import ensure_request_id, get_request_id
from app.core.utils.shared_future import (
    _await_cleanup_deferring_cancellation,
    _await_task_deferring_cancellation,
)
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal, sqlite_writer_section
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy._service.support import _request_log_client_fields, _RequestLogFailureMetadata
from app.modules.proxy.affinity import _AffinityPolicy, _sticky_key_for_codex_control_request
from app.modules.proxy.context_codec import (
    MAX_CONTEXT_BYTES,
    MAX_HISTORY_ACCOUNTS,
    HistoryPartition,
    context_error,
    context_session_id,
    pack_history,
)
from app.modules.proxy.context_dispatch import get_context_dispatch_cache
from app.modules.proxy.context_repository import ContextRepository
from app.modules.proxy.helpers import _header_account_id, _normalize_error_code, _parse_openai_error
from app.modules.proxy.load_balancer import (
    AccountLease,
    AccountSelection,
    effective_account_concurrency_caps,
    effective_routing_tunables,
)
from app.modules.proxy.selection_errors import selection_failure_response

if TYPE_CHECKING:
    from app.modules.proxy.service import ProxyService

logger = logging.getLogger("app.modules.proxy.service")
T = TypeVar("T")


class _CodexControlServiceProtocol(Protocol):
    _encryptor: Any
    _load_balancer: Any

    async def _select_account_with_budget_compatible(self, deadline: float, **kwargs: object) -> AccountSelection: ...
    async def _select_account_with_budget(self, deadline: float, **kwargs: Any) -> AccountSelection: ...
    async def _select_codex_control_account_without_budget(
        self,
        *,
        affinity: _AffinityPolicy,
        api_key: ApiKeyData | None,
        traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
        prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> Account | None: ...
    async def _ensure_previsible_unary_fresh_with_failover(
        self,
        account: Account,
        *,
        deadline: float,
        request_id: str,
        kind: str,
        select_next_account: Callable[[set[str]], Awaitable[AccountSelection]],
        strict_account_id: str | None = None,
        force: bool = False,
        max_account_attempts: int = 2,
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> Account: ...
    async def _retry_previsible_unary_call_failover(
        self,
        exc: ProxyResponseError,
        account: Account,
        *,
        deadline: float,
        select_next_account: Callable[[set[str]], Awaitable[AccountSelection]],
        call_next: Callable[[Account], Awaitable[CodexControlResponse]],
        strict_account_id: str | None = None,
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> tuple[Account, CodexControlResponse] | None: ...
    async def _ensure_fresh_with_budget_or_auth_error(
        self,
        account: Account,
        *,
        force: bool = False,
        timeout_seconds: float,
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> Account: ...
    async def _handle_proxy_error(
        self,
        account: Account,
        exc: ProxyResponseError,
        *,
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> None: ...
    async def _write_request_log(self, **kwargs: Any) -> None: ...
    async def _resolve_upstream_route_for_account(
        self, account: Account, *, operation: str
    ) -> ResolvedUpstreamRoute | None: ...


def _service_core_codex_control_request() -> Callable[..., Awaitable[CodexControlResponse]]:
    service_module = sys.modules.get("app.modules.proxy.service")
    if service_module is not None:
        return cast(
            Callable[..., Awaitable[CodexControlResponse]],
            getattr(service_module, "core_codex_control_request", core_codex_control_request),
        )
    return core_codex_control_request


def _service_global_or(name: str, fallback: T) -> T:
    service_module = sys.modules.get("app.modules.proxy.service")
    if service_module is None:
        return fallback
    return cast(T, getattr(service_module, name, fallback))


def _service_get_settings() -> Any:
    return _service_global_or("get_settings", get_settings)()


def _service_get_settings_cache() -> Any:
    return _service_global_or("get_settings_cache", get_settings_cache)()


def _service_time() -> Any:
    return _service_global_or("time", time)


def _service_global(name: str) -> Any:
    service_module = sys.modules.get("app.modules.proxy.service")
    if service_module is None:
        raise RuntimeError("app.modules.proxy.service is not loaded")
    return getattr(service_module, name)


def _remaining_budget_seconds(deadline: float) -> float:
    return cast(Callable[[float], float], _service_global("_remaining_budget_seconds"))(deadline)


def _raise_proxy_budget_exhausted() -> NoReturn:
    cast(Callable[[], NoReturn], _service_global("_raise_proxy_budget_exhausted"))()


def _raise_proxy_unavailable(message: str) -> NoReturn:
    cast(Callable[[str], NoReturn], _service_global("_raise_proxy_unavailable"))(message)


def _request_log_failure_metadata(exc: ProxyResponseError) -> _RequestLogFailureMetadata:
    return cast(
        Callable[[ProxyResponseError], _RequestLogFailureMetadata], _service_global("_request_log_failure_metadata")
    )(exc)


def _proxy_response_failed_account(exc: ProxyResponseError, fallback: Account) -> Account:
    return cast(Callable[[ProxyResponseError, Account], Account], _service_global("_proxy_response_failed_account"))(
        exc, fallback
    )


def _refresh_error_failed_account(exc: RefreshError, fallback: Account) -> Account:
    return cast(Callable[[RefreshError, Account], Account], _service_global("_refresh_error_failed_account"))(
        exc, fallback
    )


def _prefer_earlier_reset_window(settings: Any) -> ResetPreferenceWindow:
    return cast(Callable[[Any], ResetPreferenceWindow], _service_global("_prefer_earlier_reset_window"))(settings)


def _routing_strategy(settings: Any) -> RoutingStrategy:
    return cast(Callable[[Any], RoutingStrategy], _service_global("_routing_strategy"))(settings)


def _sticky_reallocation_primary_budget_threshold_pct(settings: Any) -> float:
    return cast(
        Callable[[Any], float],
        _service_global("_sticky_reallocation_primary_budget_threshold_pct"),
    )(settings)


def _sticky_reallocation_secondary_budget_threshold_pct(settings: Any) -> float:
    return cast(
        Callable[[Any], float],
        _service_global("_sticky_reallocation_secondary_budget_threshold_pct"),
    )(settings)


def _detached_account_copy(account: Account) -> Account:
    data = {column.name: getattr(account, column.name) for column in Account.__table__.columns}
    return Account(**data)


_FAILED_ACCOUNT_ATTR = "_codex_lb_failed_account"
_REQUEST_TRANSPORT_HTTP = "http"


class _ContextManagementMixin:
    async def codex_context_request(
        self,
        path: str,
        *,
        payload: bytes,
        headers: Mapping[str, str],
        query_params: Sequence[tuple[str, str]],
        api_key: ApiKeyData,
    ) -> CodexControlResponse:
        proxy = cast("ProxyService", self)
        clock = clock_for(proxy)
        started = clock.monotonic()
        status = "error"
        try:
            response = await self._codex_context_request(
                path,
                payload=payload,
                headers=headers,
                query_params=query_params,
                api_key=api_key,
            )
            status = "success"
            return response
        finally:
            await proxy._write_request_log(
                account_id=None,
                api_key=api_key,
                request_id=get_request_id() or ensure_request_id(None),
                model=None,
                latency_ms=int((clock.monotonic() - started) * 1000),
                status=status,
                transport="http",
                request_kind="codex_context",
            )

    async def _codex_context_request(
        self,
        path: str,
        *,
        payload: bytes,
        headers: Mapping[str, str],
        query_params: Sequence[tuple[str, str]],
        api_key: ApiKeyData,
    ) -> CodexControlResponse:
        proxy = cast("ProxyService", self)
        if len(payload) > MAX_CONTEXT_BYTES:
            raise context_error("context_request_too_large", 413)
        try:
            body: JsonValue = json.loads(payload)
        except (ValueError, UnicodeError):
            raise context_error("context_identity_invalid", 400) from None
        context = body.get("context") if isinstance(body, dict) else None
        sid = context_session_id(context.get("session_id")) if isinstance(context, dict) else None
        agent = context.get("current_agent_name") if isinstance(context, dict) else None
        if (
            sid is None
            or not isinstance(agent, str)
            or not (agent == "/root" or agent.startswith("/root/"))
            or len(agent) > 1024
        ):
            raise context_error("context_identity_invalid", 400)
        if not (await get_settings_cache().get()).api_key_auth_enabled:
            raise context_error("context_proxy_auth_required", 409)
        clock, scheduler = clock_for(proxy), scheduler_for(proxy)
        deadline = clock.monotonic() + 30
        async with SessionLocal() as session:
            row = await ContextRepository(session).get(sid, api_key.id)
            owner_id = row.owner_account_id if row else None
        if owner_id is None:
            affinity = _sticky_key_for_codex_control_request(
                {**headers, "session_id": sid, "thread-id": sid},
                codex_session_affinity=True,
            )
            account = await proxy._select_codex_control_account_without_budget(
                affinity=affinity,
                api_key=api_key,
                privacy_policy=CodexControlRequestPrivacyPolicy.PRIVATE_CONTEXT,
            )
            if account is None:
                raise context_error("context_owner_unavailable", 503)
            async with sqlite_writer_section(), SessionLocal() as session:
                row = await ContextRepository(session).bind(sid, api_key.id, account.id)
                owner_id = row.owner_account_id
                await session.commit()
        get_context_dispatch_cache().remember(sid, api_key.id)
        async with SessionLocal() as session:
            account_ids = (
                await ContextRepository(session).participants(sid) if path.startswith("alpha/history/") else []
            )
        account_ids = account_ids or [owner_id]
        if len(account_ids) > MAX_HISTORY_ACCOUNTS:
            raise context_error("context_history_too_many_accounts", 503)
        if api_key.account_assignment_scope_enabled and not set(account_ids) <= set(api_key.assigned_account_ids):
            raise context_error("context_scope_mismatch", 403)

        # Every task gets its own DB scope; nothing is held across network I/O.
        async def call(account_id: str) -> CodexControlResponse:
            async with SessionLocal() as session:
                stored = await session.get(Account, account_id)
                if stored is None or stored.status in (AccountStatus.PAUSED, AccountStatus.DEACTIVATED):
                    raise context_error("context_owner_unavailable", 503)
                account = _detached_account_copy(stored)
            account = await proxy._ensure_fresh_with_budget_or_auth_error(
                account,
                timeout_seconds=max(0.01, deadline - clock.monotonic()),
                privacy_policy=CodexControlRequestPrivacyPolicy.PRIVATE_CONTEXT,
            )
            route = await proxy._resolve_upstream_route_for_account(account, operation="codex_context")

            async def send() -> CodexControlResponse:
                return await _service_core_codex_control_request()(
                    path,
                    method="POST",
                    payload=payload,
                    query_params=query_params,
                    headers=filter_inbound_headers(headers),
                    access_token=proxy._encryptor.decrypt(account.access_token_encrypted),
                    account_id=_header_account_id(account.chatgpt_account_id),
                    timeout_seconds=max(0.01, deadline - clock.monotonic()),
                    route=route,
                    allow_direct_egress=route is None,
                    privacy_policy=CodexControlRequestPrivacyPolicy.PRIVATE_CONTEXT,
                )

            try:
                response = await send()
            except ProxyResponseError as exc:
                if exc.status_code != 401:
                    raise
                # A rejected authentication attempt may refresh once on its owner.
                # Never retry an ambiguous write or select a replacement owner.
                account = await proxy._ensure_fresh_with_budget(
                    account,
                    force=True,
                    timeout_seconds=max(0.01, deadline - clock.monotonic()),
                    privacy_policy=CodexControlRequestPrivacyPolicy.PRIVATE_CONTEXT,
                )
                response = await send()
            if not 200 <= response.status_code < 300:
                raise context_error("context_backend_unavailable", response.status_code)
            # Successful notes access says nothing about the model's quota.
            return response

        with scheduler.fail_after(max(0.01, deadline - clock.monotonic())):
            if len(account_ids) == 1:
                response = await call(account_ids[0])
                if len(response.body) > MAX_CONTEXT_BYTES:
                    raise context_error("context_result_too_large", 502)
                if path == "alpha/notes/v2/thread_hint":
                    return response
                try:
                    result = json.loads(response.body)
                except ValueError:
                    raise context_error("context_result_invalid", 502) from None
                if not isinstance(result, dict):
                    raise context_error("context_result_invalid", 502)
                return CodexControlResponse(
                    status_code=response.status_code,
                    body=pack_history(
                        api_key.id,
                        sid,
                        [HistoryPartition(account_id=account_ids[0], result=result)],
                        kind="history" if path.startswith("alpha/history/") else "notes",
                    ),
                    headers=response.headers,
                )
            semaphore = asyncio.Semaphore(4)

            async def partition(account_id: str) -> HistoryPartition:
                async with semaphore:
                    response = await call(account_id)
                if len(response.body) > MAX_CONTEXT_BYTES:
                    raise context_error("context_result_too_large", 502)
                try:
                    result = json.loads(response.body)
                except ValueError:
                    raise context_error("context_result_invalid", 502) from None
                if not isinstance(result, dict):
                    raise context_error("context_result_invalid", 502)
                return HistoryPartition(account_id=account_id, result=result)

            tasks: list[asyncio.Task[HistoryPartition]] = []

            async def drain_partitions() -> None:
                await asyncio.gather(*tasks, return_exceptions=True)

            try:
                for account_id in account_ids:
                    tasks.append(scheduler.create_task(partition(account_id)))
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    # Finish sibling cleanup even inside a cancelled request scope.
                    _, cancellation = await _await_task_deferring_cancellation(
                        scheduler.create_task(drain_partitions())
                    )
                    if cancellation is not None:
                        raise cancellation
            return CodexControlResponse(
                status_code=200,
                body=pack_history(api_key.id, sid, [task.result() for task in tasks]),
                headers={"content-type": "application/json"},
            )


class _CodexControlMixin(_ContextManagementMixin):
    async def _select_codex_control_account_without_budget(
        self,
        *,
        affinity: _AffinityPolicy,
        api_key: ApiKeyData | None,
        traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
        prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> Account | None:
        proxy = cast(_CodexControlServiceProtocol, self)
        scoped_account_ids = (
            set(api_key.assigned_account_ids)
            if api_key is not None and api_key.account_assignment_scope_enabled
            else None
        )
        settings = await _service_get_settings_cache().get()
        bind_resilience_toggles(settings)  # C2-3 resilience toggles
        if _routing_strategy(settings) == "single_account":
            selected_account_id = (settings.single_account_id or "").strip()
            if not selected_account_id:
                return None
            if scoped_account_ids is not None and selected_account_id not in scoped_account_ids:
                return None
            scoped_account_ids = {selected_account_id}
        selection = await proxy._load_balancer.select_account(
            dashboard_settings=settings,  # C2-3 resilience toggles
            sticky_key=affinity.selection_key,
            sticky_kind=affinity.kind,
            reallocate_sticky=affinity.reallocate_sticky,
            sticky_source=affinity.codex_session_source,
            legacy_sticky_key=affinity.legacy_selection_key,
            legacy_continuity_source=affinity.legacy_continuity_source,
            sticky_seed_key=affinity.seed_selection_key,
            sticky_seed_kind=affinity.seed_selection_kind,
            sticky_max_age_seconds=affinity.max_age_seconds,
            account_ids=scoped_account_ids,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            redact_sensitive_details=privacy_policy.redacts_sensitive_details,
            routing_strategy=_routing_strategy(settings),
            budget_threshold_pct=_sticky_reallocation_primary_budget_threshold_pct(settings),
            secondary_budget_threshold_pct=_sticky_reallocation_secondary_budget_threshold_pct(settings),
            traffic_class=traffic_class,
            concurrency_caps=effective_account_concurrency_caps(settings),
            routing_tunables=effective_routing_tunables(settings),
        )
        if selection.account is None:
            return None
        return _detached_account_copy(selection.account)

    async def codex_control_request(
        self,
        path: str,
        *,
        method: str,
        payload: bytes | None,
        query_params: Mapping[str, str] | Sequence[tuple[str, str]],
        headers: Mapping[str, str],
        codex_session_affinity: bool = True,
        body_session_id: str | None = None,
        allow_cross_account_retry: bool = True,
        api_key: ApiKeyData | None = None,
        success_gate: Callable[[str, CodexControlResponse], Awaitable[bool]] | None = None,
        image_model: str | None = None,
        image_usage: V1ImageUsage | None = None,
        privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    ) -> CodexControlResponse:
        proxy = cast(_CodexControlServiceProtocol, self)
        filtered = filter_inbound_headers(headers)
        normalized_path = path.strip("/")
        effective_privacy_policy = (
            CodexControlRequestPrivacyPolicy.PRIVATE_REALTIME if normalized_path == "realtime/calls" else privacy_policy
        )
        sensitive_realtime_request = effective_privacy_policy.redacts_sensitive_details
        useragent, useragent_group, conversation_id = _request_log_client_fields(headers)
        request_id = get_request_id() or ensure_request_id(None)
        start = _service_time().monotonic()
        base_settings = _service_get_settings()
        deadline = start + base_settings.proxy_request_budget_seconds
        settings = await _service_get_settings_cache().get()
        bind_resilience_toggles(settings, startup_settings=base_settings)  # C2-3 resilience toggles
        affinity = _sticky_key_for_codex_control_request(
            headers,
            codex_session_affinity=codex_session_affinity,
            body_session_id=body_session_id,
        )
        # Image models are not text catalog entries. The API has already enforced the image model.
        selection_model = api_key.enforced_model if api_key is not None and image_model is None else None
        routing_strategy = _routing_strategy(settings)
        account_id_value: str | None = None
        log_status = "error"
        log_error_code: str | None = None
        log_error_message: str | None = None
        failure_metadata = _RequestLogFailureMetadata()
        route_mode: str | None = None
        route_pool_id: str | None = None
        route_endpoint_id: str | None = None
        route_fallback_used: bool | None = None
        route_fail_closed_reason: str | None = None
        request_kind = f"codex_control_{normalized_path.replace('/', '_')}"

        lease: AccountLease | None = None

        async def _release_image_slot() -> None:
            nonlocal lease
            if lease is not None:
                current, lease = lease, None
                cancelled = await _await_cleanup_deferring_cancellation(
                    proxy._load_balancer.release_account_lease(current), scheduler=scheduler_for(proxy)
                )
                if cancelled is not None:
                    raise cancelled

        def _account_id_for_log(account_id: str) -> str:
            if not sensitive_realtime_request:
                return account_id
            return "<redacted>"

        async def _handle_proxy_error(account: Account, exc: ProxyResponseError) -> None:
            if sensitive_realtime_request:
                await proxy._handle_proxy_error(
                    account,
                    exc,
                    privacy_policy=effective_privacy_policy,
                )
                return
            await proxy._handle_proxy_error(account, exc)

        async def _finalize_success(
            successful_account: Account,
            response: CodexControlResponse,
        ) -> CodexControlResponse:
            nonlocal account_id_value, log_status
            account_id_value = successful_account.id
            gate_succeeded = (
                image_model is not None or success_gate is None or await success_gate(successful_account.id, response)
            )
            log_status = "success" if gate_succeeded else "error"
            return response

        try:
            selection = await proxy._select_account_with_budget_compatible(
                deadline,
                request_id=request_id,
                kind=request_kind,
                api_key=api_key,
                affinity_policy=affinity,
                prefer_earlier_reset_accounts=settings.prefer_earlier_reset_accounts,
                prefer_earlier_reset_window=_prefer_earlier_reset_window(settings),
                routing_strategy=routing_strategy,
                model=selection_model,
                lease_kind="stream" if image_model is not None else None,
                redact_sensitive_details=sensitive_realtime_request,
            )
            lease = selection.lease
            account = selection.account
            if not account and image_model is None:
                account = await proxy._select_codex_control_account_without_budget(
                    affinity=affinity,
                    api_key=api_key,
                    traffic_class=TRAFFIC_CLASS_OPPORTUNISTIC
                    if api_key is not None and api_key.traffic_class == TRAFFIC_CLASS_OPPORTUNISTIC
                    else TRAFFIC_CLASS_FOREGROUND,
                    prefer_earlier_reset_window=_prefer_earlier_reset_window(settings),
                    privacy_policy=effective_privacy_policy,
                )
            if account is None:
                log_error_code = selection.error_code or "no_accounts"
                log_error_message = selection.error_message or "No active accounts available"
                status_code, error_payload = selection_failure_response(selection)
                raise ProxyResponseError(status_code, error_payload)
            account_id_value = account.id

            async def _call_control(target: Account) -> CodexControlResponse:
                nonlocal route_fallback_used, route_mode, route_pool_id, route_endpoint_id
                access_token = proxy._encryptor.decrypt(target.access_token_encrypted)
                upstream_account_id = _header_account_id(target.chatgpt_account_id)
                remaining_budget = _remaining_budget_seconds(deadline)
                if remaining_budget <= 0:
                    logger.warning(
                        "Codex control request budget exhausted before upstream call request_id=%s path=%s "
                        "account_id=%s",
                        request_id,
                        path,
                        _account_id_for_log(target.id),
                    )
                    _raise_proxy_budget_exhausted()
                route = await proxy._resolve_upstream_route_for_account(target, operation=request_kind)
                if route is not None:
                    route_mode = route.mode
                    route_pool_id = route.pool_id
                    route_endpoint_id = route.endpoint_id
                route_trace = UpstreamProxyRouteTrace()
                try:
                    result = await _service_core_codex_control_request()(
                        path,
                        method=method,
                        payload=payload,
                        query_params=query_params,
                        headers=filtered,
                        access_token=access_token,
                        account_id=upstream_account_id,
                        timeout_seconds=remaining_budget,
                        route=route,
                        allow_direct_egress=route is None,
                        route_trace=route_trace,
                        privacy_policy=effective_privacy_policy,
                    )
                    # Validate here, before any initial or replacement account is credited with success.
                    if (
                        image_model is not None
                        and success_gate is not None
                        and not await success_gate(target.id, result)
                    ):
                        raise ProxyResponseError(
                            502, openai_error("invalid_response", "Invalid native Images response")
                        )
                    return result
                finally:
                    if route_trace.mode is not None:
                        route_mode = route_trace.mode
                        route_pool_id = route_trace.pool_id
                        route_endpoint_id = route_trace.endpoint_id
                        route_fallback_used = route_trace.fallback_used

            async def _select_control_failover(excluded_account_ids: set[str]) -> AccountSelection:
                nonlocal lease
                await _release_image_slot()
                selection = await proxy._select_account_with_budget(
                    deadline,
                    request_id=request_id,
                    kind=request_kind,
                    api_key=api_key,
                    sticky_key=affinity.selection_key,
                    sticky_kind=affinity.kind,
                    reallocate_sticky=affinity.reallocate_sticky,
                    sticky_source=affinity.codex_session_source,
                    legacy_sticky_key=affinity.legacy_selection_key,
                    legacy_continuity_source=affinity.legacy_continuity_source,
                    sticky_seed_key=affinity.seed_selection_key,
                    sticky_seed_kind=affinity.seed_selection_kind,
                    sticky_max_age_seconds=affinity.max_age_seconds,
                    prefer_earlier_reset_accounts=settings.prefer_earlier_reset_accounts,
                    prefer_earlier_reset_window=_prefer_earlier_reset_window(settings),
                    routing_strategy=routing_strategy,
                    model=selection_model,
                    lease_kind="stream" if image_model is not None else None,
                    exclude_account_ids=excluded_account_ids,
                    redact_sensitive_details=sensitive_realtime_request,
                )

                lease = selection.lease
                return selection

            try:
                if allow_cross_account_retry:
                    account = await proxy._ensure_previsible_unary_fresh_with_failover(
                        account,
                        deadline=deadline,
                        request_id=request_id,
                        kind=request_kind,
                        select_next_account=_select_control_failover,
                        privacy_policy=effective_privacy_policy,
                    )
                else:
                    account = await proxy._ensure_fresh_with_budget_or_auth_error(
                        account,
                        timeout_seconds=_remaining_budget_seconds(deadline),
                        privacy_policy=effective_privacy_policy,
                    )
                account_id_value = account.id
                response = await _call_control(account)
                await proxy._load_balancer.record_success(account)
                return await _finalize_success(account, response)
            except RefreshError as refresh_exc:
                if refresh_exc.is_permanent:
                    failed_account = _refresh_error_failed_account(refresh_exc, account)
                    account_id_value = failed_account.id
                    await proxy._load_balancer.mark_permanent_failure(failed_account, refresh_exc.code)
                raise ProxyResponseError(
                    401,
                    openai_error(
                        "invalid_api_key",
                        refresh_exc.message,
                        error_type="invalid_request_error",
                    ),
                ) from refresh_exc
            except ProxyResponseError as exc:
                if not allow_cross_account_retry:
                    failed_account = _proxy_response_failed_account(exc, account)
                    account_id_value = failed_account.id
                    await _handle_proxy_error(failed_account, exc)
                    raise
                # A disconnect before headers does not prove the image POST was never processed.
                if exc.status_code != 401 and image_model is None:
                    failover = await proxy._retry_previsible_unary_call_failover(
                        exc,
                        account,
                        deadline=deadline,
                        select_next_account=_select_control_failover,
                        call_next=_call_control,
                        privacy_policy=effective_privacy_policy,
                    )
                    if failover is not None:
                        account, response = failover
                        return await _finalize_success(account, response)
                if exc.status_code == 401:
                    try:
                        remaining_budget = _remaining_budget_seconds(deadline)
                        if remaining_budget <= 0:
                            logger.warning(
                                "Codex control request budget exhausted before forced refresh retry request_id=%s "
                                "path=%s account_id=%s",
                                request_id,
                                path,
                                _account_id_for_log(account.id),
                            )
                            _raise_proxy_budget_exhausted()
                        try:
                            account = await proxy._ensure_previsible_unary_fresh_with_failover(
                                account,
                                deadline=deadline,
                                request_id=request_id,
                                kind=request_kind,
                                select_next_account=_select_control_failover,
                                force=True,
                                privacy_policy=effective_privacy_policy,
                            )
                        except ProxyResponseError as refresh_failover_exc:
                            failed_account = _proxy_response_failed_account(refresh_failover_exc, account)
                            account_id_value = failed_account.id
                            await _handle_proxy_error(failed_account, refresh_failover_exc)
                            raise
                        account_id_value = account.id
                        try:
                            response = await _call_control(account)
                            await proxy._load_balancer.record_success(account)
                            return await _finalize_success(account, response)
                        except ProxyResponseError as retry_exc:
                            await _handle_proxy_error(account, retry_exc)
                            if retry_exc.status_code == 401:
                                selection = await _select_control_failover({account.id})
                                if selection.account is not None:
                                    account = selection.account
                                    account_id_value = account.id
                                    if sensitive_realtime_request:
                                        account = await proxy._ensure_fresh_with_budget_or_auth_error(
                                            account,
                                            timeout_seconds=_remaining_budget_seconds(deadline),
                                            privacy_policy=effective_privacy_policy,
                                        )
                                    else:
                                        account = await proxy._ensure_fresh_with_budget_or_auth_error(
                                            account,
                                            timeout_seconds=_remaining_budget_seconds(deadline),
                                        )
                                    try:
                                        response = await _call_control(account)
                                        await proxy._load_balancer.record_success(account)
                                        return await _finalize_success(account, response)
                                    except ProxyResponseError as failover_exc:
                                        await _handle_proxy_error(account, failover_exc)
                                        raise
                            raise
                    except RefreshError as refresh_exc:
                        if refresh_exc.is_permanent:
                            failed_account = _refresh_error_failed_account(refresh_exc, account)
                            account_id_value = failed_account.id
                            await proxy._load_balancer.mark_permanent_failure(failed_account, refresh_exc.code)
                        raise exc
                    except (aiohttp.ClientError, asyncio.TimeoutError) as timeout_exc:
                        logger.warning(
                            "Codex control forced refresh/connect failed request_id=%s path=%s account_id=%s",
                            request_id,
                            path,
                            _account_id_for_log(account.id),
                            exc_info=not sensitive_realtime_request,
                        )
                        if not sensitive_realtime_request:
                            failure_message = str(timeout_exc) or "Request to upstream timed out"
                        else:
                            failure_message = "Request to upstream failed"
                        _raise_proxy_unavailable(failure_message)
                failed_account = _proxy_response_failed_account(exc, account)
                account_id_value = failed_account.id
                await _handle_proxy_error(failed_account, exc)
                raise
        except ProxyResponseError as exc:
            failed_account = getattr(exc, _FAILED_ACCOUNT_ATTR, None)
            if isinstance(failed_account, Account):
                account_id_value = failed_account.id
            failure_metadata = _request_log_failure_metadata(exc)
            error = _parse_openai_error(exc.payload)
            log_error_code = log_error_code or _normalize_error_code(
                error.code if error else None,
                error.type if error else None,
            )
            log_error_message = log_error_message or (error.message if error else None)
            raise
        except UpstreamProxyRouteError as exc:
            route_fail_closed_reason = exc.reason
            log_error_code = "upstream_proxy_unavailable"
            log_error_message = exc.reason
            raise ProxyResponseError(
                502,
                openai_error("upstream_proxy_unavailable", f"Upstream proxy route unavailable: {exc.reason}"),
            ) from exc
        finally:
            try:
                await _release_image_slot()
            finally:
                await proxy._write_request_log(
                    account_id=None if sensitive_realtime_request else account_id_value,
                    api_key=api_key,
                    request_id=request_id,
                    model=image_model,
                    input_tokens=image_usage.input_tokens if image_usage else None,
                    output_tokens=image_usage.output_tokens if image_usage else None,
                    cached_input_tokens=image_usage.cached_tokens if image_usage else None,
                    latency_ms=int((_service_time().monotonic() - start) * 1000),
                    status=log_status,
                    error_code=None if sensitive_realtime_request else log_error_code,
                    error_message=None if sensitive_realtime_request else log_error_message,
                    transport=_REQUEST_TRANSPORT_HTTP,
                    failure_phase=None if sensitive_realtime_request else failure_metadata.failure_phase,
                    failure_detail=None if sensitive_realtime_request else failure_metadata.failure_detail,
                    failure_exception_type=(
                        None if sensitive_realtime_request else failure_metadata.failure_exception_type
                    ),
                    upstream_status_code=None if sensitive_realtime_request else failure_metadata.upstream_status_code,
                    upstream_error_code=None if sensitive_realtime_request else failure_metadata.upstream_error_code,
                    bridge_stage=None if sensitive_realtime_request else failure_metadata.bridge_stage,
                    upstream_proxy_route_mode=None if sensitive_realtime_request else route_mode,
                    upstream_proxy_pool_id=None if sensitive_realtime_request else route_pool_id,
                    upstream_proxy_endpoint_id=None if sensitive_realtime_request else route_endpoint_id,
                    upstream_proxy_fallback_used=(
                        None if sensitive_realtime_request else (route_fallback_used if route_endpoint_id else None)
                    ),
                    upstream_proxy_fail_closed_reason=(
                        None if sensitive_realtime_request else route_fail_closed_reason
                    ),
                    useragent=useragent,
                    useragent_group=useragent_group,
                    conversation_id=None if sensitive_realtime_request else conversation_id,
                )
