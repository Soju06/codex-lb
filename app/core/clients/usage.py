from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
from datetime import datetime
from typing import Final, Literal, cast

import aiohttp
from aiohttp_retry import ExponentialRetry, RetryClient
from pydantic import BaseModel, ConfigDict, ValidationError

from app.core.clients.codex import (
    CodexClient,
    CodexTransportError,
    create_codex_session,
    require_route_or_direct_egress_opt_in,
)
from app.core.clients.headers import build_chatgpt_auth_headers
from app.core.clients.http import _safe_json, lease_retry_client
from app.core.clients.native_egress import (
    NativeEgressClient,
    NativeEgressError,
    NativeEgressRequest,
    NativeEgressResponse,
    NativeEgressTransportError,
    NativeEgressUnavailable,
    discover_native_egress_client,
)
from app.core.clients.proxy import _codex_response_status
from app.core.config.settings import get_settings
from app.core.types import JsonObject
from app.core.upstream_proxy import ResolvedUpstreamRoute
from app.core.usage.models import UsagePayload
from app.core.utils.proxy_env import resolve_http_proxy_from_env
from app.core.utils.request_id import get_request_id
from app.core.utils.time import utcnow

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
RETRY_START_TIMEOUT = 0.5
RETRY_MAX_TIMEOUT = 2.0
# Per-call total timeout and retry budget of the usage / reset-credits fetches
# (fixed; issue #1340 / PRINCIPLES.md P2). Callers may still pass explicit
# ``timeout_seconds`` / ``max_retries`` overrides.
USAGE_FETCH_TIMEOUT_SECONDS: Final[float] = 10.0
USAGE_FETCH_MAX_RETRIES: Final[int] = 2

logger = logging.getLogger(__name__)


class UsageErrorDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str | None = None
    message: str | None = None
    error_description: str | None = None


class UsageErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    error: UsageErrorDetail | str | None = None
    error_description: str | None = None
    message: str | None = None


class UsageFetchError(Exception):
    def __init__(self, status_code: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


class ConsumeRateLimitResetCreditResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: Literal["reset", "nothing_to_reset", "no_credit", "already_redeemed"]
    windows_reset: int = 0


async def fetch_usage(
    *,
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
    max_retries: int | None = None,
    client: RetryClient | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    allow_direct_egress: bool = False,
    redact_sensitive_logs: bool = False,
) -> UsagePayload:
    settings = get_settings()
    usage_base = base_url or settings.upstream_base_url
    url = _usage_url(usage_base)
    timeout = aiohttp.ClientTimeout(total=timeout_seconds or USAGE_FETCH_TIMEOUT_SECONDS)
    retries = max_retries if max_retries is not None else USAGE_FETCH_MAX_RETRIES
    headers = _usage_headers(access_token, account_id)
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation="usage fetch",
    )

    try:
        if route is not None:
            return await _fetch_usage_via_codex(
                url=url,
                route=route,
                headers=headers,
                timeout_seconds=timeout_seconds or USAGE_FETCH_TIMEOUT_SECONDS,
                retries=retries,
                codex_client=codex_client,
                redact_sensitive_logs=redact_sensitive_logs,
            )
        native_client = discover_native_egress_client() if client is None else None
        if native_client is not None:
            try:
                return await _fetch_usage_via_native(
                    client=native_client,
                    url=url,
                    headers=headers,
                    timeout_seconds=timeout_seconds or USAGE_FETCH_TIMEOUT_SECONDS,
                    retries=retries,
                )
            except NativeEgressUnavailable:
                pass
        async with lease_retry_client(client) as retry_client:
            attempts = max(1, retries + 1)
            retry_options = _retry_options(attempts)
            single_attempt = _retry_options(1)
            for attempt in range(1, attempts + 1):
                request_started_at = utcnow()
                async with contextlib.AsyncExitStack() as stack:
                    try:
                        resp = await stack.enter_async_context(
                            retry_client.request(
                                "GET", url, headers=headers, timeout=timeout, retry_options=single_attempt
                            )
                        )
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        if attempt == attempts:
                            raise
                    else:
                        if resp.status not in RETRYABLE_STATUS or attempt == attempts:
                            data = await _safe_json(resp)
                            return _usage_payload_or_raise(
                                data,
                                resp.status,
                                redact_sensitive_logs=redact_sensitive_logs,
                                request_started_at=request_started_at,
                            )
                await asyncio.sleep(retry_options.get_timeout(attempt))
        raise RuntimeError("unreachable Python usage retry state")
    except (aiohttp.ClientError, asyncio.TimeoutError, CodexTransportError, NativeEgressError) as exc:
        if redact_sensitive_logs:
            logger.warning("Usage fetch error request_id=%s", get_request_id())
        else:
            logger.warning(
                "Usage fetch error request_id=%s error=%s",
                get_request_id(),
                exc,
            )
        raise UsageFetchError(0, f"Usage fetch failed: {exc}") from exc


