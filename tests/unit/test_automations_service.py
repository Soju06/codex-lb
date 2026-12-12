from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.auth.refresh import RefreshError
from app.db.models import Account, AccountStatus
from app.modules.accounts.repository import AccountsRepository
from app.modules.automations.repository import (
    AutomationJobRecord,
    AutomationRunRecord,
    AutomationsRepository,
    run_claim_timeout_seconds,
)
from app.modules.automations.service import (
    AutomationsService,
    AutomationValidationError,
    _automation_compact_request_timeout_seconds,
    _AutomationRunCycleSummary,
    _is_reclaimable_running_claim,
    _normalize_chatgpt_model,
    _normalize_reasoning_effort,
    _pick_dispatch_offsets_seconds,
    _resolve_effective_status,
    _scheduled_slot_key,
    compute_latest_due_slot_utc,
    compute_next_run_utc,
    normalize_schedule_days,
    normalize_schedule_time,
    parse_schedule_time_hhmm,
    validate_timezone,
)
from app.modules.request_logs.repository import RequestLogsRepository

pytestmark = pytest.mark.unit


def test_parse_schedule_time_hhmm_accepts_valid_value() -> None:
    assert parse_schedule_time_hhmm("05:00") == (5, 0)
    assert parse_schedule_time_hhmm("23:59") == (23, 59)


def test_parse_schedule_time_hhmm_rejects_invalid_value() -> None:
    with pytest.raises(AutomationValidationError):
        parse_schedule_time_hhmm("5:00")
    with pytest.raises(AutomationValidationError):
        parse_schedule_time_hhmm("24:01")
    with pytest.raises(AutomationValidationError):
        parse_schedule_time_hhmm("aa:bb")


def test_normalize_schedule_time_zero_pads_valid_values() -> None:
    assert normalize_schedule_time("05:00") == "05:00"
    assert normalize_schedule_time(" 23:09 ") == "23:09"


def test_compute_next_run_utc_respects_timezone_and_dst() -> None:
    # Before spring DST transition day in Europe/Warsaw.
    before_dst_now = datetime(2026, 3, 28, 3, 30)
    before_dst_next = compute_next_run_utc(
        before_dst_now,
        schedule_time="05:00",
        timezone_name="Europe/Warsaw",
        schedule_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    )
    assert before_dst_next == datetime(2026, 3, 28, 4, 0)

    # After DST jump, 05:00 local equals 03:00 UTC.
    after_dst_now = datetime(2026, 3, 29, 3, 30)
    after_dst_next = compute_next_run_utc(
        after_dst_now,
        schedule_time="05:00",
        timezone_name="Europe/Warsaw",
        schedule_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    )
    assert after_dst_next == datetime(2026, 3, 30, 3, 0)


def test_compute_latest_due_slot_utc_returns_most_recent_slot() -> None:
    now_utc = datetime(2026, 3, 29, 3, 30)
    latest_due = compute_latest_due_slot_utc(
        now_utc,
        schedule_time="05:00",
        timezone_name="Europe/Warsaw",
        schedule_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    )
    assert latest_due == datetime(2026, 3, 29, 3, 0)


def test_compute_next_run_utc_respects_selected_weekdays() -> None:
    now_utc = datetime(2026, 4, 14, 10, 0)  # Tuesday
    next_run = compute_next_run_utc(
        now_utc,
        schedule_time="09:00",
        timezone_name="UTC",
        schedule_days=["mon", "wed"],
    )
    assert next_run == datetime(2026, 4, 15, 9, 0)  # Wednesday


def test_compute_latest_due_slot_utc_respects_selected_weekdays() -> None:
    now_utc = datetime(2026, 4, 14, 10, 0)  # Tuesday
    latest_due = compute_latest_due_slot_utc(
        now_utc,
        schedule_time="09:00",
        timezone_name="UTC",
        schedule_days=["mon", "wed"],
    )
    assert latest_due == datetime(2026, 4, 13, 9, 0)  # Monday


