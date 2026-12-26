from __future__ import annotations

from dataclasses import dataclass as _dc
from datetime import datetime, timedelta, timezone

import pytest

from app.modules.usage.depletion_service import (
    DepletionMetrics,
    attach_depletion_history_signature,
    compute_aggregate_depletion,
    compute_depletion_for_account,
    prune_depletion_cache,
    reset_depletion_cache,
)

pytestmark = pytest.mark.unit

BASE_TIME = datetime(2026, 3, 9, 12, 0, 0, tzinfo=timezone.utc)


@_dc
class _FakeEntry:
    account_id: str
    used_percent: float
    recorded_at: datetime
    reset_at: int | None
    window_minutes: int | None


def _entry(
    used_percent: float,
    recorded_at: datetime,
    reset_at: int | None = None,
    window_minutes: int | None = 300,
    account_id: str = "acc1",
) -> _FakeEntry:
    return _FakeEntry(
        account_id=account_id,
        used_percent=used_percent,
        recorded_at=recorded_at,
        reset_at=reset_at,
        window_minutes=window_minutes,
    )


def _signed(history: list[_FakeEntry]) -> list[_FakeEntry]:
    return attach_depletion_history_signature(history)


def test_depletion_metrics_dataclass_shape() -> None:
    m = DepletionMetrics(
        risk=0.5,
        risk_level="warning",
        rate_per_second=0.001,
        burn_rate=1.5,
        safe_usage_percent=50.0,
        projected_exhaustion_at=None,
        seconds_until_exhaustion=None,
    )
    assert m.risk == pytest.approx(0.5)
    assert m.risk_level == "warning"
    assert m.rate_per_second == pytest.approx(0.001)


def test_compute_depletion_insufficient_history() -> None:
    reset_depletion_cache()
    history = [_entry(10.0, BASE_TIME)]  # only 1 point
    result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=5)
    )
    assert result is None


def test_compute_depletion_sufficient_history() -> None:
    reset_depletion_cache()
    history = [
        _entry(10.0, BASE_TIME),
        _entry(15.0, BASE_TIME + timedelta(minutes=1)),
    ]
    result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=2)
    )
    assert result is not None
    assert isinstance(result, DepletionMetrics)
    assert 0.0 <= result.risk <= 1.0
    assert result.risk_level in ("safe", "warning", "danger", "critical")


def test_compute_depletion_zero_rate_is_safe() -> None:
    reset_depletion_cache()
    # Flat usage — no increase → rate=0 → risk = used_percent/100
    history = [
        _entry(50.0, BASE_TIME),
        _entry(50.0, BASE_TIME + timedelta(minutes=1)),
        _entry(50.0, BASE_TIME + timedelta(minutes=2)),
    ]
    result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=3)
    )
    assert result is not None
    # used=50%, rate=0 → projected=50% → risk=0.5
    assert result.risk == 0.5
    assert result.rate_per_second == result.burn_rate == 0.0
    assert result.risk_level == "safe"


def test_compute_depletion_window_reset_handled() -> None:
    reset_depletion_cache()
    # Usage drops from 90% to 5% — window reset
    history = [
        _entry(90.0, BASE_TIME),
        _entry(95.0, BASE_TIME + timedelta(minutes=1)),
        _entry(5.0, BASE_TIME + timedelta(minutes=2)),  # reset
    ]
    result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=3)
    )
    # Only the 5-point increase before the reset contributes.
    assert result is not None
    assert result.rate_per_second == pytest.approx(5 / 1800)


def test_compute_depletion_empty_history() -> None:
    reset_depletion_cache()
    result = compute_depletion_for_account("acc1", "codex_other", "primary", [], now=BASE_TIME)
    assert result is None


def test_aggregate_depletion_max_risk() -> None:
    metrics = [
        DepletionMetrics(
            risk=0.3,
            risk_level="safe",
            rate_per_second=0.001,
            burn_rate=0.5,
            safe_usage_percent=50.0,
            projected_exhaustion_at=None,
            seconds_until_exhaustion=None,
        ),
        DepletionMetrics(
            risk=0.8,
            risk_level="danger",
            rate_per_second=0.005,
            burn_rate=2.0,
            safe_usage_percent=50.0,
            projected_exhaustion_at=None,
            seconds_until_exhaustion=None,
        ),
        DepletionMetrics(
            risk=0.5,
            risk_level="warning",
            rate_per_second=0.002,
            burn_rate=1.0,
            safe_usage_percent=50.0,
            projected_exhaustion_at=None,
            seconds_until_exhaustion=None,
        ),
    ]
    result = compute_aggregate_depletion(metrics)
    assert result is not None
    assert result.risk == pytest.approx(0.8)
    assert result.risk_level == "danger"


