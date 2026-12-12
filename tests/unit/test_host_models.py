from __future__ import annotations

from types import SimpleNamespace

from app.core.balancer import AccountState
from app.core.openai import host_models
from app.db.models import AccountStatus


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


def _sol_and_55_registry() -> SimpleNamespace:
    return SimpleNamespace(
        plan_types_for_model=lambda model: {
            "gpt-5.6-sol": frozenset({"pro"}),
            "gpt-5.5": frozenset({"plus", "pro"}),
        }.get(model, frozenset()),
        is_suppressed_model=lambda model: False,
    )


def test_image_host_skips_unrecoverable_quota_and_rate_limited_accounts(monkeypatch) -> None:
    monkeypatch.setattr(host_models, "get_model_registry", _sol_and_55_registry)
    now = 1_700_000_000.0
    for blocked_status in (AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED):
        states = [
            AccountState(
                account_id="acc_pro",
                status=blocked_status,
                reset_at=now + 600.0,
                plan_type="pro",
            ),
            AccountState(
                account_id="acc_plus",
                status=AccountStatus.ACTIVE,
                plan_type="plus",
            ),
        ]
        assert host_models.resolve_image_host_model(scoped_account_states=states, now=now) == "gpt-5.5"


def test_image_host_retains_quota_and_rate_limited_accounts_when_reset_at_passed(monkeypatch) -> None:
    monkeypatch.setattr(host_models, "get_model_registry", _sol_and_55_registry)
    now = 1_700_000_000.0
    for blocked_status in (AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED):
        states = [
            AccountState(
                account_id="acc_pro",
                status=blocked_status,
                reset_at=now - 1.0,
                plan_type="pro",
            ),
            AccountState(
                account_id="acc_plus",
                status=AccountStatus.ACTIVE,
                plan_type="plus",
            ),
        ]
        assert host_models.resolve_image_host_model(scoped_account_states=states, now=now) == "gpt-5.6-sol"


def test_image_host_retains_blocked_account_when_admitted_by_quota_bypass(monkeypatch) -> None:
    monkeypatch.setattr(host_models, "get_model_registry", _sol_and_55_registry)
    now = 1_700_000_000.0
    for blocked_status in (AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED):
        base_states = [
            AccountState(
                account_id="acc_pro",
                status=blocked_status,
                reset_at=now + 600.0,
                plan_type="pro",
            ),
            AccountState(
                account_id="acc_plus",
                status=AccountStatus.ACTIVE,
                plan_type="plus",
            ),
        ]
        assert (
            host_models.resolve_image_host_model(
                scoped_account_states=base_states,
                now=now,
                bypass_quota_exceeded=True,
            )
            == "gpt-5.6-sol"
        )
        assert (
            host_models.resolve_image_host_model(
                scoped_account_states=base_states,
                now=now,
                bypass_quota_exceeded_account_ids={"acc_pro"},
            )
            == "gpt-5.6-sol"
        )
        state_bypass = [
            AccountState(
                account_id="acc_pro",
                status=blocked_status,
                reset_at=now + 600.0,
                plan_type="pro",
                ignore_standard_quota=True,
            ),
            AccountState(
                account_id="acc_plus",
                status=AccountStatus.ACTIVE,
                plan_type="plus",
            ),
        ]
        assert host_models.resolve_image_host_model(scoped_account_states=state_bypass, now=now) == "gpt-5.6-sol"


def test_image_host_excludes_expired_reauth_and_cooldown_accounts(monkeypatch) -> None:
    monkeypatch.setattr(host_models, "get_model_registry", _sol_and_55_registry)
    now = 1_700_000_000.0
    expired_reauth_states = [
        AccountState(
            account_id="acc_pro",
            status=AccountStatus.REAUTH_REQUIRED,
            access_token_expires_at=now - 10.0,
            plan_type="pro",
        ),
        AccountState(
            account_id="acc_plus",
            status=AccountStatus.ACTIVE,
            plan_type="plus",
        ),
    ]
    assert host_models.resolve_image_host_model(scoped_account_states=expired_reauth_states, now=now) == "gpt-5.5"

    cooldown_states = [
        AccountState(
            account_id="acc_pro",
            status=AccountStatus.ACTIVE,
            cooldown_until=now + 60.0,
            plan_type="pro",
        ),
        AccountState(
            account_id="acc_plus",
            status=AccountStatus.ACTIVE,
            plan_type="plus",
        ),
    ]
    assert host_models.resolve_image_host_model(scoped_account_states=cooldown_states, now=now) == "gpt-5.5"
