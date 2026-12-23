from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.core.auth.dashboard_access import DashboardPrincipal, Permission
from app.core.auth.dependencies import (
    require_dashboard_permission,
    set_dashboard_error_format,
    validate_dashboard_session,
)
from app.core.openai.model_registry import get_model_registry, is_public_model
from app.db.session import detach_session_objects, get_background_session
from app.dependencies import DashboardContext, get_dashboard_context
from app.modules.dashboard.schemas import (
    DashboardOverviewResponse,
    DashboardOverviewTimeframeKey,
    DashboardProjectionsResponse,
    DashboardRequestActivityResponse,
)
from app.modules.dashboard.repository import DashboardRepository
from app.modules.dashboard.service import DashboardService
from app.modules.model_sources.catalog import source_models_to_upstream_models
from app.modules.model_sources.repository import ModelSourcesRepository
from app.modules.read_snapshots.service import SnapshotReader

router = APIRouter(
    prefix="/api",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


@router.get(
    "/dashboard/overview",
    response_model=DashboardOverviewResponse,
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_READ))],
)
async def get_overview(
    timeframe: DashboardOverviewTimeframeKey = Query("7d"),
    timezone_hint: str | None = Query(None, alias="timezone", max_length=100),
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> DashboardOverviewResponse:
    # Account quota windows are operational state and must reflect the latest
    # usage observation. Read the overview directly so a stalled analytical
    # snapshot worker cannot leave the dashboard's 5h cards frozen.
    payload = (await DashboardService(DashboardRepository(context.session)).get_overview(
        timeframe, redact_identity=not principal.has(Permission.ACCOUNTS_WRITE)
    )).model_dump(
        mode="json", by_alias=True
    )
    return DashboardOverviewResponse.model_validate(payload)


@router.get(
    "/dashboard/projections",
    response_model=DashboardProjectionsResponse,
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_READ))],
)
async def get_projections(
    context: DashboardContext = Depends(get_dashboard_context),
) -> DashboardProjectionsResponse:
    payload = await SnapshotReader(context.session).dashboard(timeframe=None)
    return DashboardProjectionsResponse.model_validate(payload)


@router.get(
    "/dashboard/request-activity",
    response_model=DashboardRequestActivityResponse,
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_READ))],
)
async def get_request_activity(
    timezone_name: Annotated[str | None, Query(alias="timezone")] = None,
    context: DashboardContext = Depends(get_dashboard_context),
) -> DashboardRequestActivityResponse:
    return await context.service.get_request_activity(timezone_name)


@router.get("/models", dependencies=[Depends(require_dashboard_permission(Permission.DASHBOARD_READ))])
async def list_models() -> dict:
    registry = get_model_registry()
    models_by_slug = registry.get_models_with_fallback()
    if not models_by_slug:
        return {"models": []}
    allowed_efforts = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}

    def _normalize_effort(value: str | None) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = value.strip().lower()
        if normalized in allowed_efforts:
            return normalized
        return None

    # Offer every model that becomes listable once selected. That includes Codex
    # shell-command models upstream flags API-unsupported: naming one in a key's
    # allowlist is the only way to list it in that key's OpenAI-compatible catalog.
    models = [
        {
            "id": slug,
            "name": model.display_name or slug,
            "sourceOnly": False,
            "apiUnsupported": not model.supported_in_api,
            "supportedReasoningEfforts": list(
                dict.fromkeys(
                    effort
                    for effort in (_normalize_effort(level.effort) for level in model.supported_reasoning_levels)
                    if effort is not None
                )
            ),
            "defaultReasoningEffort": _normalize_effort(model.default_reasoning_level),
        }
        for slug, model in models_by_slug.items()
        if is_public_model(model, {model.slug})
    ]
    # The API-key "allowed models" picker must offer OpenAI-compatible source
    # models too, or source-scoped allowlists cannot be configured in the UI.
    seen_slugs = set(models_by_slug)
    async with get_background_session() as session:
        sources = await ModelSourcesRepository(session).list_enabled_sources()
        detach_session_objects(session)
    for source_model in source_models_to_upstream_models(sources):
        if source_model.slug in seen_slugs:
            continue
        seen_slugs.add(source_model.slug)
        models.append(
            {
                "id": source_model.slug,
                "name": source_model.display_name or source_model.slug,
                "sourceOnly": True,
                "apiUnsupported": False,
            }
        )
    return {"models": models}
