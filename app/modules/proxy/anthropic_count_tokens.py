from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import aiohttp
from yarl import URL

from app.core import upload_admission
from app.core.anthropic.quota_headers import capture_unified_headers
from app.core.anthropic.quota_headers import parse_unified_utilization as _parse_unified_utilization
from app.core.clients import upstream_body
from app.core.clients.http import lease_http_session
from app.core.config.settings import get_settings
from app.core.providers import ANTHROPIC_PROVIDER_NAME, get_anthropic_compat_profile
from app.core.providers.anthropic_strict_params import shape_strict_params
from app.core.utils.request_id import ensure_request_id
from app.db.models import Account, AccountStatus
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy import selection_refusal
from app.modules.proxy._service.support import _request_log_useragent_fields
from app.modules.proxy.account_warmup import WarmupBusy, admitted_http_session
from app.modules.proxy.anthropic_account_guard import (
    AccountLeaseHolder,
    AnthropicCircuitGuard,
    CircuitBreakerOpenError,
    anthropic_session_header,
    circuit_open_error,
    count_tokens_quota_key,
    frame_end_to_end_headers,
    provider_label,
    provider_name_for_model,
    request_id_from_headers,
    resolve_planner_model,
)
from app.modules.proxy.anthropic_bookkeeping import AnthropicBookkeepingMixin
from app.modules.proxy.anthropic_connect_retry import compression_deadline_error
from app.modules.proxy.anthropic_outbound_headers import build_anthropic_headers
from app.modules.proxy.anthropic_proxy_error import AnthropicProxyError, require_claude_code_client
from app.modules.proxy.anthropic_selection import AnthropicSelectionMixin
from app.modules.proxy.anthropic_transport import AnthropicTransport, upstream_base_url
from app.modules.proxy.claude_codex_bridge import estimate_claude_input_tokens
from app.modules.proxy.compat_errors import model_ineligible_error
from app.modules.proxy.mirror_tokens import MirrorTokenRefresh
from app.modules.proxy.reserve_floor import is_owner_traffic

_FRAME_UNAVAILABLE_STATUSES = frozenset(
    {AccountStatus.PAUSED, AccountStatus.REAUTH_REQUIRED, AccountStatus.EXCHANGE_UNCERTAIN, AccountStatus.DEACTIVATED}
)


@dataclass(frozen=True, slots=True)
class AnthropicResolvedCountTokensRequest:
    body: Mapping[str, Any]
    model: str
    provider_name: str


@dataclass(frozen=True, slots=True)
class AnthropicCountTokensResult:
    status_code: int
    body: bytes
    media_type: str


@dataclass(frozen=True, slots=True)
class AnthropicFrameResult:
    status_code: int
    body: bytes
    headers: Mapping[str, str]


def _count_tokens_error_message(raw: bytes) -> str:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", errors="replace").strip()
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
        if isinstance(parsed.get("message"), str):
            return parsed["message"]
    return ""


def _upload_admission_error(exc: upload_admission.UploadAdmissionTimeout) -> tuple[str, str]:
    code = (
        "upload_admission_rejected"
        if isinstance(exc, upload_admission.UploadAdmissionRejected)
        else "upload_admission_timeout"
    )
    return code, upload_admission.failure_message(exc)


