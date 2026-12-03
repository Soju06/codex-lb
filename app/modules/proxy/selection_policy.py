"""Resolve request account constraints before the proxy attempts selection."""

from __future__ import annotations

from dataclasses import dataclass

from app.modules.proxy.load_balancer import AccountSelection


@dataclass(frozen=True, slots=True)
class PreferredAccountScope:
    single_account_id: str | None
    preferred_eligible: bool


def resolve_preferred_account_scope(
    *,
    single_account_routing: bool,
    configured_single_account_id: str | None,
    preferred_account_id: str | None,
    required_continuity: bool,
    preferred_account_overrides_single_account_routing: bool,
    excluded_account_ids: set[str],
    scoped_account_ids: set[str] | None,
) -> PreferredAccountScope | AccountSelection:
    single_account_id: str | None = None
    if single_account_routing:
        selected_account_id = (configured_single_account_id or "").strip()
        if not selected_account_id:
            return AccountSelection(
                account=None,
                error_message="Single account routing is enabled but no account is selected",
                error_code="single_account_not_configured",
            )
        if selected_account_id in excluded_account_ids:
            return AccountSelection(
                account=None,
                error_message="Selected single account is unavailable",
                error_code="single_account_unavailable",
            )
        if scoped_account_ids is not None and selected_account_id not in scoped_account_ids:
            return AccountSelection(
                account=None,
                error_message="Selected single account is outside the API key account scope",
                error_code="single_account_scope_mismatch",
            )
        single_account_id = selected_account_id
    preferred_eligible = (
        preferred_account_id is not None
        and preferred_account_id not in excluded_account_ids
        and (
            scoped_account_ids is None
            or preferred_account_id in scoped_account_ids
            or (required_continuity and not preferred_account_overrides_single_account_routing)
        )
        and (single_account_id is None or preferred_account_id == single_account_id or required_continuity)
    )
    return PreferredAccountScope(single_account_id, preferred_eligible)