def test_aggregate_depletion_empty_returns_none() -> None:
    result = compute_aggregate_depletion([])
    assert result is None


def test_aggregate_depletion_all_none_returns_none() -> None:
    result = compute_aggregate_depletion([None, None])
    assert result is None


def test_aggregate_depletion_single_metric() -> None:
    metrics = [
        DepletionMetrics(
            risk=0.7,
            risk_level="warning",
            rate_per_second=0.003,
            burn_rate=1.5,
            safe_usage_percent=60.0,
            projected_exhaustion_at=None,
            seconds_until_exhaustion=None,
        )
    ]
    result = compute_aggregate_depletion(metrics)
    assert result is not None
    assert result.risk == pytest.approx(0.7)
    assert result.risk_level == "warning"


def test_reset_depletion_cache_clears_state() -> None:
    reset_depletion_cache()
    history = [
        _entry(10.0, BASE_TIME),
        _entry(20.0, BASE_TIME + timedelta(minutes=1)),
    ]
    # First call — builds state
    compute_depletion_for_account("acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=2))
    # Reset
    reset_depletion_cache()
    # After reset, single point returns None
    result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", [_entry(10.0, BASE_TIME)], now=BASE_TIME + timedelta(minutes=3)
    )
    assert result is None


def test_repeated_calls_with_same_history_are_idempotent() -> None:
    """R5-F1: Replaying the same history must not cause observed rate drift."""
    reset_depletion_cache()
    history = [
        _entry(10.0, BASE_TIME),
        _entry(15.0, BASE_TIME + timedelta(minutes=1)),
        _entry(20.0, BASE_TIME + timedelta(minutes=2)),
    ]
    now = BASE_TIME + timedelta(minutes=3)

    # First call computes initial metrics
    result1 = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert result1 is not None

    # Repeated calls with same history must return identical risk (no drift)
    result2 = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert result2 is not None
    assert result2.risk == pytest.approx(result1.risk)
    assert result2.rate_per_second == pytest.approx(result1.rate_per_second)

    result3 = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert result3 is not None
    assert result3.risk == pytest.approx(result1.risk)
    assert result3.rate_per_second == pytest.approx(result1.rate_per_second)


def test_new_entries_update_rate() -> None:
    """R5-F1: New entries beyond the last timestamp must still be processed."""
    reset_depletion_cache()
    history_batch1 = [
        _entry(10.0, BASE_TIME),
        _entry(15.0, BASE_TIME + timedelta(minutes=1)),
    ]
    now1 = BASE_TIME + timedelta(minutes=2)
    result1 = compute_depletion_for_account("acc1", "codex_other", "primary", history_batch1, now=now1)
    assert result1 is not None

    # Second call with additional newer entries
    history_batch2 = history_batch1 + [
        _entry(25.0, BASE_TIME + timedelta(minutes=2)),
        _entry(35.0, BASE_TIME + timedelta(minutes=3)),
    ]
    now2 = BASE_TIME + timedelta(minutes=4)
    result2 = compute_depletion_for_account("acc1", "codex_other", "primary", history_batch2, now=now2)
    assert result2 is not None
    # Rate should be higher now (usage accelerated from 5%/min to 10%/min)
    assert result2.rate_per_second > result1.rate_per_second


def test_aged_out_samples_do_not_keep_stale_rate_influence() -> None:
    reset_depletion_cache()
    full_window_history = [
        _entry(10.0, BASE_TIME),
        _entry(70.0, BASE_TIME + timedelta(minutes=1)),
        _entry(80.0, BASE_TIME + timedelta(minutes=2)),
    ]
    full_window_result = compute_depletion_for_account(
        "acc1",
        "codex_other",
        "primary",
        full_window_history,
        now=BASE_TIME + timedelta(minutes=3),
    )
    assert full_window_result is not None

    in_window_history = full_window_history[1:]
    in_window_result = compute_depletion_for_account(
        "acc1",
        "codex_other",
        "primary",
        in_window_history,
        now=BASE_TIME + timedelta(minutes=3),
    )
    assert in_window_result is not None
    assert in_window_result.rate_per_second == pytest.approx(10.0 / 1800.0)
    assert in_window_result.rate_per_second < full_window_result.rate_per_second


