from __future__ import annotations

from types import SimpleNamespace

from app.core.openai import host_models


def test_image_host_prefers_image_capable_current_model(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {"gpt-5.6-sol"} if model == "gpt-5.6-sol" else set(),
        is_suppressed_model=lambda model: False,
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model() == "gpt-5.6-sol"


def test_image_host_falls_back_when_preferred_model_is_unavailable(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {"available"} if model == "gpt-6-astra" else set(),
        is_suppressed_model=lambda model: False,
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model() == "gpt-6-astra"


def test_image_host_skips_luna_which_rejects_forced_image_tool(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {"available"} if model in {"gpt-5.6-luna", "gpt-5.5"} else set(),
        is_suppressed_model=lambda model: False,
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model() == "gpt-5.5"


def test_image_host_uses_sol_fallback_when_no_candidate_qualifies(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {"available"} if model == "gpt-5.5" else set(),
        is_suppressed_model=lambda model: model == "gpt-5.5",
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model() == "gpt-5.6-sol"


def test_image_host_filters_by_scoped_account_plans(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {
            "gpt-5.6-sol": frozenset({"pro"}),
            "gpt-5.5": frozenset({"plus", "pro"}),
        }.get(model, frozenset()),
        is_suppressed_model=lambda model: False,
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model() == "gpt-5.6-sol"
    assert host_models.resolve_image_host_model(scoped_account_plans={"acc_plus": "plus"}) == "gpt-5.5"
    assert (
        host_models.resolve_image_host_model(
            scoped_account_plans={"acc_plus": "plus", "acc_pro": "pro"},
        )
        == "gpt-5.6-sol"
    )


def test_image_host_respects_authoritative_account_catalogs_for_scope(monkeypatch) -> None:
    snapshot = SimpleNamespace(account_plans={"acc_pro_scoped": "pro", "acc_pro_other": "pro"})
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {
            "gpt-5.6-sol": frozenset({"pro"}),
            "gpt-5.5": frozenset({"plus", "pro"}),
        }.get(model, frozenset()),
        is_suppressed_model=lambda model: False,
        get_snapshot=lambda: snapshot,
        account_ids_for_model=lambda model: {
            "gpt-5.6-sol": frozenset({"acc_pro_other"}),
            "gpt-5.5": frozenset({"acc_pro_scoped"}),
        }.get(model, frozenset()),
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model(scoped_account_plans={"acc_pro_scoped": "pro"}) == "gpt-5.5"


def test_image_host_supports_equivalent_plans_in_scope(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {"pro"} if model == "gpt-5.6-sol" else frozenset(),
        is_suppressed_model=lambda model: False,
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model(scoped_account_plans={"acc_prolite": "prolite"}) == "gpt-5.6-sol"


def test_image_host_falls_back_to_sol_when_scoped_accounts_have_no_eligible_host(monkeypatch) -> None:
    registry = SimpleNamespace(
        plan_types_for_model=lambda model: {
            "gpt-5.6-sol": frozenset({"pro"}),
            "gpt-5.5": frozenset({"plus"}),
        }.get(model, frozenset()),
        is_suppressed_model=lambda model: model == "gpt-5.5",
    )
    monkeypatch.setattr(host_models, "get_model_registry", lambda: registry)

    assert host_models.resolve_image_host_model(scoped_account_plans={"acc_plus": "plus"}) == "gpt-5.6-sol"
    assert host_models.resolve_image_host_model(scoped_account_plans={}) == "gpt-5.6-sol"