def test_normalize_schedule_days_rejects_invalid_entries() -> None:
    with pytest.raises(AutomationValidationError):
        normalize_schedule_days(["mon", "invalid-day"])


def test_validate_timezone_accepts_server_default() -> None:
    assert validate_timezone("server_default") == "server_default"
    assert validate_timezone("Server default") == "server_default"
    assert validate_timezone("default") == "server_default"


def test_normalize_reasoning_effort_rejects_models_with_no_supported_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeRegistry:
        @staticmethod
        def get_models_with_fallback() -> dict[str, object]:
            return {
                "gpt-4o-mini": type(
                    "_Model",
                    (),
                    {"supported_reasoning_levels": tuple()},
                )()
            }

    monkeypatch.setattr("app.modules.automations.service.get_model_registry", lambda: _FakeRegistry())

    with pytest.raises(AutomationValidationError, match="not supported"):
        _normalize_reasoning_effort("low", model_slug="gpt-4o-mini")


def test_normalize_chatgpt_model_accepts_registry_model(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeRegistry:
        @staticmethod
        def get_models_with_fallback() -> dict[str, object]:
            return {"gpt-5.3-codex": object()}

    monkeypatch.setattr("app.modules.automations.service.get_model_registry", lambda: _FakeRegistry())

    assert _normalize_chatgpt_model(" gpt-5.3-codex ") == "gpt-5.3-codex"


def test_normalize_chatgpt_model_rejects_source_only_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeRegistry:
        @staticmethod
        def get_models_with_fallback() -> dict[str, object]:
            return {"gpt-5.3-codex": object()}

    monkeypatch.setattr("app.modules.automations.service.get_model_registry", lambda: _FakeRegistry())

    with pytest.raises(AutomationValidationError, match="not available for ChatGPT account routing") as exc_info:
        _normalize_chatgpt_model("openai-compatible/custom-model")
    assert exc_info.value.code == "invalid_model"


def test_compute_next_run_utc_accepts_server_default_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    now_utc = datetime(2026, 4, 14, 10, 0)
    next_run = compute_next_run_utc(
        now_utc,
        schedule_time="11:00",
        timezone_name="server_default",
        schedule_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    )
    assert next_run == datetime(2026, 4, 14, 11, 0)


def test_resolve_effective_status_stays_running_when_accounts_are_still_running() -> None:
    now_utc = datetime(2026, 4, 19, 2, 45, 0)
    status = _resolve_effective_status(
        pending_accounts=2,
        completed_accounts=0,
        success_count=0,
        failed_count=0,
        partial_count=0,
        running_count=2,
        fallback_status="running",
        now_utc=now_utc,
        window_end_utc=now_utc - timedelta(seconds=1),
    )
    assert status == "running"


def test_scheduled_slot_key_depends_on_due_slot_and_account_only() -> None:
    due_slot = datetime(2026, 4, 19, 3, 0, 0)
    account_id = "acc-1"
    first = _scheduled_slot_key("job-1", account_id=account_id, due_slot=due_slot)
    second = _scheduled_slot_key("job-1", account_id=account_id, due_slot=due_slot)
    different_slot = _scheduled_slot_key("job-1", account_id=account_id, due_slot=due_slot + timedelta(days=1))
    assert first == second
    assert first != different_slot


def test_is_account_eligible_for_automation_allows_reauth_required() -> None:
    account = Account(
        id="acct-reauth",
        email="reauth@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=datetime(2026, 4, 19, 3, 0, 0),
        status=AccountStatus.REAUTH_REQUIRED,
    )
    assert (
        AutomationsService._is_account_eligible_for_automation(
            account,
            include_paused_accounts=False,
        )
        is True
    )


def test_pick_dispatch_offsets_seconds_always_includes_zero_anchor() -> None:
    offsets = _pick_dispatch_offsets_seconds(
        job_id="job-1",
        due_slot=datetime(2026, 4, 19, 3, 0, 0),
        account_count=4,
        threshold_minutes=5,
    )
    assert len(offsets) == 4
    assert 0 in offsets
    assert len(set(offsets)) == 4


def test_to_run_data_falls_back_to_run_finished_at_when_cycle_summary_finished_at_is_null() -> None:
    run_started_at = datetime(2026, 6, 1, 10, 0, 0)
    run_finished_at = datetime(2026, 6, 1, 10, 0, 30)
    run = AutomationRunRecord(
        id="run-id",
        job_id="job-id",
        job_name="job",
        model="gpt-5.3-codex",
        reasoning_effort=None,
        prompt="ping",
        trigger="scheduled",
        status="success",
        slot_key="slot",
        cycle_key="cycle",
        cycle_expected_accounts=1,
        cycle_window_end=run_started_at,
        scheduled_for=run_started_at,
        started_at=run_started_at,
        finished_at=run_finished_at,
        account_id="account-id",
        error_code=None,
        error_message=None,
        attempt_count=1,
        claim_budget_seconds=None,
    )
    summary = _AutomationRunCycleSummary(
        cycle_key="cycle",
        cycle_started_at=run_started_at,
        cycle_finished_at=None,
        effective_status="success",
        total_accounts=1,
        completed_accounts=1,
        pending_accounts=0,
        error_code=None,
        error_message=None,
        accounts=[],
    )

    run_data = AutomationsService._to_run_data(run, summary=summary, apply_cycle_terminal_overrides=True)

    assert run_data.finished_at == run_finished_at


def _running_run(
    *, started_at: datetime, scheduled_for: datetime, claim_budget_seconds: float | None
) -> AutomationRunRecord:
    return AutomationRunRecord(
        id="run-id",
        job_id="job-id",
        job_name="job",
        model="gpt-5.3-codex",
        reasoning_effort=None,
        prompt="ping",
        trigger="scheduled",
        status="running",
        slot_key="slot",
        cycle_key="cycle",
        cycle_expected_accounts=1,
        cycle_window_end=scheduled_for,
        scheduled_for=scheduled_for,
        started_at=started_at,
        finished_at=None,
        account_id="account-id",
        error_code=None,
        error_message=None,
        attempt_count=1,
        claim_budget_seconds=claim_budget_seconds,
    )


def test_run_claim_timeout_seconds_uses_pinned_budget_and_falls_back_for_legacy_rows() -> None:
    # Lowered dashboard budget: the pinned window stands.
    assert run_claim_timeout_seconds(600.0, fallback_budget_seconds=60.0) == 630.0
    # No pin: the current budget alone.
    assert run_claim_timeout_seconds(None, fallback_budget_seconds=60.0) == 90.0
    # Raised dashboard budget: the window widens to cover an attempt started by
    # a pre-pin writer under the current budget (rolling deploy).
    assert run_claim_timeout_seconds(0.5, fallback_budget_seconds=600.0) == 630.0
    assert run_claim_timeout_seconds(0.5, fallback_budget_seconds=0.0) == 30.5


def test_compact_request_timeout_uses_budget_pinned_at_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.modules.automations.service.effective_compact_request_budget_seconds",
        lambda: 60.0,
    )
    scheduled_for = datetime(2026, 9, 9, 1, 0, 0)
    pinned = _running_run(started_at=scheduled_for, scheduled_for=scheduled_for, claim_budget_seconds=600.0)
    legacy = _running_run(started_at=scheduled_for, scheduled_for=scheduled_for, claim_budget_seconds=None)

    assert _automation_compact_request_timeout_seconds(pinned) == 600.0
    assert _automation_compact_request_timeout_seconds(legacy) == 60.0