def test_repeated_call_with_unchanged_history_skips_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #537: dashboard polls must reuse the cached rate when the
    in-window history is unchanged, instead of replaying every usage row."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    history = _signed(
        [
            _entry(10.0, BASE_TIME),
            _entry(20.0, BASE_TIME + timedelta(minutes=1)),
            _entry(30.0, BASE_TIME + timedelta(minutes=2)),
        ]
    )
    now = BASE_TIME + timedelta(minutes=3)

    rebuild_calls = 0
    digest_rebuild_calls = 0
    real_rebuild = depletion_service.observed_rate_per_second
    real_digest_rebuild = depletion_service._history_signature_from_rows

    def _counting_rebuild(history_arg):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return real_rebuild(history_arg)

    def _counting_digest_rebuild(history_arg):
        nonlocal digest_rebuild_calls
        digest_rebuild_calls += 1
        return real_digest_rebuild(history_arg)

    monkeypatch.setattr(depletion_service, "observed_rate_per_second", _counting_rebuild)
    monkeypatch.setattr(depletion_service, "_history_signature_from_rows", _counting_digest_rebuild)

    first = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert first is not None
    assert rebuild_calls == 1
    assert digest_rebuild_calls == 0

    # Subsequent polls with the exact same in-window history must not re-walk
    # the history or rebuild a full-row signature. The result must remain
    # identical.
    second = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert second is not None
    assert rebuild_calls == 1
    assert digest_rebuild_calls == 0
    assert second.rate_per_second == pytest.approx(first.rate_per_second)
    assert second.risk == pytest.approx(first.risk)

    third = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert third is not None
    assert rebuild_calls == 1
    assert digest_rebuild_calls == 0


def test_signature_cache_stores_compact_digest_not_per_row_tuple() -> None:
    """The retained cache signature should stay bounded for large histories."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    history = _signed([_entry(float(index), BASE_TIME + timedelta(minutes=index)) for index in range(100)])

    result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=101)
    )

    assert result is not None
    signature = depletion_service._history_signatures[("acc1", "codex_other", "primary")]
    assert signature.row_count == 100
    # A single fixed-width hash, not a per-row structure.
    assert isinstance(signature.content_digest, int)


def test_prune_depletion_cache_drops_absent_account_window_entries() -> None:
    """Dashboard lifecycle pruning prevents churned account/window keys from
    accumulating in the observed rate and signature caches."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    primary_history = _signed(
        [
            _entry(10.0, BASE_TIME, account_id="acc1"),
            _entry(20.0, BASE_TIME + timedelta(minutes=1), account_id="acc1"),
        ]
    )
    secondary_history = _signed(
        [
            _entry(30.0, BASE_TIME, account_id="acc2"),
            _entry(40.0, BASE_TIME + timedelta(minutes=1), account_id="acc2"),
        ]
    )

    primary = compute_depletion_for_account(
        "acc1", "codex_other", "primary", primary_history, now=BASE_TIME + timedelta(minutes=2)
    )
    secondary = compute_depletion_for_account(
        "acc2", "codex_other", "secondary", secondary_history, now=BASE_TIME + timedelta(minutes=2)
    )

    assert primary is not None
    assert secondary is not None
    assert set(depletion_service._history_signatures) == {
        ("acc1", "codex_other", "primary"),
        ("acc2", "codex_other", "secondary"),
    }

    prune_depletion_cache({("acc1", "codex_other", "primary")})

    assert set(depletion_service._history_signatures) == {("acc1", "codex_other", "primary")}
    assert set(depletion_service._cached_rates) == {("acc1", "codex_other", "primary")}


def test_new_history_row_invalidates_memoized_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a new usage row lands the cache must rebuild so the rate reflects
    the latest observations."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    history = _signed(
        [
            _entry(10.0, BASE_TIME),
            _entry(15.0, BASE_TIME + timedelta(minutes=1)),
        ]
    )

    rebuild_calls = 0
    real_rebuild = depletion_service.observed_rate_per_second

    def _counting_rebuild(history_arg):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return real_rebuild(history_arg)

    monkeypatch.setattr(depletion_service, "observed_rate_per_second", _counting_rebuild)

    first = compute_depletion_for_account(
        "acc1", "codex_other", "primary", history, now=BASE_TIME + timedelta(minutes=2)
    )
    assert first is not None
    assert rebuild_calls == 1

    appended_history = _signed([*history, _entry(40.0, BASE_TIME + timedelta(minutes=2))])
    second = compute_depletion_for_account(
        "acc1", "codex_other", "primary", appended_history, now=BASE_TIME + timedelta(minutes=3)
    )
    assert second is not None
    # Signature changed (new row appended) -> rebuild executed.
    assert rebuild_calls == 2
    # Rate must rise to reflect the steeper observation.
    assert second.rate_per_second > first.rate_per_second


