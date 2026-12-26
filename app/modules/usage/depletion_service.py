from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import TypeAlias

from app.core.usage.depletion import (
    classify_risk,
    compute_burn_rate,
    compute_depletion_risk,
    compute_safe_usage_percent,
)
from app.core.utils.time import naive_utc_to_epoch, to_utc_naive, utcnow

# Per-account cache key: (account_id, limit_name, window).
_StateKey: TypeAlias = tuple[str, str, str]
_RowEdgeSignature = tuple[int | None, datetime, float, float | None, int | None]


@dataclass(frozen=True)
class _HistorySignature:
    row_count: int
    first: _RowEdgeSignature
    latest: _RowEdgeSignature
    content_digest: int


class _SignedHistory(list):
    def __init__(self, rows: Iterable, signature: _HistorySignature) -> None:
        super().__init__(rows)
        self.depletion_history_signature = signature


RECENT_BURN_WINDOW = timedelta(hours=6)
_cached_rates: dict[_StateKey, float | None] = {}
_history_signatures: dict[_StateKey, _HistorySignature] = {}


@dataclass
class DepletionMetrics:
    risk: float
    risk_level: str  # "safe" | "warning" | "danger" | "critical"
    rate_per_second: float
    burn_rate: float
    safe_usage_percent: float  # budget line position
    projected_exhaustion_at: datetime | None
    seconds_until_exhaustion: float | None


@dataclass
class AggregateDepletionMetrics:
    risk: float
    risk_level: str
    burn_rate: float
    safe_usage_percent: float
    projected_exhaustion_at: datetime | None
    seconds_until_exhaustion: float | None


def compute_depletion_for_account(
    account_id: str,
    limit_name: str,
    window: str,
    history: list,  # list of objects with: used_percent, recorded_at, reset_at, window_minutes
    now: datetime | None = None,
) -> DepletionMetrics | None:
    """Compute depletion from the account's ordered recent quota observations."""
    now = now or utcnow()
    history = recent_burn_history(history, now)
    key: _StateKey = (account_id, limit_name, window)
    if not history:
        _cached_rates.pop(key, None)
        _history_signatures.pop(key, None)
        return None

    signature = _history_signature(history)
    if _history_signatures.get(key) != signature:
        _cached_rates[key] = observed_rate_per_second(history)
        _history_signatures[key] = signature
    rate = _cached_rates[key]
    if rate is None:
        return None

    latest = history[-1]
    used_percent = latest.used_percent

    seconds_until_reset = 0.0
    if latest.reset_at is not None:
        seconds_until_reset = max(0.0, latest.reset_at - naive_utc_to_epoch(now))
        if seconds_until_reset == 0.0:
            # Window has already reset — the stale used_percent is
            # meaningless.  Clear cached state so next refresh starts fresh.
            _cached_rates.pop(key, None)
            _history_signatures.pop(key, None)
            return None
    elif latest.window_minutes is not None:
        # Without reset_at we cannot know when the window started.  Use
        # the full window duration as a conservative upper bound rather
        # than guessing from the first observed sample (which may appear
        # mid-window and dramatically underestimate remaining time).
        seconds_until_reset = max(0.0, float(latest.window_minutes * 60))

    total_window_seconds = (latest.window_minutes * 60) if latest.window_minutes else 0.0
    seconds_elapsed = max(0.0, total_window_seconds - seconds_until_reset)

    risk = compute_depletion_risk(used_percent, rate, seconds_until_reset)
    risk_level = classify_risk(risk)
    burn_rate = compute_burn_rate(rate, 100.0 - used_percent, seconds_until_reset)
    safe_pct = compute_safe_usage_percent(seconds_elapsed, total_window_seconds)

    projected_exhaustion_at = None
    seconds_until_exhaustion = None
    if rate > 0 and seconds_until_reset > 0:
        remaining = max(0.0, 100.0 - used_percent)
        secs = remaining / rate
        if secs <= seconds_until_reset:
            seconds_until_exhaustion = secs
            projected_exhaustion_at = now + timedelta(seconds=secs)
        # else: exhaustion falls after the window resets — leave as None

    return DepletionMetrics(
        risk=risk,
        risk_level=risk_level,
        rate_per_second=rate,
        burn_rate=burn_rate,
        safe_usage_percent=safe_pct,
        projected_exhaustion_at=projected_exhaustion_at,
        seconds_until_exhaustion=seconds_until_exhaustion,
    )