async def _fetch_usage_via_native(
    *,
    client: NativeEgressClient,
    url: str,
    headers: dict[str, str],
    timeout_seconds: float,
    retries: int,
) -> UsagePayload:
    attempts = max(1, retries + 1)
    retry_options = _retry_options(attempts)
    request = NativeEgressRequest(
        method="GET",
        url=url,
        # The helper enables response decompression when negotiation is explicit.
        headers={
            "Accept-Encoding": aiohttp.ClientRequest.DEFAULT_HEADERS[aiohttp.hdrs.ACCEPT_ENCODING],
            **headers,
        },
        timeout_seconds=timeout_seconds,
        proxy_url=resolve_http_proxy_from_env(url),
    )
    for attempt in range(attempts):
        request_started_at = utcnow()
        try:
            response = await client.request(request)
        except NativeEgressUnavailable as exc:
            if attempt == 0:
                raise
            # Do not restart the budget through Python after a native attempt.
            raise NativeEgressError("native helper became unavailable during usage retries") from exc
        except NativeEgressTransportError:
            if attempt < attempts - 1:
                await asyncio.sleep(retry_options.get_timeout(attempt + 1))
                continue
            raise
        async with response:
            status = response.status
            if status not in RETRYABLE_STATUS or attempt == attempts - 1:
                data = await _native_usage_json(response)
                return _usage_payload_or_raise(data, status, request_started_at=request_started_at)
        await asyncio.sleep(retry_options.get_timeout(attempt + 1))
    raise RuntimeError("unreachable native usage retry state")


async def _native_usage_json(response: NativeEgressResponse) -> JsonObject:
    # Match the default aiohttp session's charset and empty-body behavior,
    # keeping body/IPC failures outside the JSON-syntax exception handler.
    body = await response.read()
    encoding = "utf-8"
    content_type = aiohttp.helpers.parse_mimetype(response.headers.get("Content-Type", "").lower())
    charset = content_type.parameters.get("charset")
    if charset:
        with contextlib.suppress(LookupError, ValueError):
            encoding = codecs.lookup(charset).name
    try:
        value = json.loads(body.strip().decode(encoding)) if body.strip() else None
    except ValueError:
        return {"error": {"message": body.decode(encoding).strip()}}
    return cast(JsonObject, value) if isinstance(value, dict) else {"error": {"message": str(value)}}