def test_aged_out_row_invalidates_memoized_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the leading row of the in-window history drops away the cache must
    rebuild so the rate does not retain influence from samples now outside the
    window."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    full_history = _signed(
        [
            _entry(10.0, BASE_TIME),
            _entry(70.0, BASE_TIME + timedelta(minutes=1)),
            _entry(80.0, BASE_TIME + timedelta(minutes=2)),
        ]
    )

    rebuild_calls = 0
    real_rebuild = depletion_service.observed_rate_per_second

    def _counting_rebuild(history_arg):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return real_rebuild(history_arg)

    monkeypatch.setattr(depletion_service, "observed_rate_per_second", _counting_rebuild)

    full_result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", full_history, now=BASE_TIME + timedelta(minutes=3)
    )
    assert full_result is not None
    assert rebuild_calls == 1

    in_window_history = _signed(full_history[1:])
    truncated_result = compute_depletion_for_account(
        "acc1", "codex_other", "primary", in_window_history, now=BASE_TIME + timedelta(minutes=3)
    )
    assert truncated_result is not None
    assert rebuild_calls == 2
    assert truncated_result.rate_per_second != pytest.approx(full_result.rate_per_second)


def test_inplace_value_correction_invalidates_memoized_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex review on #588: when a row's `used_percent` is corrected in place
    (same timestamps, same row count) the cache must rebuild — otherwise we
    keep returning depletion metrics derived from the stale value."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    history = _signed(
        [
            _entry(10.0, BASE_TIME),
            _entry(20.0, BASE_TIME + timedelta(minutes=1)),
            _entry(30.0, BASE_TIME + timedelta(minutes=2)),
        ]
    )
    now = BASE_TIME + timedelta(minutes=3)

    rebuild_calls = 0
    real_rebuild = depletion_service.observed_rate_per_second

    def _counting_rebuild(history_arg):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return real_rebuild(history_arg)

    monkeypatch.setattr(depletion_service, "observed_rate_per_second", _counting_rebuild)

    first = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert first is not None
    assert rebuild_calls == 1

    # Same endpoints and row count, but the middle row is corrected. A signature
    # over the endpoints alone would reuse the stale rate.
    corrected_history = _signed(
        [
            history[0],
            _entry(35.0, BASE_TIME + timedelta(minutes=1)),
            history[2],
        ]
    )
    second = compute_depletion_for_account("acc1", "codex_other", "primary", corrected_history, now=now)
    assert second is not None
    assert rebuild_calls == 2
    assert first.rate_per_second == pytest.approx(20 / 1800)
    assert second.rate_per_second == pytest.approx(25 / 1800)


