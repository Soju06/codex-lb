from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request, Response

from app.core.audit.service import AuditActor, AuditService, AuditTarget
from app.core.auth.dashboard_access import DashboardPrincipal, Permission
from app.core.auth.dependencies import (
    require_dashboard_permission,
    set_dashboard_error_format,
    validate_dashboard_session,
)
from app.core.auth.refresh import RefreshError
from app.core.clients.usage import UsageFetchError
from app.core.exceptions import (
    DashboardBadRequestError,
    DashboardConflictError,
    DashboardNotFoundError,
    DashboardUpstreamError,
)
from app.core.middleware.multipart_content_encoding import raise_for_unsupported_multipart_content_encoding
from app.core.multipart import ACCOUNT_IMPORT_MULTIPART_POLICY, bounded_multipart_form, read_bounded_upload
from app.core.multipart_fields import required_upload
from app.core.upstream_proxy import UpstreamProxyRouteError
from app.dependencies import AccountsContext, get_accounts_context, get_proxy_service_for_app
from app.modules.accounts.repository import AccountIdentityConflictError
from app.modules.accounts.schemas import (
    AccountAliasRequest,
    AccountAliasResponse,
    AccountAuthExportResponse,
    AccountDeleteResponse,
    AccountImportResponse,
    AccountLimitWarmupUpdateRequest,
    AccountLimitWarmupUpdateResponse,
    AccountPauseResponse,
    AccountProbeRequest,
    AccountProbeResponse,
    AccountReactivateResponse,
    AccountRoutingObservationResponse,
    AccountRoutingPolicyUpdateRequest,
    AccountRoutingPolicyUpdateResponse,
    AccountsResponse,
    AccountSubscriptionInfoRequest,
    AccountSubscriptionInfoResponse,
    AccountTrendsResponse,
    AccountUpdateRequest,
    AccountUpdateResponse,
    AccountUsageResetConsumeRequest,
    AccountUsageResetConsumeResponse,
    AccountUsageResetCreditsResponse,
)
from app.modules.accounts.service import (
    AccountNotProbableError,
    AccountStateTransitionError,
    AccountUsageResetConsumeUnavailableError,
    AccountUsageResetCreditsUnavailableError,
    InvalidAuthJsonError,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/accounts",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)

_ACCOUNT_IMPORT_OPENAPI_EXTRA = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "title": "Body_import_account_api_accounts_import_post",
                    "required": ["auth_json"],
                    "properties": {
                        "auth_json": {
                            "type": "string",
                            "contentMediaType": "application/octet-stream",
                            "title": "Auth Json",
                        }
                    },
                }
            }
        },
    },
    "responses": {
        "422": {
            "description": "Validation Error",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/HTTPValidationError"},
                }
            },
        }
    },
}