def test_is_reclaimable_running_claim_judges_each_run_by_its_own_pinned_window() -> None:
    scheduled_for = datetime(2026, 9, 9, 1, 0, 0)
    started_at = scheduled_for + timedelta(seconds=1)
    now_utc = started_at + timedelta(seconds=200)
    pinned = _running_run(started_at=started_at, scheduled_for=scheduled_for, claim_budget_seconds=600.0)
    legacy = _running_run(started_at=started_at, scheduled_for=scheduled_for, claim_budget_seconds=None)
    placeholder = _running_run(started_at=scheduled_for, scheduled_for=scheduled_for, claim_budget_seconds=600.0)

    # The dashboard budget dropped to 60 s: only rows without a pinned budget follow it.
    assert not _is_reclaimable_running_claim(pinned, now_utc=now_utc, fallback_budget_seconds=60.0)
    assert _is_reclaimable_running_claim(legacy, now_utc=now_utc, fallback_budget_seconds=60.0)
    assert _is_reclaimable_running_claim(placeholder, now_utc=now_utc, fallback_budget_seconds=60.0)
    assert _is_reclaimable_running_claim(
        pinned,
        now_utc=started_at + timedelta(seconds=631),
        fallback_budget_seconds=60.0,
    )
    # The dashboard budget was raised to 600 s after a 60 s pin: a legacy
    # writer may be executing this row under 600 s, so it is not reclaimable
    # at +200 s and the pin alone does not shorten the window.
    stale_pin = _running_run(started_at=started_at, scheduled_for=scheduled_for, claim_budget_seconds=60.0)
    assert not _is_reclaimable_running_claim(stale_pin, now_utc=now_utc, fallback_budget_seconds=600.0)
    assert _is_reclaimable_running_claim(
        stale_pin,
        now_utc=started_at + timedelta(seconds=631),
        fallback_budget_seconds=600.0,
    )


