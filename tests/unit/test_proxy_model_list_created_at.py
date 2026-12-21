from __future__ import annotations

import pytest

from app.core.openai.model_registry import UpstreamModel
from app.core.types import JsonValue
from app.modules.proxy.api import _model_list_created_at

pytestmark = pytest.mark.unit


def _upstream_model_with_raw(raw: dict[str, JsonValue]) -> UpstreamModel:
    return UpstreamModel(
        slug="test-model",
        display_name="test-model",
        description="test-model",
        context_window=8192,
        input_modalities=("text",),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
        base_instructions="",
        raw=raw,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"created": 1_700_000_123}, 1_700_000_123),
        ({"created": 1_700_000_123.75}, 1_700_000_123),
        ({"created_at": 1_700_000_456}, 1_700_000_456),
        ({"createdAt": 1_700_000_789.25}, 1_700_000_789),
        ({"created": 10**400}, 10**400),
        ({"created": float("inf")}, 0),
        ({"created": float("-inf")}, 0),
        ({"created": float("nan")}, 0),
        ({"created": float("inf"), "created_at": 1_700_000_456}, 1_700_000_456),
        ({"created": True, "created_at": False}, 0),
        ({"created": True, "created_at": 1_700_000_456}, 1_700_000_456),
        ({"created": "1700000123"}, 0),
        ({}, 0),
    ],
)
def test_model_list_created_at_handles_finite_and_non_finite_values(
    raw: dict[str, JsonValue],
    expected: int,
) -> None:
    assert _model_list_created_at(_upstream_model_with_raw(raw)) == expected
