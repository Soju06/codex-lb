from __future__ import annotations

from typing import Literal

RISK_WARNING = 0.60
RISK_DANGER = 0.80
RISK_CRITICAL = 0.95


def compute_burn_rate(
    current_rate: float,
    remaining_percent: float,
    seconds_until_reset: float,
) -> float:
    if current_rate == 0 or seconds_until_reset == 0:
        return 0.0

    sustainable_rate = remaining_percent / seconds_until_reset
    if sustainable_rate == 0:
        return 0.0
    return current_rate / sustainable_rate


def compute_depletion_risk(
    used_percent: float,
    rate_per_second: float,
    seconds_until_reset: float,
) -> float:
    effective_rate = max(0.0, rate_per_second)
    projected = used_percent + (effective_rate * seconds_until_reset)
    return min(projected / 100.0, 1.0)


def compute_safe_usage_percent(
    seconds_elapsed: float,
    total_window_seconds: float,
) -> float:
    if total_window_seconds == 0:
        return 0.0

    progress = seconds_elapsed / total_window_seconds
    clamped_progress = min(max(progress, 0.0), 1.0)
    return clamped_progress * 100.0


def classify_risk(risk: float) -> Literal["safe", "warning", "danger", "critical"]:
    if risk >= RISK_CRITICAL:
        return "critical"
    if risk >= RISK_DANGER:
        return "danger"
    if risk >= RISK_WARNING:
        return "warning"
    return "safe"


def aggregate_risks(risks: list[float]) -> float:
    return max(risks) if risks else 0.0