class _FakeAutomationsRepo:
    def __init__(self, run: AutomationRunRecord) -> None:
        self.run = run
        self.completed: dict[str, Any] | None = None

    async def complete_run(
        self,
        run_id: str,
        *,
        status: str,
        finished_at: datetime,
        account_id: str | None,
        error_code: str | None,
        error_message: str | None,
        attempt_count: int,
    ) -> AutomationRunRecord:
        assert run_id == self.run.id
        self.completed = {
            "status": status,
            "finished_at": finished_at,
            "account_id": account_id,
            "error_code": error_code,
            "error_message": error_message,
            "attempt_count": attempt_count,
        }
        return replace(
            self.run,
            status=status,
            finished_at=finished_at,
            account_id=account_id,
            error_code=error_code,
            error_message=error_message,
            attempt_count=attempt_count,
        )


class _FakeAccountsRepo:
    def __init__(self, accounts: dict[str, Account]) -> None:
        self._accounts = accounts

    async def get_by_id(self, account_id: str) -> Account | None:
        return self._accounts.get(account_id)


class _FakeRequestLogsRepo:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    async def add_log(self, **kwargs: Any) -> None:
        self.entries.append(kwargs)


def _setup_execute_claimed_run_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_ids: list[str] | None = None,
    claim_budget_seconds: float = 1.0,
) -> tuple[AutomationsService, AutomationJobRecord, AutomationRunRecord, _FakeRequestLogsRepo, list[float]]:
    now = datetime(2026, 9, 10, 1, 0, 0)
    ids = account_ids or ["acct-1", "acct-2"]
    accounts = {
        account_id: Account(
            id=account_id,
            email=f"{account_id}@example.com",
            plan_type="plus",
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=now,
            status=AccountStatus.ACTIVE,
        )
        for account_id in ids
    }
    job = AutomationJobRecord(
        id="job-1",
        name="Test automation",
        enabled=False,
        schedule_type="daily",
        schedule_time="05:00",
        schedule_timezone="UTC",
        schedule_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
        schedule_threshold_minutes=0,
        include_paused_accounts=False,
        account_scope_all=False,
        model="gpt-5.3-codex",
        reasoning_effort=None,
        prompt="ping",
        account_ids=ids,
        created_at=now,
        updated_at=now,
    )
    run = AutomationRunRecord(
        id="run-1",
        job_id=job.id,
        job_name=job.name,
        model=job.model,
        reasoning_effort=None,
        prompt=job.prompt,
        trigger="manual",
        status="running",
        slot_key="",
        cycle_key="",
        cycle_expected_accounts=None,
        cycle_window_end=None,
        scheduled_for=now,
        started_at=now,
        finished_at=None,
        account_id=None,
        error_code=None,
        error_message=None,
        attempt_count=0,
        claim_budget_seconds=claim_budget_seconds,
    )
    clock_state = [0.0]
    monkeypatch.setattr("app.modules.automations.service.time", SimpleNamespace(monotonic=lambda: clock_state[0]))

    async def _fake_settings_get() -> None:
        return None

    monkeypatch.setattr(
        "app.modules.automations.service.get_settings_cache",
        lambda: SimpleNamespace(get=_fake_settings_get),
    )
    monkeypatch.setattr("app.modules.automations.service.bind_resilience_toggles", lambda _settings: None)

    automations_repo = _FakeAutomationsRepo(run)
    accounts_repo = _FakeAccountsRepo(accounts)
    request_logs_repo = _FakeRequestLogsRepo()
    service = AutomationsService(
        cast(AutomationsRepository, automations_repo),
        cast(AccountsRepository, accounts_repo),
        cast(RequestLogsRepository, request_logs_repo),
    )
    service._encryptor = cast(Any, SimpleNamespace(decrypt=lambda _value: "decrypted-token"))
    return service, job, run, request_logs_repo, clock_state


