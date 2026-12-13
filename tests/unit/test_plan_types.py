from __future__ import annotations

import pytest

from app.core.plan_types import (
    account_plan_matches_allowed,
    canonicalize_account_plan_type,
    coerce_account_plan_type,
    normalize_account_plan_type,
    normalize_rate_limit_plan_type,
)

pytestmark = pytest.mark.unit


def test_prolite_matches_pro_model_plan_entitlement():
    assert account_plan_matches_allowed("prolite", frozenset({"pro"})) is True
    assert account_plan_matches_allowed("prolite", frozenset({"plus"})) is False


def test_self_serve_business_prolite_is_a_distinct_paid_plan():
    upstream_plan = " SELF_SERVE_BUSINESS_PROLITE "
    slug = "self_serve_business_prolite"

    assert normalize_account_plan_type(upstream_plan) == slug
    assert canonicalize_account_plan_type(upstream_plan) == slug
    assert coerce_account_plan_type(upstream_plan, "free") == slug
    assert normalize_rate_limit_plan_type(upstream_plan) == slug
    assert account_plan_matches_allowed(upstream_plan, frozenset({slug}))
    assert not account_plan_matches_allowed(upstream_plan, frozenset({"pro", "prolite"}))


def test_promax_is_a_recognized_account_plan():
    assert normalize_account_plan_type(" ProMax ") == "promax"


def test_promax_matches_pro_model_plan_entitlement():
    assert account_plan_matches_allowed("promax", frozenset({"pro"})) is True
    assert account_plan_matches_allowed("promax", frozenset({"plus"})) is False


def test_unknown_plan_passes_when_explicitly_allowed():
    assert account_plan_matches_allowed("future_plan", frozenset({"future_plan", "plus"})) is True


def test_unknown_plan_matching_is_case_insensitive_and_trims_account_value():
    assert account_plan_matches_allowed(" Future_Plan ", frozenset({"future_plan"})) is True


def test_unknown_plan_blocked_when_not_explicitly_allowed():
    assert account_plan_matches_allowed("future_plan", frozenset({"plus"})) is False