async def consume_rate_limit_reset_credit(
    *,
    access_token: str,
    account_id: str,
    redeem_request_id: str,
    base_url: str | None = None,
    timeout_seconds: float | None = None,
    max_retries: int | None = None,
    client: RetryClient | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    allow_direct_egress: bool = False,
) -> ConsumeRateLimitResetCreditResponse:
    settings = get_settings()
    usage_base = base_url or settings.upstream_base_url
    url = _rate_limit_reset_url(usage_base)
    timeout = aiohttp.ClientTimeout(total=timeout_seconds or USAGE_FETCH_TIMEOUT_SECONDS)
    retries = max_retries if max_retries is not None else USAGE_FETCH_MAX_RETRIES
    headers = _usage_headers(access_token, account_id)
    payload = {"redeem_request_id": redeem_request_id}
    retry_options = _retry_options(retries + 1)
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation="usage limit reset consume",
    )

    try:
        if route is not None:
            return await _consume_rate_limit_reset_via_codex(
                url=url,
                route=route,
                headers=headers,
                payload=payload,
                timeout_seconds=timeout_seconds or USAGE_FETCH_TIMEOUT_SECONDS,
                retries=retries,
                codex_client=codex_client,
            )
        async with lease_retry_client(client) as retry_client:
            async with retry_client.request(
                "POST",
                url,
                headers=headers,
                json=payload,
                timeout=timeout,
                retry_options=retry_options,
            ) as resp:
                data = await _safe_json(resp)
                return _consume_rate_limit_reset_response_or_raise(data, resp.status)
    except (aiohttp.ClientError, asyncio.TimeoutError, CodexTransportError) as exc:
        logger.warning(
            "Usage limit reset consume error request_id=%s error=%s",
            get_request_id(),
            exc,
        )
        raise UsageFetchError(0, f"Usage limit reset consume failed: {exc}") from exc


async def _fetch_usage_via_codex(
    *,
    url: str,
    route: ResolvedUpstreamRoute,
    headers: dict[str, str],
    timeout_seconds: float,
    retries: int,
    codex_client: CodexClient | None,
    redact_sensitive_logs: bool,
) -> UsagePayload:
    attempts = max(1, retries + 1)
    owns_codex_client = codex_client is None
    active_codex_client = codex_client or CodexClient(create_codex_session())
    try:
        for attempt in range(attempts):
            request_started_at = utcnow()
            try:
                resp = await active_codex_client.request(
                    "GET",
                    url,
                    route=route,
                    headers=headers,
                    timeout=timeout_seconds,
                )
            except CodexTransportError:
                if attempt < attempts - 1:
                    await asyncio.sleep(_retry_delay_seconds(attempt))
                    continue
                raise

            data = await _safe_codex_json(resp)
            status = _codex_response_status(resp)
            if status in RETRYABLE_STATUS and attempt < attempts - 1:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            return _usage_payload_or_raise(
                data,
                status,
                redact_sensitive_logs=redact_sensitive_logs,
                request_started_at=request_started_at,
            )
    finally:
        if owns_codex_client:
            close = getattr(active_codex_client, "close", None)
            if callable(close):
                await close()
    raise RuntimeError("unreachable usage retry state")


async def _consume_rate_limit_reset_via_codex(
    *,
    url: str,
    route: ResolvedUpstreamRoute,
    headers: dict[str, str],
    payload: dict[str, str],
    timeout_seconds: float,
    retries: int,
    codex_client: CodexClient | None,
) -> ConsumeRateLimitResetCreditResponse:
    attempts = max(1, retries + 1)
    owns_codex_client = codex_client is None
    active_codex_client = codex_client or CodexClient(create_codex_session())
    try:
        for attempt in range(attempts):
            try:
                resp = await active_codex_client.request(
                    "POST",
                    url,
                    route=route,
                    headers=headers,
                    json=payload,
                    timeout=timeout_seconds,
                )
            except CodexTransportError:
                if attempt < attempts - 1:
                    await asyncio.sleep(_retry_delay_seconds(attempt))
                    continue
                raise

            data = await _safe_codex_json(resp)
            status = _codex_response_status(resp)
            if status in RETRYABLE_STATUS and attempt < attempts - 1:
                await asyncio.sleep(_retry_delay_seconds(attempt))
                continue
            return _consume_rate_limit_reset_response_or_raise(data, status)
    finally:
        if owns_codex_client:
            close = getattr(active_codex_client, "close", None)
            if callable(close):
                await close()
    raise RuntimeError("unreachable usage limit reset retry state")


