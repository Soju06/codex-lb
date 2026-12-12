"""Internal Responses model selection for images and default account probes."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Set as AbstractSet

from app.core.openai.model_registry import ModelRegistry, get_model_registry
from app.core.plan_types import account_plan_matches_allowed

_HOST_MODEL_CANDIDATES = ("gpt-5.6-luna", "gpt-5.5")
_IMAGE_HOST_MODEL_CANDIDATES = ("gpt-5.6-sol", "gpt-6-astra", "gpt-5.5")


def resolve_default_host_model() -> str:
    """Prefer a visible current host; catalog visibility is not account entitlement."""
    registry = get_model_registry()
    for slug in _HOST_MODEL_CANDIDATES:
        if registry.plan_types_for_model(slug) and not registry.is_suppressed_model(slug):
            return slug
    return _HOST_MODEL_CANDIDATES[0]


def _is_image_host_eligible_for_scope(
    registry: ModelRegistry,
    slug: str,
    *,
    scoped_account_plans: Mapping[str, str],
) -> bool:
    model_plans = registry.plan_types_for_model(slug)
    if not model_plans or registry.is_suppressed_model(slug):
        return False
    if not scoped_account_plans:
        return False
    snapshot_getter = getattr(registry, "get_snapshot", None)
    snapshot = snapshot_getter() if callable(snapshot_getter) else None
    snapshot_account_plans = getattr(snapshot, "account_plans", None) if snapshot is not None else None
    account_indexes_cover_selection = isinstance(snapshot_account_plans, Mapping) and all(
        account_id in snapshot_account_plans for account_id in scoped_account_plans
    )
    account_ids_for_model = getattr(registry, "account_ids_for_model", None)
    raw_model_account_ids = (
        account_ids_for_model(slug) if callable(account_ids_for_model) and account_indexes_cover_selection else None
    )
    model_account_ids = raw_model_account_ids if isinstance(raw_model_account_ids, AbstractSet) else None
    for account_id, plan_type in scoped_account_plans.items():
        if model_account_ids is not None and account_id not in model_account_ids:
            continue
        if account_plan_matches_allowed(plan_type, model_plans):
            return True
    return False


def resolve_image_host_model(
    *,
    scoped_account_plans: Mapping[str, str] | None = None,
) -> str:
    """Select a Responses host that supports the image_generation tool."""
    registry = get_model_registry()
    for slug in _IMAGE_HOST_MODEL_CANDIDATES:
        if scoped_account_plans is None:
            if registry.plan_types_for_model(slug) and not registry.is_suppressed_model(slug):
                return slug
        elif _is_image_host_eligible_for_scope(
            registry,
            slug,
            scoped_account_plans=scoped_account_plans,
        ):
            return slug
    return _IMAGE_HOST_MODEL_CANDIDATES[0]