@router.get("", response_model=AccountsResponse)
async def list_accounts(
    request: Request,
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountsResponse:
    accounts = await context.service.list_accounts(
        redact_identity=not principal.has(Permission.ACCOUNTS_WRITE),
        runtime_provider=get_proxy_service_for_app(request.app).account_runtime_snapshot,
    )
    return AccountsResponse(accounts=accounts)


@router.get(
    "/{account_id}/routing-observation",
    response_model=AccountRoutingObservationResponse,
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def get_account_routing_observation(
    account_id: str,
    request: Request,
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountRoutingObservationResponse:
    account = await context.repository.get_by_id(account_id)
    if account is None or account.delete_requested_at is not None:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    observation = await get_proxy_service_for_app(request.app).account_routing_observation(account_id)
    return AccountRoutingObservationResponse(
        account_id=observation.account_id,
        scope=observation.scope,
        health_tier=observation.health_tier,
        inflight_streams=observation.inflight_streams,
        inflight_response_creates=observation.inflight_response_creates,
        recent_errors=observation.recent_errors,
        last_selected_at=observation.last_selected_at,
        cooldown_until=observation.cooldown_until,
        overload_backoff_until=observation.overload_backoff_until,
        burst_backoff_until=observation.burst_backoff_until,
    )


@router.get("/{account_id}/trends", response_model=AccountTrendsResponse)
async def get_account_trends(
    account_id: str,
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountTrendsResponse:
    result = await context.service.get_account_trends(account_id)
    if not result:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return result


@router.get("/{account_id}/usage-reset-credits", response_model=AccountUsageResetCreditsResponse)
async def get_account_usage_reset_credits(
    account_id: str,
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountUsageResetCreditsResponse:
    try:
        result = await context.service.get_usage_reset_credits(account_id)
    except AccountUsageResetCreditsUnavailableError as exc:
        raise DashboardConflictError(str(exc), code="account_usage_reset_credits_unavailable") from exc
    except UpstreamProxyRouteError as exc:
        raise DashboardUpstreamError(
            f"Unable to resolve upstream proxy route for usage reset credits: {exc.reason}",
            code="upstream_proxy_unavailable",
        ) from exc
    except UsageFetchError as exc:
        raise DashboardUpstreamError(
            f"Usage reset credits fetch failed: {exc.message}",
            code="usage_reset_credits_fetch_failed",
        ) from exc
    if not result:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return result


@router.post("/{account_id}/usage-reset-credits/consume", response_model=AccountUsageResetConsumeResponse)
async def consume_account_usage_reset_credit(
    request: Request,
    account_id: str,
    payload: AccountUsageResetConsumeRequest | None = None,
    principal: DashboardPrincipal = Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountUsageResetConsumeResponse:
    try:
        result = await context.service.consume_usage_reset_credit(
            account_id,
            redeem_request_id=payload.redeem_request_id if payload is not None else None,
        )
    except AccountUsageResetConsumeUnavailableError as exc:
        raise DashboardConflictError(str(exc), code="account_usage_reset_consume_unavailable") from exc
    except UpstreamProxyRouteError as exc:
        raise DashboardUpstreamError(
            f"Unable to resolve upstream proxy route for usage reset: {exc.reason}",
            code="upstream_proxy_unavailable",
        ) from exc
    except UsageFetchError as exc:
        raise DashboardUpstreamError(
            f"Usage reset consume failed: {exc.message}",
            code="usage_reset_consume_failed",
        ) from exc
    if result is None:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    AuditService.log_async(
        "account_usage_reset_consumed",
        actor_ip=request.client.host if request.client else None,
        actor=AuditActor.from_principal(principal),
        target=AuditTarget("account", result.account_id),
        details={
            "account_id": result.account_id,
            "code": result.code,
            "windows_reset": result.windows_reset,
            "usage_written": result.usage_written,
        },
    )
    return result


@router.post("/{account_id}/export/auth", response_model=AccountAuthExportResponse)
async def export_account_auth(
    request: Request,
    response: Response,
    account_id: str,
    principal: DashboardPrincipal = Depends(require_dashboard_permission(Permission.ACCOUNTS_EXPORT)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountAuthExportResponse:
    result = await context.service.export_auth(account_id)
    if not result:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    AuditService.log_async(
        "account_auth_exported",
        actor_ip=request.client.host if request.client else None,
        actor=AuditActor.from_principal(principal),
        target=AuditTarget("account", account_id),
        details={"account_id": account_id},
    )
    return result


@router.post(
    "/import",
    response_model=AccountImportResponse,
    openapi_extra=_ACCOUNT_IMPORT_OPENAPI_EXTRA,
)
async def import_account(
    request: Request,
    principal: DashboardPrincipal = Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountImportResponse:
    raise_for_unsupported_multipart_content_encoding(request)
    async with bounded_multipart_form(
        request,
        ACCOUNT_IMPORT_MULTIPART_POLICY,
        typed_upload_fields=("auth_json",),
    ) as form:
        auth_json = required_upload(form, "auth_json")
        raw = await read_bounded_upload(
            auth_json,
            max_bytes=ACCOUNT_IMPORT_MULTIPART_POLICY.max_file_bytes,
            param="auth_json",
        )
    try:
        response = await context.service.import_account(raw)
        AuditService.log_async(
            "account_created",
            actor_ip=request.client.host if request.client else None,
            actor=AuditActor.from_principal(principal),
            target=AuditTarget("account", response.account_id),
            details={"account_id": response.account_id},
        )
        return response
    except InvalidAuthJsonError as exc:
        raise DashboardBadRequestError("Invalid auth.json payload", code="invalid_auth_json") from exc
    except AccountIdentityConflictError as exc:
        raise DashboardConflictError(str(exc), code="duplicate_identity_conflict") from exc


@router.post("/{account_id}/reactivate", response_model=AccountReactivateResponse)
async def reactivate_account(
    account_id: str,
    _write_access=Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountReactivateResponse:
    try:
        success = await context.service.reactivate_account(account_id)
    except AccountStateTransitionError as exc:
        raise DashboardConflictError(str(exc), code="account_state_transition_invalid") from exc
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return AccountReactivateResponse(status="reactivated")


@router.patch("/{account_id}", response_model=AccountUpdateResponse)
async def update_account(
    account_id: str,
    payload: AccountUpdateRequest,
    request: Request,
    principal: DashboardPrincipal = Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountUpdateResponse:
    changed_fields = [field for field, value in payload.model_dump(exclude_unset=True).items() if value is not None]
    if not changed_fields:
        raise DashboardBadRequestError("No supported account fields to update", code="empty_account_update")
    success = await context.service.update_account(
        account_id,
        security_work_authorized=payload.security_work_authorized,
    )
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    AuditService.log_async(
        "account_updated",
        actor_ip=request.client.host if request.client else None,
        actor=AuditActor.from_principal(principal),
        target=AuditTarget("account", account_id),
        details={
            "account_id": account_id,
            "changed_fields": changed_fields,
        },
    )
    return AccountUpdateResponse(status="updated")


@router.post("/{account_id}/probe", response_model=AccountProbeResponse)
async def probe_account(
    request: Request,
    account_id: str,
    body: AccountProbeRequest | None = None,
    principal: DashboardPrincipal = Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountProbeResponse:
    requested_model = body.model if body is not None else None
    completion_requested = body is not None and body.mode == "completion"
    try:
        if completion_requested:
            result = await context.service.probe_account(account_id, model=requested_model, mode="completion")
        else:
            result = await context.service.probe_account(account_id, model=requested_model)
    except AccountNotProbableError as exc:
        raise DashboardConflictError(str(exc), code="account_not_probable") from exc
    except RefreshError as exc:
        raise DashboardConflictError(
            f"Probe could not refresh account credentials: {exc.message}",
            code="account_probe_refresh_failed",
        ) from exc
    except UpstreamProxyRouteError as exc:
        raise DashboardUpstreamError(
            f"Unable to resolve upstream proxy route for account probe: {exc.reason}",
            code="upstream_proxy_unavailable",
        ) from exc
    if result is None:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    http_succeeded = 200 <= result.probe_status_code < 300
    probe_succeeded = http_succeeded and (not completion_requested or result.outcome == "completed")
    if not http_succeeded or (probe_succeeded and result.usage_refresh_ready_for_probe_settlement()):
        try:
            await get_proxy_service_for_app(request.app).record_account_probe_result(
                account_id=result.account_id,
                http_status=result.probe_status_code,
            )
        except Exception:
            logger.exception(
                "Force Probe advisory settlement failed account_id=%s probe_status_code=%s",
                result.account_id,
                result.probe_status_code,
            )
    elif probe_succeeded:
        logger.warning(
            "Force Probe success skipped advisory settlement before successful usage refresh fetch "
            "account_id=%s probe_status_code=%s",
            result.account_id,
            result.probe_status_code,
        )
    AuditService.log_async(
        "account_probed",
        actor_ip=request.client.host if request.client else None,
        actor=AuditActor.from_principal(principal),
        target=AuditTarget("account", result.account_id),
        details={
            "account_id": result.account_id,
            "probe_status_code": result.probe_status_code,
            "model": requested_model,
            "mode": body.mode if body is not None else "wakeup",
            "outcome": result.outcome,
        },
    )
    return result


@router.post("/{account_id}/pause", response_model=AccountPauseResponse)
async def pause_account(
    account_id: str,
    _write_access=Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountPauseResponse:
    try:
        success = await context.service.pause_account(account_id)
    except AccountStateTransitionError as exc:
        raise DashboardConflictError(str(exc), code="account_state_transition_invalid") from exc
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return AccountPauseResponse(status="paused")


@router.put("/{account_id}/subscription", response_model=AccountSubscriptionInfoResponse)
async def set_account_subscription_info(
    account_id: str,
    payload: AccountSubscriptionInfoRequest,
    _write_access=Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountSubscriptionInfoResponse:
    success = await context.service.set_subscription_info(
        account_id,
        payload.subscription_expires_on,
        payload.seller_url,
    )
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return AccountSubscriptionInfoResponse(
        account_id=account_id,
        subscription_expires_on=payload.subscription_expires_on,
        seller_url=payload.seller_url,
    )


@router.put("/{account_id}/alias", response_model=AccountAliasResponse)
async def set_account_alias(
    account_id: str,
    payload: AccountAliasRequest,
    _write_access=Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountAliasResponse:
    success = await context.service.set_account_alias(account_id, payload.alias)
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    normalized = payload.alias.strip() if isinstance(payload.alias, str) else None
    if normalized == "":
        normalized = None
    return AccountAliasResponse(account_id=account_id, alias=normalized)


@router.put("/{account_id}/limit-warmup", response_model=AccountLimitWarmupUpdateResponse)
async def update_account_limit_warmup(
    account_id: str,
    payload: AccountLimitWarmupUpdateRequest,
    _write_access=Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountLimitWarmupUpdateResponse:
    success = await context.service.set_limit_warmup_enabled(account_id, payload.enabled)
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return AccountLimitWarmupUpdateResponse(
        status="enabled" if payload.enabled else "disabled",
        enabled=payload.enabled,
    )


@router.put("/{account_id}/routing-policy", response_model=AccountRoutingPolicyUpdateResponse)
async def update_account_routing_policy(
    account_id: str,
    payload: AccountRoutingPolicyUpdateRequest,
    _write_access=Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountRoutingPolicyUpdateResponse:
    success = await context.service.set_routing_policy(account_id, payload.routing_policy)
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    return AccountRoutingPolicyUpdateResponse(account_id=account_id, routing_policy=payload.routing_policy)


@router.delete("/{account_id}", response_model=AccountDeleteResponse)
async def delete_account(
    request: Request,
    account_id: str,
    delete_history: bool = False,
    principal: DashboardPrincipal = Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE)),
    context: AccountsContext = Depends(get_accounts_context),
) -> AccountDeleteResponse:
    success = await context.service.delete_account(account_id, delete_history=delete_history)
    if not success:
        raise DashboardNotFoundError("Account not found", code="account_not_found")
    AuditService.log_async(
        "account_deleted",
        actor_ip=request.client.host if request.client else None,
        actor=AuditActor.from_principal(principal),
        target=AuditTarget("account", account_id),
        details={"account_id": account_id, "delete_history": delete_history},
    )
    return AccountDeleteResponse(status="deleted")