@pytest.mark.asyncio
@pytest.mark.parametrize("error_code", ["invalid_grant", "authentication_error"])
async def test_execute_claimed_run_predispatch_refresh_error_past_deadline_expires_claim(
    monkeypatch: pytest.MonkeyPatch,
    error_code: str,
) -> None:
    service, job, run, request_logs_repo, clock_state = _setup_execute_claimed_run_harness(monkeypatch)
    ensure_fresh_calls: list[str] = []
    dispatched = False

    async def _slow_failing_ensure_fresh(account: Account) -> Account:
        ensure_fresh_calls.append(account.id)
        clock_state[0] += 1.25
        raise RefreshError(error_code, "refresh failed", error_code == "invalid_grant")

    async def _record_compact(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal dispatched
        dispatched = True
        return SimpleNamespace()

    service._auth_manager = cast(Any, SimpleNamespace(ensure_fresh=_slow_failing_ensure_fresh))
    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", _record_compact)

    result = await service._execute_claimed_run(job, run, clock=(run.started_at, 0.0))

    assert result.status == "failed"
    assert result.error_code == "automation_claim_expired"
    assert result.error_message == "Automation claim budget expired before dispatch"
    assert result.attempt_count == 1
    assert ensure_fresh_calls == ["acct-1"]
    assert not dispatched
    assert request_logs_repo.entries == []


@pytest.mark.asyncio
async def test_execute_claimed_run_predispatch_generic_exception_past_deadline_expires_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, job, run, request_logs_repo, clock_state = _setup_execute_claimed_run_harness(monkeypatch)
    ensure_fresh_calls: list[str] = []
    dispatched = False

    async def _ok_ensure_fresh(account: Account) -> Account:
        ensure_fresh_calls.append(account.id)
        return account

    async def _slow_failing_route(*_args: Any, **_kwargs: Any) -> None:
        clock_state[0] += 1.25
        raise RuntimeError("route resolution timed out")

    async def _record_compact(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal dispatched
        dispatched = True
        return SimpleNamespace()

    service._auth_manager = cast(Any, SimpleNamespace(ensure_fresh=_ok_ensure_fresh))
    monkeypatch.setattr("app.modules.automations.service._resolve_upstream_route_for_account", _slow_failing_route)
    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", _record_compact)

    result = await service._execute_claimed_run(job, run, clock=(run.started_at, 0.0))

    assert result.status == "failed"
    assert result.error_code == "automation_claim_expired"
    assert result.error_message == "Automation claim budget expired before dispatch"
    assert result.attempt_count == 1
    assert ensure_fresh_calls == ["acct-1"]
    assert not dispatched
    assert request_logs_repo.entries == []


@pytest.mark.asyncio
async def test_execute_claimed_run_within_budget_preserves_setup_error_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, job, run, request_logs_repo, clock_state = _setup_execute_claimed_run_harness(
        monkeypatch, account_ids=["acct-1"]
    )

    async def _fast_failing_ensure_fresh(_account: Account) -> Account:
        clock_state[0] += 0.1
        raise RefreshError("invalid_grant", "refresh rejected", True)

    service._auth_manager = cast(Any, SimpleNamespace(ensure_fresh=_fast_failing_ensure_fresh))
    refresh_result = await service._execute_claimed_run(job, run, clock=(run.started_at, 0.0))

    assert refresh_result.status == "failed"
    assert refresh_result.error_code == "invalid_grant"
    assert refresh_result.error_message == "refresh rejected"
    assert request_logs_repo.entries == []

    clock_state[0] = 0.0

    async def _ok_ensure_fresh(account: Account) -> Account:
        return account

    async def _fast_failing_route(*_args: Any, **_kwargs: Any) -> None:
        clock_state[0] += 0.1
        raise RuntimeError("proxy route lookup failed")

    service._auth_manager = cast(Any, SimpleNamespace(ensure_fresh=_ok_ensure_fresh))
    monkeypatch.setattr("app.modules.automations.service._resolve_upstream_route_for_account", _fast_failing_route)
    generic_result = await service._execute_claimed_run(job, run, clock=(run.started_at, 0.0))

    assert generic_result.status == "failed"
    assert generic_result.error_code == "automation_ping_failed"
    assert generic_result.error_message == "proxy route lookup failed"
    assert request_logs_repo.entries == []


@pytest.mark.asyncio
async def test_execute_claimed_run_post_dispatch_errors_preserve_existing_codes_past_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, job, run, request_logs_repo, clock_state = _setup_execute_claimed_run_harness(monkeypatch)

    async def _ok_ensure_fresh(account: Account) -> Account:
        return account

    async def _ok_route(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _post_dispatch_timeout(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        clock_state[0] += 1.25
        raise TimeoutError()

    service._auth_manager = cast(Any, SimpleNamespace(ensure_fresh=_ok_ensure_fresh))
    monkeypatch.setattr("app.modules.automations.service._resolve_upstream_route_for_account", _ok_route)
    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", _post_dispatch_timeout)

    timeout_result = await service._execute_claimed_run(job, run, clock=(run.started_at, 0.0))

    assert timeout_result.status == "failed"
    assert timeout_result.error_code == "automation_ping_failed"
    assert timeout_result.error_message == "Automation ping failed"
    assert len(request_logs_repo.entries) == 1
    assert request_logs_repo.entries[0]["error_code"] == "automation_ping_failed"

    clock_state[0] = 0.0
    request_logs_repo.entries.clear()

    async def _post_dispatch_refresh_error(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        clock_state[0] += 1.25
        raise RefreshError("token_rejected", "post-dispatch auth error", False)

    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", _post_dispatch_refresh_error)

    refresh_result = await service._execute_claimed_run(job, run, clock=(run.started_at, 0.0))

    assert refresh_result.status == "failed"
    assert refresh_result.error_code == "token_rejected"
    assert refresh_result.error_message == "post-dispatch auth error"
    assert request_logs_repo.entries == []