def compute_aggregate_depletion(
    per_account_metrics: Sequence[DepletionMetrics | None],
) -> AggregateDepletionMetrics | None:
    """
    Aggregate depletion metrics across accounts using max(risk).
    Returns None if no valid metrics.
    """
    valid = [m for m in per_account_metrics if m is not None]
    if not valid:
        return None

    # Use all fields from the worst-case account so that risk, safe-line,
    # burn rate, and exhaustion ETA are internally consistent.
    worst = max(valid, key=lambda m: m.risk)

    return AggregateDepletionMetrics(
        risk=worst.risk,
        risk_level=worst.risk_level,
        burn_rate=worst.burn_rate,
        safe_usage_percent=worst.safe_usage_percent,
        projected_exhaustion_at=worst.projected_exhaustion_at,
        seconds_until_exhaustion=worst.seconds_until_exhaustion,
    )


def reset_depletion_cache() -> None:
    """Clear cached depletion rates and signatures. Used for testing."""
    _cached_rates.clear()
    _history_signatures.clear()


def prune_depletion_cache(active_keys: Iterable[tuple[str, str, str]]) -> None:
    """Drop depletion cache entries outside the current account/window set."""
    keep = set(active_keys)
    for key in set(_cached_rates) | set(_history_signatures):
        if key not in keep:
            _cached_rates.pop(key, None)
            _history_signatures.pop(key, None)


def recent_burn_history(history: list, now: datetime) -> list:
    """Select the inclusive six-hour interval from rows ordered by observation time."""
    now = to_utc_naive(now)
    cutoff = now - RECENT_BURN_WINDOW
    if not history or (cutoff <= to_utc_naive(history[0].recorded_at) and to_utc_naive(history[-1].recorded_at) <= now):
        return history
    return [row for row in history if cutoff <= to_utc_naive(row.recorded_at) <= now]


_RESET_AT_MATCH_TOLERANCE_SECONDS = 5


def observed_rate_per_second(history: list) -> float | None:
    """Positive quota movement per observed second, over at least half an hour.

    Only intervals inside one quota period count, and only for the window
    length the latest row reports. None when no such interval exists.
    """
    used = observed_seconds = 0.0
    for previous, current in pairwise(history):
        window_lengths = {previous.window_minutes, current.window_minutes, history[-1].window_minutes} - {None}
        if len(window_lengths) > 1:
            continue
        if (
            previous.reset_at is not None
            and current.reset_at is not None
            and abs(previous.reset_at - current.reset_at) > _RESET_AT_MATCH_TOLERANCE_SECONDS
        ):
            continue
        if current.used_percent < previous.used_percent:
            continue  # The counter only falls at a reset, which may carry no timestamp.
        observed_seconds += (to_utc_naive(current.recorded_at) - to_utc_naive(previous.recorded_at)).total_seconds()
        used += current.used_percent - previous.used_percent
    return used / max(1800.0, observed_seconds) if observed_seconds > 0 else None


def attach_depletion_history_signature(history: Iterable) -> list:
    """Return a list carrying a compact content signature for cache checks.

    Dashboard code already iterates fetched rows while grouping/filtering them;
    attaching the digest there keeps cache-hit checks O(1) and avoids retaining
    a tuple per history row in the module-level cache.
    """
    rows = list(history)
    return _signed_history_from_rows(rows)


def filter_depletion_history_since(history: Iterable, cutoff: datetime) -> list:
    """Filter rows by cutoff and attach the cache signature."""
    rows = [entry for entry in history if entry.recorded_at >= cutoff]
    if not rows:
        return []
    return _SignedHistory(rows, _history_signature_from_rows(rows))


def _history_signature(history: list) -> _HistorySignature:
    attached = getattr(history, "depletion_history_signature", None)
    if isinstance(attached, _HistorySignature):
        return attached
    return _history_signature_from_rows(history)


def _history_signature_from_rows(history: list) -> _HistorySignature:
    if not history:
        raise ValueError("history must not be empty")
    # One fixed-width hash over every row's value-bearing fields: cheap
    # enough to run per dashboard poll on dense histories, and still
    # detects in-place corrections that leave the edges and count intact.
    # The signature cache is process-local, so a process-local ``hash`` is
    # sufficient; only the int is retained, never the per-row tuples.
    edges = tuple(map(_row_edge_signature, history))
    return _HistorySignature(
        row_count=len(edges),
        first=edges[0],
        latest=edges[-1],
        content_digest=hash(edges),
    )


def _signed_history_from_rows(history: list) -> list:
    return _SignedHistory(history, _history_signature_from_rows(history))


def _row_edge_signature(entry) -> _RowEdgeSignature:
    return (
        getattr(entry, "id", None),
        entry.recorded_at,
        entry.used_percent,
        entry.reset_at,
        entry.window_minutes,
    )
