from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.openai.models import ResponseUsage, ResponseUsageDetails
from app.core.usage.pricing import (
    DEFAULT_MODEL_ALIASES,
    DEFAULT_PRICING_MODELS,
    CostItem,
    ModelPrice,
    UsageTokens,
    calculate_cost_breakdown_from_usage,
    calculate_cost_from_usage,
    calculate_cost_microdollars_from_usage,
    calculate_costs,
    get_pricing_for_model,
    resolve_model_alias,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-6-astra-2026-09-01"])
@pytest.mark.parametrize(
    ("input_tokens", "cached_tokens", "expected"),
    [(100000, 0, 9.0), (272000, 20000, 18.24), (272001, 20000, 34.98012)],
)
def test_astra_ultrafast_cost_uses_published_token_rates(model, input_tokens, cached_tokens, expected):
    resolved = get_pricing_for_model(model)
    assert resolved is not None
    usage = UsageTokens(input_tokens, 10000, cached_tokens)

    cost = calculate_cost_from_usage(usage, resolved[1], service_tier=" UltraFast ")

    assert cost == pytest.approx(expected)


def test_resolve_model_alias_longest_match():
    aliases = {
        "gpt-5*": "gpt-5",
        "gpt-5.1-codex*": "gpt-5.1-codex",
        "gpt-5.1-codex-max*": "gpt-5.1-codex-max",
    }
    assert resolve_model_alias("gpt-5.1-codex-max-2025", aliases) == "gpt-5.1-codex-max"


@pytest.mark.parametrize(
    "price,usage,expected",
    [
        (ModelPrice(0.6, 1.2, 0.06), UsageTokens(5, 2, 3), 3),
        (ModelPrice(0.9999999999999999, 0), UsageTokens(1, 0), 0),
        (ModelPrice(1.0, 0), UsageTokens(1, 0), 1),
        (ModelPrice(1.0, 0), None, None),
        (ModelPrice(1.0, 1.0), UsageTokens(-1, -5, -4), 0),
        (ModelPrice(1.0, 1.0, 0.5), UsageTokens(3, -1, 5), 1),
    ],
)
def test_microdollar_cost_preserves_fractional_truncation(price, usage, expected):
    assert calculate_cost_microdollars_from_usage(usage, price) == expected


def test_microdollar_cost_flex_long_context_fallback_avoids_float_truncation():
    price = ModelPrice(
        input_per_1m=1.0,
        output_per_1m=0.036,
        flex_input_per_1m=0.5,
        flex_output_per_1m=0.018,
        long_context_threshold_tokens=272_000,
        long_context_input_per_1m=2.0,
        long_context_output_per_1m=0.054,
    )
    usage = UsageTokens(input_tokens=272_001, output_tokens=7_000)

    assert calculate_cost_microdollars_from_usage(usage, price, service_tier="flex") == 272_190


@pytest.mark.parametrize("service_tier", ["priority", "fast"])
def test_microdollar_cost_priority_multiplier_avoids_float_truncation(service_tier: str):
    price = ModelPrice(
        input_per_1m=0.2,
        cached_input_per_1m=0.02,
        output_per_1m=0.4,
        priority_multiplier=1.4,
    )
    usage = UsageTokens(input_tokens=1_000, output_tokens=1_000, cached_input_tokens=500)

    assert calculate_cost_microdollars_from_usage(usage, price, service_tier=service_tier) == 714


def test_get_pricing_for_model_alias():
    result = get_pricing_for_model("gpt-5.1-codex-mini-2025", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.1-codex-mini"
    assert price.output_per_1m == 2.0


def test_get_pricing_for_model_gpt_5_3_alias():
    result = get_pricing_for_model("gpt-5.3-codex-2026", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.3-codex"


def test_get_pricing_for_model_gpt_5_3_chat_alias():
    result = get_pricing_for_model("gpt-5.3-chat-latest", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.3-chat-latest"


def test_get_pricing_for_model_gpt_5_3_plain_alias():
    result = get_pricing_for_model("gpt-5.3-2026-01-01", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.3"


def test_get_pricing_for_model_gpt_5_4_alias():
    result = get_pricing_for_model("gpt-5.4-2026", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.4"


@pytest.mark.parametrize(
    ("requested_model", "canonical_model"),
    [
        ("gpt-5.6", "gpt-5.6-sol"),
        ("gpt-5.6-sol", "gpt-5.6-sol"),
        ("gpt-5.6-sol-2026-07-13", "gpt-5.6-sol"),
        ("gpt-5.6-terra", "gpt-5.6-terra"),
        ("gpt-5.6-terra-2026-07-13", "gpt-5.6-terra"),
        ("gpt-5.6-luna", "gpt-5.6-luna"),
        ("gpt-5.6-luna-2026-07-13", "gpt-5.6-luna"),
    ],
)
def test_get_pricing_for_model_gpt_5_6_aliases(requested_model: str, canonical_model: str) -> None:
    result = get_pricing_for_model(requested_model, DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)

    assert result == (canonical_model, DEFAULT_PRICING_MODELS[canonical_model])


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.2-sol"])
@pytest.mark.parametrize("suffix", ["2026-11-21", "snapshot"])
def test_get_pricing_for_model_gpt_6_2_aliases(model: str, suffix: str) -> None:
    assert get_pricing_for_model(f"{model}-{suffix}", DEFAULT_PRICING_MODELS) == (model, DEFAULT_PRICING_MODELS[model])


def test_get_pricing_for_model_gpt_5_4_mini_alias():
    result = get_pricing_for_model("gpt-5.4-mini-2026-03-17", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.4-mini"
    assert price.input_per_1m == 0.75
    assert price.cached_input_per_1m == 0.075
    assert price.output_per_1m == 4.5


def test_get_pricing_for_model_gpt_5_4_nano_alias():
    result = get_pricing_for_model("gpt-5.4-nano-2026-03-17", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, price = result
    assert model == "gpt-5.4-nano"
    assert price.input_per_1m == 0.20
    assert price.cached_input_per_1m == 0.02
    assert price.output_per_1m == 1.25


def test_get_pricing_for_model_gpt_5_2_codex_alias():
    result = get_pricing_for_model("gpt-5.2-codex-2026-03-17", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.2-codex"


def test_get_pricing_for_model_gpt_5_2_chat_latest_alias():
    result = get_pricing_for_model("gpt-5.2-chat-latest", DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result is not None
    model, _ = result
    assert model == "gpt-5.2-chat-latest"


def test_calculate_cost_from_usage_cached_tokens():
    usage = ResponseUsage(
        input_tokens=1000,
        output_tokens=500,
        input_tokens_details=ResponseUsageDetails(cached_tokens=200),
    )
    price = ModelPrice(input_per_1m=2.0, cached_input_per_1m=0.5, output_per_1m=4.0)
    cost = calculate_cost_from_usage(usage, price)
    expected = (800 / 1_000_000) * 2.0 + (200 / 1_000_000) * 0.5 + (500 / 1_000_000) * 4.0
    assert cost == pytest.approx(expected)


def test_cache_writes_replace_uncached_input_in_cost_breakdown():
    usage = ResponseUsage(
        input_tokens=100_000,
        output_tokens=1000,
        input_tokens_details=ResponseUsageDetails(cached_tokens=20_000, cache_write_tokens=50_000),
    )
    price = ModelPrice(10, 50, 1, cache_write_input_per_1m=12.5)
    breakdown = calculate_cost_breakdown_from_usage(usage, price)
    assert breakdown is not None
    assert breakdown.input_usd == pytest.approx(0.925)
    assert breakdown.cached_input_usd == pytest.approx(0.02)
    assert breakdown.output_usd == pytest.approx(0.05)
    assert breakdown.total_usd == pytest.approx(0.995)


@pytest.mark.parametrize(("writes", "expected"), [(None, 0.87), (0, 0.87), (-5, 0.87), (200_000, 1.07)])
def test_cache_write_count_is_limited_to_remaining_input(writes, expected):
    usage = ResponseUsage(
        input_tokens=100_000,
        output_tokens=1000,
        input_tokens_details=ResponseUsageDetails(cached_tokens=20_000, cache_write_tokens=writes),
    )
    price = ModelPrice(10, 50, 1, cache_write_input_per_1m=12.5)
    assert calculate_cost_from_usage(usage, price) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("tokens", "tier", "expected"),
    [
        (272_000, None, 3.45),
        (272_001, None, 6.875025),
        (272_000, "priority", 6.90),
        (272_001, "priority", 13.75005),
        (272_000, "fast", 6.90),
        (272_001, "fast", 13.75005),
        (272_000, "flex", 1.725),
        (272_001, "flex", 3.4375125),
    ],
)
def test_astra_cache_writes_follow_service_tier_and_context(tokens, tier, expected):
    resolved = get_pricing_for_model("gpt-6-astra")
    assert resolved is not None
    usage = UsageTokens(tokens, 1000, cache_write_input_tokens=tokens)
    assert calculate_cost_from_usage(usage, resolved[1], service_tier=tier) == pytest.approx(expected)


def test_missing_write_price_preserves_input_charge():
    usage = UsageTokens(100_000, 1000, 20_000, 50_000)
    assert calculate_cost_from_usage(usage, ModelPrice(10, 50, 1)) == pytest.approx(0.87)


@pytest.mark.parametrize("field", ["cached_tokens", "cache_write_tokens"])
@pytest.mark.parametrize("value", [True, "100", "invalid"])
def test_cache_write_count_uses_existing_strict_usage_contract(field, value):
    with pytest.raises(ValidationError):
        ResponseUsage.model_validate(
            {
                "input_tokens": 100,
                "output_tokens": 1,
                "input_tokens_details": {field: value},
            }
        )


def test_calculate_cost_breakdown_from_usage_cached_tokens():
    usage = UsageTokens(
        input_tokens=1_000.0,
        output_tokens=500.0,
        cached_input_tokens=200.0,
    )
    price = ModelPrice(input_per_1m=2.0, cached_input_per_1m=0.5, output_per_1m=4.0)

    breakdown = calculate_cost_breakdown_from_usage(usage, price)

    assert breakdown is not None
    assert breakdown.input_usd == pytest.approx((800 / 1_000_000) * 2.0)
    assert breakdown.cached_input_usd == pytest.approx((200 / 1_000_000) * 0.5)
    assert breakdown.output_usd == pytest.approx((500 / 1_000_000) * 4.0)
    assert breakdown.total_usd == pytest.approx(
        ((800 / 1_000_000) * 2.0) + ((200 / 1_000_000) * 0.5) + ((500 / 1_000_000) * 4.0)
    )


def test_calculate_cost_breakdown_from_usage_clamps_cached_tokens():
    usage = UsageTokens(
        input_tokens=100.0,
        output_tokens=500.0,
        cached_input_tokens=200.0,
    )
    price = ModelPrice(input_per_1m=2.0, cached_input_per_1m=0.5, output_per_1m=4.0)

    breakdown = calculate_cost_breakdown_from_usage(usage, price)

    assert breakdown is not None
    assert breakdown.input_usd == pytest.approx(0.0)
    assert breakdown.cached_input_usd == pytest.approx((100 / 1_000_000) * 0.5)
    assert breakdown.output_usd == pytest.approx((500 / 1_000_000) * 4.0)
    assert breakdown.total_usd == pytest.approx(((100 / 1_000_000) * 0.5) + ((500 / 1_000_000) * 4.0))


def test_calculate_cost_breakdown_from_usage_priority_service_tier():
    usage = UsageTokens(
        input_tokens=1_000_000.0,
        output_tokens=1_000_000.0,
        cached_input_tokens=100_000.0,
    )
    price = ModelPrice(
        input_per_1m=2.5,
        cached_input_per_1m=0.25,
        output_per_1m=15.0,
        priority_input_per_1m=5.0,
        priority_cached_input_per_1m=0.5,
        priority_output_per_1m=30.0,
    )

    breakdown = calculate_cost_breakdown_from_usage(
        usage,
        price,
        service_tier="priority",
    )

    assert breakdown is not None
    assert breakdown.input_usd == pytest.approx(4.5)
    assert breakdown.cached_input_usd == pytest.approx(0.05)
    assert breakdown.output_usd == pytest.approx(30.0)
    assert breakdown.total_usd == pytest.approx(34.55)


def test_calculate_cost_breakdown_from_usage_precision_rounds_components_first():
    usage = UsageTokens(
        input_tokens=200_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=100_000.0,
    )
    price = ModelPrice(input_per_1m=0.144, cached_input_per_1m=0.144, output_per_1m=0.144)

    breakdown = calculate_cost_breakdown_from_usage(usage, price, precision=2)

    assert breakdown is not None
    assert breakdown.input_usd == pytest.approx(0.01)
    assert breakdown.cached_input_usd == pytest.approx(0.01)
    assert breakdown.output_usd == pytest.approx(0.01)
    assert breakdown.total_usd == pytest.approx(0.03)


def test_calculate_cost_from_usage_priority_service_tier():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.4"]

    cost = calculate_cost_from_usage(usage, price, service_tier="priority")

    assert cost == pytest.approx(35.0)


def test_calculate_cost_from_usage_flex_service_tier():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.4-mini"]

    cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    assert cost == pytest.approx(2.625)


@pytest.mark.parametrize(
    ("model", "input_tokens", "service_tier", "expected_cost"),
    [
        ("gpt-6.2-astra", 272_000, None, 5.416),
        ("gpt-6.2-astra", 272_001, None, 8.832016),
        ("gpt-6.2-astra", 272_000, "priority", 10.832),
        ("gpt-6.2-astra", 272_001, "priority", 17.664032),
        ("gpt-6.2-astra", 272_000, "fast", 10.832),
        ("gpt-6.2-astra", 272_001, "fast", 17.664032),
        ("gpt-6.2-sol", 272_000, None, 1.354),
        ("gpt-6.2-sol", 272_001, None, 2.208004),
        ("gpt-6.2-sol", 272_000, "priority", 2.708),
        ("gpt-6.2-sol", 272_001, "priority", 4.416008),
        ("gpt-6.2-sol", 272_000, "fast", 2.708),
        ("gpt-6.2-sol", 272_001, "fast", 4.416008),
        ("gpt-6.2-sol", 272_000, "flex", 1.354),
        ("gpt-6.2-sol", 272_001, "flex", 2.208004),
    ],
)
def test_gpt_6_2_pricing(model: str, input_tokens: int, service_tier: str | None, expected_cost: float) -> None:
    usage = UsageTokens(input_tokens=input_tokens, output_tokens=100_000, cached_input_tokens=100_000)

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS[model], service_tier=service_tier)

    assert cost == pytest.approx(expected_cost)


@pytest.mark.parametrize(
    ("model", "service_tier", "expected_cost"),
    [
        ("gpt-5.6-sol", None, 30.55),
        ("gpt-5.6-sol", "flex", 15.275),
        ("gpt-5.6-sol", "priority", 61.1),
        ("gpt-5.6-sol", "fast", 61.1),
        ("gpt-5.6-terra", None, 12.22),
        ("gpt-5.6-terra", "flex", 6.11),
        ("gpt-5.6-terra", "priority", 24.44),
        ("gpt-5.6-terra", "fast", 24.44),
        ("gpt-5.6-luna", None, 1.222),
        ("gpt-5.6-luna", "flex", 0.611),
        ("gpt-5.6-luna", "priority", 2.444),
        ("gpt-5.6-luna", "fast", 2.444),
    ],
)
def test_calculate_cost_from_usage_gpt_5_6_service_tiers(
    model: str,
    service_tier: str | None,
    expected_cost: float,
) -> None:
    usage = UsageTokens(
        input_tokens=200_000.0,
        output_tokens=1_000_000.0,
        cached_input_tokens=100_000.0,
    )

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS[model], service_tier=service_tier)

    assert cost == pytest.approx(expected_cost)


@pytest.mark.parametrize(
    ("model", "service_tier", "expected_cost"),
    [
        ("gpt-5.6-sol", None, 7.05),
        ("gpt-5.6-sol", "flex", 3.525),
        ("gpt-5.6-terra", None, 2.82),
        ("gpt-5.6-terra", "flex", 1.41),
        ("gpt-5.6-luna", None, 0.282),
        ("gpt-5.6-luna", "flex", 0.141),
    ],
)
def test_calculate_cost_from_usage_gpt_5_6_long_context(
    model: str,
    service_tier: str | None,
    expected_cost: float,
) -> None:
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
    )

    cost = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS[model], service_tier=service_tier)

    assert cost == pytest.approx(expected_cost)


@pytest.mark.parametrize(
    ("model", "standard_input_rate", "long_context_input_rate"),
    [
        ("gpt-5.6-sol", 5.0, 10.0),
        ("gpt-5.6-terra", 2.0, 4.0),
        ("gpt-5.6-luna", 0.2, 0.4),
    ],
)
def test_calculate_cost_from_usage_gpt_5_6_uses_272k_long_context_boundary(
    model: str,
    standard_input_rate: float,
    long_context_input_rate: float,
) -> None:
    price = DEFAULT_PRICING_MODELS[model]

    at_boundary = calculate_cost_from_usage(UsageTokens(input_tokens=272_000.0, output_tokens=0.0), price)
    above_boundary = calculate_cost_from_usage(UsageTokens(input_tokens=272_001.0, output_tokens=0.0), price)

    assert at_boundary == pytest.approx(272_000 / 1_000_000 * standard_input_rate)
    assert above_boundary == pytest.approx(272_001 / 1_000_000 * long_context_input_rate)


def test_calculate_cost_from_usage_service_tier_trims_whitespace():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    priority_price = DEFAULT_PRICING_MODELS["gpt-5.4"]
    flex_price = DEFAULT_PRICING_MODELS["gpt-5.4-mini"]

    priority_cost = calculate_cost_from_usage(usage, priority_price, service_tier=" priority ")
    flex_cost = calculate_cost_from_usage(usage, flex_price, service_tier=" flex ")

    assert priority_cost == pytest.approx(35.0)
    assert flex_cost == pytest.approx(2.625)


def test_calculate_cost_from_usage_legacy_gpt_5_service_tiers() -> None:
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)

    gpt_5_priority = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5"], service_tier="priority")
    gpt_5_1_flex = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.1"], service_tier="flex")
    gpt_5_2_priority = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.2"], service_tier="priority")
    gpt_5_2_flex = calculate_cost_from_usage(usage, DEFAULT_PRICING_MODELS["gpt-5.2"], service_tier="flex")

    assert gpt_5_priority == pytest.approx(22.5)
    assert gpt_5_1_flex == pytest.approx(5.625)
    assert gpt_5_2_priority == pytest.approx(31.5)
    assert gpt_5_2_flex == pytest.approx(7.875)


def test_calculate_cost_from_usage_unsupported_tiers_fall_back_to_standard():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    codex_mini = DEFAULT_PRICING_MODELS["gpt-5.1-codex-mini"]
    gpt_5_3_chat = DEFAULT_PRICING_MODELS["gpt-5.3-chat-latest"]
    gpt_5_2_chat = DEFAULT_PRICING_MODELS["gpt-5.2-chat-latest"]

    codex_mini_priority = calculate_cost_from_usage(usage, codex_mini, service_tier="priority")
    codex_mini_flex = calculate_cost_from_usage(usage, codex_mini, service_tier="flex")
    gpt_5_3_chat_priority = calculate_cost_from_usage(usage, gpt_5_3_chat, service_tier="priority")
    gpt_5_2_chat_priority = calculate_cost_from_usage(usage, gpt_5_2_chat, service_tier="priority")
    gpt_5_2_chat_flex = calculate_cost_from_usage(usage, gpt_5_2_chat, service_tier="flex")

    assert codex_mini_priority == pytest.approx(2.25)
    assert codex_mini_flex == pytest.approx(2.25)
    assert gpt_5_3_chat_priority == pytest.approx(15.75)
    assert gpt_5_2_chat_priority == pytest.approx(15.75)
    assert gpt_5_2_chat_flex == pytest.approx(15.75)


def test_calculate_cost_from_usage_gpt_5_2_codex_priority():
    usage = UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.2-codex"]

    cost = calculate_cost_from_usage(usage, price, service_tier="priority")

    assert cost == pytest.approx(31.5)


def test_calculate_cost_from_usage_gpt_5_4_pro_flex():
    usage = UsageTokens(input_tokens=200_000.0, output_tokens=1_000_000.0)
    price = DEFAULT_PRICING_MODELS["gpt-5.4-pro"]

    cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    assert cost == pytest.approx(93.0)


def test_calculate_cost_from_usage_gpt_5_4_long_context():
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (250_000 / 1_000_000) * 5.0 + (50_000 / 1_000_000) * 0.5 + (100_000 / 1_000_000) * 22.5
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_4_long_context_flex():
    usage = UsageTokens(
        input_tokens=300_000.0,
        output_tokens=100_000.0,
        cached_input_tokens=50_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4"]

    cost = calculate_cost_from_usage(usage, price, service_tier="flex")

    expected = (250_000 / 1_000_000) * 2.5 + (50_000 / 1_000_000) * 0.25 + (100_000 / 1_000_000) * 11.25
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_4_mini():
    usage = UsageTokens(
        input_tokens=1_000_000.0,
        output_tokens=1_000_000.0,
        cached_input_tokens=100_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4-mini"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (900_000 / 1_000_000) * 0.75 + (100_000 / 1_000_000) * 0.075 + (1_000_000 / 1_000_000) * 4.5
    assert cost == pytest.approx(expected)


def test_calculate_cost_from_usage_gpt_5_4_nano():
    usage = UsageTokens(
        input_tokens=1_000_000.0,
        output_tokens=1_000_000.0,
        cached_input_tokens=100_000.0,
    )
    price = DEFAULT_PRICING_MODELS["gpt-5.4-nano"]

    cost = calculate_cost_from_usage(usage, price)

    expected = (900_000 / 1_000_000) * 0.20 + (100_000 / 1_000_000) * 0.02 + (1_000_000 / 1_000_000) * 1.25
    assert cost == pytest.approx(expected)


def test_calculate_costs_aggregates_by_model():
    items = [
        CostItem(model="gpt-5.1", usage=UsageTokens(input_tokens=1000.0, output_tokens=1000.0)),
        CostItem(model="gpt-5.1-variant", usage=UsageTokens(input_tokens=2000.0, output_tokens=1000.0)),
    ]
    result = calculate_costs(items, DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)
    assert result.currency == "USD"
    by_model = {entry.model: entry.usd for entry in result.by_model}
    assert "gpt-5.1" in by_model
    assert by_model["gpt-5.1"] > 0


def test_calculate_costs_uses_service_tier():
    items = [
        CostItem(
            model="gpt-5.4",
            service_tier="priority",
            usage=UsageTokens(input_tokens=1_000_000.0, output_tokens=1_000_000.0),
        ),
    ]

    result = calculate_costs(items, DEFAULT_PRICING_MODELS, DEFAULT_MODEL_ALIASES)

    assert result.total_usd_7d == pytest.approx(35.0)