def _usage_payload_or_raise(
    data: JsonObject,
    status: int,
    *,
    redact_sensitive_logs: bool = False,
    request_started_at: datetime | None = None,
) -> UsagePayload:
    if status >= 400:
        code = _extract_error_code(data)
        message = _extract_error_message(data) or f"Usage fetch failed ({status})"
        if redact_sensitive_logs:
            logger.warning(
                "Usage fetch failed request_id=%s status=%s",
                get_request_id(),
                status,
            )
        else:
            logger.warning(
                "Usage fetch failed request_id=%s status=%s code=%s message=%s",
                get_request_id(),
                status,
                code,
                message,
            )
        raise UsageFetchError(status, message, code=code)
    try:
        payload = UsagePayload.model_validate(data)
        payload._request_started_at = request_started_at
        return payload
    except ValidationError as exc:
        logger.warning(
            "Usage fetch invalid payload request_id=%s",
            get_request_id(),
        )
        raise UsageFetchError(502, "Invalid usage payload") from exc


def _consume_rate_limit_reset_response_or_raise(
    data: JsonObject,
    status: int,
) -> ConsumeRateLimitResetCreditResponse:
    if status >= 400:
        code = _extract_error_code(data)
        message = _extract_error_message(data) or f"Usage limit reset consume failed ({status})"
        logger.warning(
            "Usage limit reset consume failed request_id=%s status=%s code=%s message=%s",
            get_request_id(),
            status,
            code,
            message,
        )
        raise UsageFetchError(status, message, code=code)
    try:
        return ConsumeRateLimitResetCreditResponse.model_validate(data)
    except ValidationError as exc:
        logger.warning(
            "Usage limit reset consume invalid payload request_id=%s",
            get_request_id(),
        )
        raise UsageFetchError(502, "Invalid usage limit reset payload") from exc


async def _safe_codex_json(response: object) -> JsonObject:
    try:
        json_method = getattr(response, "json", None)
        if callable(json_method):
            data = json_method()
            if asyncio.iscoroutine(data):
                data = await data
            return data if isinstance(data, dict) else {"error": {"message": str(data)}}
    except Exception:
        pass
    content = getattr(response, "content", None)
    if isinstance(content, bytes):
        return {"error": {"message": content.decode("utf-8", errors="replace").strip()}}
    if isinstance(content, str):
        return {"error": {"message": content.strip()}}
    return {"error": {"message": ""}}


def _usage_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if "/backend-api" not in normalized:
        normalized = f"{normalized}/backend-api"
    return f"{normalized}/wham/usage"


def _rate_limit_reset_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if "/backend-api" not in normalized:
        normalized = f"{normalized}/backend-api"
    return f"{normalized}/wham/rate-limit-reset-credits/consume"


def _usage_headers(access_token: str, account_id: str | None) -> dict[str, str]:
    return build_chatgpt_auth_headers(access_token, account_id)


def _extract_error_message(payload: JsonObject) -> str | None:
    envelope = UsageErrorEnvelope.model_validate(payload)
    error = envelope.error
    if isinstance(error, UsageErrorDetail):
        return error.message or error.error_description
    if isinstance(error, str):
        return envelope.error_description or error
    return envelope.message


def _extract_error_code(payload: JsonObject) -> str | None:
    envelope = UsageErrorEnvelope.model_validate(payload)
    error = envelope.error
    if isinstance(error, UsageErrorDetail) and isinstance(error.code, str):
        normalized = error.code.strip().lower()
        return normalized or None
    return None


def _retry_options(attempts: int) -> ExponentialRetry:
    return ExponentialRetry(
        attempts=attempts,
        start_timeout=RETRY_START_TIMEOUT,
        max_timeout=RETRY_MAX_TIMEOUT,
        factor=2.0,
        statuses=RETRYABLE_STATUS,
        exceptions={aiohttp.ClientError, asyncio.TimeoutError},
        retry_all_server_errors=False,
    )


def _retry_delay_seconds(attempt: int) -> float:
    return min(RETRY_MAX_TIMEOUT, RETRY_START_TIMEOUT * (2.0**attempt))