def test_inplace_reset_at_correction_invalidates_memoized_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex review on #588: corrections to value-bearing non-`used_percent`
    fields (here `reset_at`) must also invalidate the cache."""
    from app.modules.usage import depletion_service

    reset_depletion_cache()
    reset_epoch = int((BASE_TIME + timedelta(minutes=30)).timestamp())
    history = _signed(
        [
            _entry(10.0, BASE_TIME, reset_at=reset_epoch, window_minutes=60),
            _entry(20.0, BASE_TIME + timedelta(minutes=1), reset_at=reset_epoch, window_minutes=60),
            _entry(30.0, BASE_TIME + timedelta(minutes=2), reset_at=reset_epoch, window_minutes=60),
        ]
    )
    now = BASE_TIME + timedelta(minutes=3)

    rebuild_calls = 0
    real_rebuild = depletion_service.observed_rate_per_second

    def _counting_rebuild(history_arg):
        nonlocal rebuild_calls
        rebuild_calls += 1
        return real_rebuild(history_arg)

    monkeypatch.setattr(depletion_service, "observed_rate_per_second", _counting_rebuild)

    first = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert first is not None
    assert rebuild_calls == 1

    # Upstream extended the window — reset_at moved later on every row
    # (the same reset on all rows keeps the
    # within-window deltas intact).
    extended_reset = int((BASE_TIME + timedelta(minutes=90)).timestamp())
    corrected_history = _signed(
        [_entry(e.used_percent, e.recorded_at, reset_at=extended_reset, window_minutes=60) for e in history]
    )
    second = compute_depletion_for_account("acc1", "codex_other", "primary", corrected_history, now=now)
    assert second is not None
    assert rebuild_calls == 2
    # Extending reset_at lengthens seconds_until_reset which lowers the
    # sustainable_rate denominator in compute_burn_rate, so burn_rate must
    # rise; the cached pre-correction state would have produced the old,
    # lower burn_rate.
    assert second.burn_rate != pytest.approx(first.burn_rate)
    assert second.burn_rate > first.burn_rate


def test_post_reset_window_returns_none() -> None:
    """R30-F1: When reset_at is in the past, depletion should be None (window expired)."""
    reset_depletion_cache()
    reset_epoch = int((BASE_TIME + timedelta(minutes=5)).timestamp())
    history = [
        _entry(10.0, BASE_TIME, reset_at=reset_epoch, window_minutes=300),
        _entry(50.0, BASE_TIME + timedelta(minutes=1), reset_at=reset_epoch, window_minutes=300),
        _entry(80.0, BASE_TIME + timedelta(minutes=2), reset_at=reset_epoch, window_minutes=300),
    ]
    # 'now' is after the reset — the window has already expired
    now = BASE_TIME + timedelta(minutes=10)
    result = compute_depletion_for_account("acc1", "codex_other", "primary", history, now=now)
    assert result is None
    from app.modules.usage import depletion_service

    assert ("acc1", "codex_other", "primary") not in depletion_service._history_signatures


@pytest.mark.parametrize("reset", [False, True])
def test_whole_percent_steps_survive_dense_flat_tail(reset: bool) -> None:
    # Six 1% steps, one per hour. The final 64 polls all have the same value.
    start = BASE_TIME - timedelta(hours=6)
    reset_at = int((BASE_TIME + timedelta(days=2)).timestamp())
    rows = []
    for i in range(541):
        used = 20 + (i + 75) // 90
        # Upstream reset_after_seconds jitters by +/-1s across consecutive polls.
        reset_epoch = reset_at + (i % 3 - 1)
        if reset and i >= 270:
            used -= 23
            reset_epoch += 7 * 86400
        rows.append(_entry(used, start + timedelta(seconds=i * 40), reset_at=reset_epoch, window_minutes=10080))
    result = compute_depletion_for_account("acc1", "standard", "secondary", rows, now=BASE_TIME)
    assert result is not None
    # The 40 seconds across the reset are not measured.
    measured_share = 539 / 540 if reset else 1.0
    assert result.rate_per_second == pytest.approx(1 / 3600 / measured_share, rel=1e-12)
    remaining = 100 - rows[-1].used_percent
    assert rows[-1].reset_at is not None
    hours_to_reset = (rows[-1].reset_at - BASE_TIME.timestamp()) / 3600
    assert result.burn_rate == pytest.approx(hours_to_reset / remaining / measured_share, rel=1e-12)
    if remaining <= hours_to_reset:
        assert result.seconds_until_exhaustion == pytest.approx(remaining * 3600 * measured_share)
    else:
        assert result.seconds_until_exhaustion is None


@pytest.mark.parametrize("polls_per_second", [1, 3, 8])
def test_burst_uses_observed_span_including_subsecond_rows(polls_per_second: int) -> None:
    rows = [_entry(10, BASE_TIME - timedelta(hours=1))]
    for i in range(polls_per_second):
        rows.append(_entry(10 + (i + 1) / polls_per_second, BASE_TIME - timedelta(seconds=1 - i / polls_per_second)))
    rows.append(_entry(11, BASE_TIME))
    result = compute_depletion_for_account("acc1", "standard", "secondary", rows, now=BASE_TIME)
    assert result is not None
    assert result.rate_per_second == pytest.approx(1 / 3600, rel=1e-12)


def test_increasing_counter_across_reset_does_not_count_as_burn() -> None:
    reset = int((BASE_TIME + timedelta(days=2)).timestamp())
    history = [
        _entry(1, BASE_TIME - timedelta(hours=3), reset),
        _entry(2, BASE_TIME - timedelta(hours=2), reset),
        _entry(25, BASE_TIME - timedelta(hours=1), reset + 86400),
        _entry(27, BASE_TIME, reset + 86400),
    ]
    result = compute_depletion_for_account("acc1", "standard", "secondary", history, now=BASE_TIME)
    assert result is not None
    # One point in the first measured hour and two in the last; the hour across the reset is not measured.
    assert result.rate_per_second == pytest.approx(3 / (2 * 3600), rel=1e-12)


def test_no_comparable_interval_reports_nothing() -> None:
    reset = int((BASE_TIME + timedelta(days=2)).timestamp())
    across_reset = [_entry(90, BASE_TIME - timedelta(hours=2), reset - 86400), _entry(25, BASE_TIME, reset)]
    assert compute_depletion_for_account("acc1", "standard", "secondary", across_reset, now=BASE_TIME) is None


def test_reset_without_timestamp_is_not_measured() -> None:
    history = [
        _entry(90, BASE_TIME - timedelta(hours=3)),
        _entry(95, BASE_TIME - timedelta(hours=2)),
        _entry(5, BASE_TIME),
    ]
    result = compute_depletion_for_account("acc1", "standard", "primary", history, now=BASE_TIME)
    assert result is not None
    assert result.rate_per_second == pytest.approx(5 / 3600, rel=1e-12)
    assert compute_depletion_for_account("acc1", "standard", "primary", history[1:], now=BASE_TIME) is None


def test_other_window_length_does_not_count_as_burn() -> None:
    reset = int((BASE_TIME + timedelta(days=2)).timestamp())
    history = [
        _entry(10, BASE_TIME - timedelta(hours=5), window_minutes=300),
        _entry(90, BASE_TIME - timedelta(hours=3), window_minutes=300),
        _entry(10, BASE_TIME - timedelta(hours=2), reset, window_minutes=10080),
        _entry(12, BASE_TIME, reset, window_minutes=10080),
    ]
    result = compute_depletion_for_account("acc1", "standard", "secondary", history, now=BASE_TIME)
    assert result is not None
    assert result.rate_per_second == pytest.approx(2 / (2 * 3600), rel=1e-12)


def test_saturated_account_has_no_residual_after_step_ages_out() -> None:
    reset = int((BASE_TIME + timedelta(days=2)).timestamp())
    rows = [
        _entry(99, BASE_TIME - timedelta(hours=6, seconds=1), reset),
        _entry(100, BASE_TIME - timedelta(hours=6), reset),
        _entry(100, BASE_TIME, reset),
    ]
    result = compute_depletion_for_account("acc1", "standard", "secondary", rows, now=BASE_TIME)
    assert result is not None
    assert result.rate_per_second == result.burn_rate == 0
    assert result.risk == 1 and result.risk_level == "critical"
    assert result.seconds_until_exhaustion is None
    assert result.projected_exhaustion_at is None


def test_history_signature_content_hash_tracks_row_content() -> None:
    """The compact signature must be stable for identical content and change
    for any value-bearing field, including ``None`` variants (id/reset_at)."""
    from app.modules.usage.depletion_service import _history_signature_from_rows

    reset_epoch = int((BASE_TIME + timedelta(minutes=30)).timestamp())
    rows = [
        _entry(10.0, BASE_TIME, reset_at=reset_epoch, window_minutes=60),
        _entry(20.0, BASE_TIME + timedelta(minutes=1), reset_at=reset_epoch, window_minutes=60),
        _entry(30.0, BASE_TIME + timedelta(minutes=2), reset_at=reset_epoch, window_minutes=60),
    ]
    baseline = _history_signature_from_rows(rows)
    assert _history_signature_from_rows(list(rows)) == baseline
    assert isinstance(baseline.content_digest, int)

    middle = rows[1]
    variants = [
        [rows[0], _entry(25.0, middle.recorded_at, reset_at=reset_epoch, window_minutes=60), rows[2]],
        [rows[0], _entry(20.0, middle.recorded_at, reset_at=None, window_minutes=60), rows[2]],
        [rows[0], _entry(20.0, middle.recorded_at, reset_at=reset_epoch, window_minutes=None), rows[2]],
        [
            rows[0],
            _entry(20.0, middle.recorded_at + timedelta(seconds=1), reset_at=reset_epoch, window_minutes=60),
            rows[2],
        ],
    ]
    for variant in variants:
        changed = _history_signature_from_rows(variant)
        assert changed.row_count == baseline.row_count
        assert changed.first == baseline.first
        assert changed.latest == baseline.latest
        assert changed.content_digest != baseline.content_digest