class AnthropicCountTokensMixin(
    AnthropicSelectionMixin, AnthropicBookkeepingMixin, MirrorTokenRefresh, AnthropicTransport
):
    async def frame_request(
        self,
        method: str,
        path_and_query: str,
        body: bytes,
        inbound_headers: Mapping[str, str],
        *,
        api_key: ApiKeyData | None = None,
    ) -> AnthropicFrameResult:
        normalized_headers = {key.lower(): value for key, value in inbound_headers.items()}
        session_id = anthropic_session_header(inbound_headers) or normalized_headers.get("x-agent-lb-seat")
        useragent, useragent_group = _request_log_useragent_fields(inbound_headers)
        require_claude_code_client(useragent_group)
        account = await self._frame_account()
        started_at = time.monotonic()
        status = "error"
        error_code = "upstream_error"
        unified_headers: dict[str, str] | None = None
        quota_observed_at: datetime | None = None
        try:
            token = await self._fresh_access_token(account)
            url = URL(upstream_base_url(ANTHROPIC_PROVIDER_NAME).rstrip("/") + path_and_query, encoded=True)
            async with lease_http_session() as session:
                for attempt in range(2):
                    headers = build_anthropic_headers(inbound_headers, token)
                    seat = normalized_headers.get("x-agent-lb-seat")
                    if seat:
                        headers["x-agent-lb-seat"] = seat
                    headers = frame_end_to_end_headers(headers)
                    async with session.request(
                        method,
                        url,
                        headers=headers,
                        data=body,
                        timeout=aiohttp.ClientTimeout(total=30),
                        allow_redirects=False,
                        auto_decompress=False,
                    ) as resp:
                        unified_headers = capture_unified_headers(resp.headers)
                        quota_observed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                        raw = await resp.read()
                        result = AnthropicFrameResult(resp.status, raw, frame_end_to_end_headers(resp.headers))
                    if result.status_code != 401 or attempt == 1:
                        status = "success" if result.status_code < 400 else "error"
                        error_code = None if status == "success" else f"http_{result.status_code}"
                        return result
                    token = await self._fresh_access_token(account, rejected_access_token=token)
        except AnthropicProxyError as exc:
            error_code = exc.code
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise AnthropicProxyError(502, "Anthropic frame upstream request failed", code="upstream_error") from exc
        finally:
            await self._persist_request_log(
                account=account,
                provider_name=ANTHROPIC_PROVIDER_NAME,
                request_id=ensure_request_id(request_id_from_headers(inbound_headers)),
                model="frame",
                started_at=started_at,
                status=status,
                error_code=error_code,
                api_key=api_key,
                session_id=session_id,
                useragent=useragent,
                useragent_group=useragent_group,
                unified_headers=unified_headers,
                quota_observed_at=quota_observed_at,
                unified_5h_utilization=_parse_unified_utilization(
                    (unified_headers or {}).get("anthropic-ratelimit-unified-5h-utilization")
                ),
                unified_7d_utilization=_parse_unified_utilization(
                    (unified_headers or {}).get("anthropic-ratelimit-unified-7d-utilization")
                ),
                request_kind="frame",
            )
        raise AssertionError("Frame retry loop exhausted")

    async def count_tokens(
        self,
        body: Mapping[str, Any],
        inbound_headers: Mapping[str, str],
        *,
        model: str,
        api_key: ApiKeyData | None = None,
    ) -> AnthropicCountTokensResult:
        resolved_request = await self.resolve_count_tokens_request(body, model=model)
        body = resolved_request.body
        model = resolved_request.model
        provider_name = resolved_request.provider_name
        if not get_anthropic_compat_profile(provider_name).supports_upstream_count_tokens:
            estimated = estimate_claude_input_tokens(body)
            return AnthropicCountTokensResult(
                status_code=200,
                body=json.dumps({"input_tokens": estimated}).encode(),
                media_type="application/json",
            )

        if provider_name == ANTHROPIC_PROVIDER_NAME:
            require_claude_code_client(_request_log_useragent_fields(inbound_headers)[1])
        started_at = time.monotonic()
        session_id = anthropic_session_header(inbound_headers)
        nbytes = len(json.dumps(body, separators=(",", ":")).encode())
        upload_class = upload_admission.upload_class(inbound_headers)
        excluded_account_ids: set[str] = set()
        last_result: AnthropicCountTokensResult | None = None
        last_error: AnthropicProxyError | None = None
        for _ in range(3):
            try:
                account, lease = await self._select_account(
                    model,
                    provider_name=provider_name,
                    exclude_account_ids=excluded_account_ids,
                    sticky_key=None,
                    quota_key=count_tokens_quota_key(provider_name),
                    api_key=api_key,
                    lease_kind="response_create",
                    owner_traffic=is_owner_traffic(_request_log_useragent_fields(inbound_headers)[0]),
                )
            except (selection_refusal.SelectionRefusal, AnthropicProxyError):
                if last_result is not None:
                    return last_result
                if last_error is not None:
                    raise last_error
                raise
            excluded_account_ids.add(account.id)
            lease_holder = AccountLeaseHolder(self._load_balancer, lease)
            circuit_guard = AnthropicCircuitGuard(account.id, provider_name)
            try:
                try:
                    await circuit_guard.enter()
                except CircuitBreakerOpenError:
                    last_error = circuit_open_error(provider_label(provider_name))
                    continue
                access_token = await self._fresh_access_token(account)
                headers = build_anthropic_headers(inbound_headers, access_token, provider_name=provider_name)
                async with admitted_http_session(account, session_id, nbytes, upload_class) as (
                    session,
                    admission_stack,
                ):
                    async with self._open_count_tokens_response(
                        session,
                        provider_name=provider_name,
                        headers=headers,
                        json_body=body,
                    ) as resp:
                        await admission_stack.aclose()
                        raw = await resp.read()
                        await circuit_guard.record_http_status(resp.status)
                        media_type = resp.headers.get("content-type") or "application/json"
                        result = AnthropicCountTokensResult(
                            status_code=resp.status, body=raw, media_type=media_type
                        )
                        if resp.status in {401, 429} or resp.status >= 500:
                            last_result = result
                            continue
                        if resp.status in {403, 404} and provider_name == ANTHROPIC_PROVIDER_NAME:
                            message = _count_tokens_error_message(raw)
                            if (
                                model_ineligible_error(
                                    provider_name,
                                    resp.status,
                                    account.id,
                                    model,
                                    message,
                                    f"upstream_{resp.status}",
                                )
                                is not None
                            ):
                                last_result = result
                                continue
                        return result
            except WarmupBusy as exc:
                raise AnthropicProxyError(503, "Warm-up concurrency is full", code="warmup_concurrency") from exc
            except upload_admission.UploadAdmissionTimeout as exc:
                code, message = _upload_admission_error(exc)
                useragent, useragent_group = _request_log_useragent_fields(inbound_headers)
                await self._persist_request_log(
                    account=account,
                    provider_name=provider_name,
                    request_id=ensure_request_id(request_id_from_headers(inbound_headers)),
                    model=model,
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
            except upstream_body.CompressionDeadlineExceeded as exc:
                raise compression_deadline_error() from exc
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                await circuit_guard.record_failure(exc)
                last_error = AnthropicProxyError(
                    502,
                    f"{provider_label(provider_name)} count_tokens upstream request failed: {exc}",
                    code="upstream_error",
                )
                continue
            finally:
                await circuit_guard.release()
                await lease_holder.release()
        if last_result is not None:
            return last_result
        if last_error is not None:
            raise last_error
        raise AnthropicProxyError(503, f"No available {provider_label(provider_name)} account", code="no_accounts")

    async def resolve_count_tokens_request(
        self,
        body: Mapping[str, Any],
        *,
        model: str,
    ) -> AnthropicResolvedCountTokensRequest:
        provider_name = provider_name_for_model(model)
        effective_model = resolve_planner_model(model)
        if effective_model != model:
            model = effective_model
            provider_name = provider_name_for_model(model)
            body = {**body, "model": model}
        if provider_name == ANTHROPIC_PROVIDER_NAME:
            body = shape_strict_params(model, dict(body))
        return AnthropicResolvedCountTokensRequest(
            body=body,
            model=model,
            provider_name=provider_name,
        )

    async def _frame_account(self) -> Account:
        account_id = get_settings().anthropic_frame_account_id
        async with self._repo_factory() as repos:
            account = await repos.accounts.get_by_id(account_id)
            if account is not None:
                repos.accounts.session.expunge(account)
        if (
            account is None
            or account.provider != ANTHROPIC_PROVIDER_NAME
            or account.status in _FRAME_UNAVAILABLE_STATUSES
        ):
            raise AnthropicProxyError(
                503,
                f"Frame account {account_id} is unavailable; set AGENT_LB_ANTHROPIC_FRAME_ACCOUNT_ID "
                "to an active Anthropic account that owns the artifact.",
                code="frame_account_unavailable",
            )
        return account
