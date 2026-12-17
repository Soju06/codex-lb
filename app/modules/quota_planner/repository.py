from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from typing import cast as typing_cast

from sqlalchemy import (
    ColumnElement,
    Integer,
    and_,
    cast,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.time import to_utc_naive, utcnow
from app.db.dialect_sql import cursor_rowcount, epoch_seconds, is_mysql
from app.db.models import (
    Account,
    QuotaPlannerDecision,
    QuotaPlannerSettings,
    QuotaWindowObservation,
    RequestDemandQuarterRollup,
    RequestLog,
)
from app.db.session import sqlite_writer_section
from app.modules.accounts.usage_time_rollup import QUARTER_SLOT_SECONDS, from_dimension
from app.modules.accounts.usage_time_rollup_read import (
    DemandSlotUnitsRow,
    RawWindow,
    demand_units_sql_expr,
    raw_windows_clause,
    read_demand_slot_units_window,
    read_demand_window,
)
from app.modules.quota_planner.logic import PlannerSettings, encode_working_days, parse_working_days

_SETTINGS_ID = 1


def _to_db_naive_utc(value: datetime | None) -> datetime | None:
    """Normalize a decision datetime for the timezone-naive DB columns.

    ``QuotaPlannerDecision.scheduled_at`` / ``executed_at`` are timezone-naive
    ``DateTime`` columns. Persisting timezone-aware instants into them fails on
    Postgres/asyncpg ("can't subtract offset-naive and offset-aware datetimes").
    Aware values are converted to UTC and stripped of ``tzinfo`` so the absolute
    instant is preserved; naive values are returned unchanged.
    """

    if value is None:
        return None
    return to_utc_naive(value)


@dataclass(frozen=True, slots=True)
class DemandBin:
    """One demand slot's aggregate at the full legacy grain. Folded history
    (served from the quarter rollup) and the un-folded raw tail carry the
    same dimensions: the grain is load-bearing even though ``DemandBinLike``
    never reads most fields, because ``_bin_demand_units`` applies ``max()``
    per bin before summing."""

    slot_epoch: int
    account_id: str | None
    api_key_id: str | None
    model: str
    reasoning_effort: str | None
    request_kind: str
    status: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost_usd: float
    request_count: int


_WARMUP_BUDGET_LOCK_KEY = "quota_planner:warmup_budget"
WARMUP_EXECUTION_CLAIM_TTL_SECONDS = 300.0
_SQLITE_NOW = "(strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')"


def _db_now_expr(dialect_name: str) -> ColumnElement[datetime]:
    if dialect_name == "postgresql":
        return typing_cast(ColumnElement[datetime], func.clock_timestamp())
    if is_mysql(dialect_name):
        # MySQL evaluates NOW(6) per statement, the same execution-time clock
        # the PostgreSQL and SQLite forms use.
        return typing_cast(ColumnElement[datetime], literal_column("NOW(6)"))
    return typing_cast(ColumnElement[datetime], literal_column(_SQLITE_NOW))


def _db_now_plus_seconds_expr(dialect_name: str, *, ttl_seconds: float) -> ColumnElement[datetime]:
    ttl_seconds = max(1.0, float(ttl_seconds))
    if dialect_name == "postgresql":
        return typing_cast(
            ColumnElement[datetime],
            literal_column(f"(clock_timestamp() + make_interval(secs => {ttl_seconds:.3f}))"),
        )
    if is_mysql(dialect_name):
        ttl_us = max(1, int(round(ttl_seconds * 1_000_000)))
        return typing_cast(
            ColumnElement[datetime],
            literal_column(f"(NOW(6) + INTERVAL {ttl_us} MICROSECOND)"),
        )
    return typing_cast(
        ColumnElement[datetime],
        literal_column(f"(strftime('%Y-%m-%d %H:%M:%f', 'now', '+{ttl_seconds:.3f} seconds') || '000')"),
    )


def _expired_warmup_claim_clause(*, dialect_name: str) -> ColumnElement[bool]:
    now = _db_now_expr(dialect_name)
    return and_(
        QuotaPlannerDecision.lease_expires_at.is_not(None),
        QuotaPlannerDecision.lease_expires_at <= now,
    )


def warmup_claim_is_expired(decision: QuotaPlannerDecision, *, now: datetime | None = None) -> bool:
    if decision.status != "executing" or decision.action != "warmup" or decision.lease_expires_at is None:
        return False
    current = to_utc_naive(now or utcnow())
    return to_utc_naive(decision.lease_expires_at) <= current


def _active_warmup_budget_clause(since: datetime, *, dialect_name: str) -> ColumnElement[bool]:
    """Filter warmup decisions consuming the daily count budget since ``since``.

    ``executed`` decisions count by ``executed_at`` (completion time).
    In-flight ``executing`` decisions count by the claim timestamp that
    ``claim_warmup_decision`` stamps into ``executed_at`` at the
    planned -> executing transition — not by ``created_at``, because the
    scheduler persists future-scheduled decisions whose ``created_at`` can
    precede the daily boundary; a decision planned before midnight but claimed
    after midnight must consume the claim day's budget. Executing rows without
    a claim timestamp (claimed by a version that predates claim stamping) fall
    back to ``created_at``.
    """
    return and_(
        QuotaPlannerDecision.action == "warmup",
        or_(
            and_(
                QuotaPlannerDecision.status == "executed",
                QuotaPlannerDecision.executed_at >= since,
            ),
            and_(
                QuotaPlannerDecision.status == "executing",
                or_(
                    QuotaPlannerDecision.lease_expires_at.is_(None),
                    QuotaPlannerDecision.lease_expires_at > _db_now_expr(dialect_name),
                ),
                or_(
                    QuotaPlannerDecision.executed_at >= since,
                    and_(
                        QuotaPlannerDecision.executed_at.is_(None),
                        QuotaPlannerDecision.created_at >= since,
                    ),
                ),
            ),
        ),
    )


class QuotaPlannerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _dialect_name(self) -> str:
        bind = self._session.get_bind()
        return bind.dialect.name if bind else "sqlite"

    async def get_settings(self) -> PlannerSettings:
        row = await self._session.get(QuotaPlannerSettings, _SETTINGS_ID)
        if row is None:
            return PlannerSettings()
        return _settings_from_row(row)

    async def upsert_settings(self, settings: PlannerSettings) -> PlannerSettings:
        row = await self._session.get(QuotaPlannerSettings, _SETTINGS_ID)
        if row is None:
            row = QuotaPlannerSettings(id=_SETTINGS_ID)
            self._session.add(row)
        row.mode = settings.mode
        row.timezone = settings.timezone
        row.working_days_json = encode_working_days(settings.working_days)
        row.working_hours_start = settings.working_hours_start
        row.working_hours_end = settings.working_hours_end
        row.prewarm_enabled = settings.prewarm_enabled
        row.prewarm_lead_minutes = settings.prewarm_lead_minutes
        row.max_warmups_per_day = settings.max_warmups_per_day
        row.max_warmup_credits_per_day = settings.max_warmup_credits_per_day
        row.min_expected_gain = settings.min_expected_gain
        row.forecast_quantile = settings.forecast_quantile
        row.allow_synthetic_traffic = settings.allow_synthetic_traffic
        row.warmup_model_preference = settings.warmup_model_preference
        row.dry_run = settings.dry_run
        async with sqlite_writer_section():
            await self._session.commit()
            await self._session.refresh(row)
        return _settings_from_row(row)

    async def list_accounts(self) -> list[Account]:
        result = await self._session.execute(select(Account))
        return list(result.scalars().all())

    async def log_decision(
        self,
        *,
        mode: str,
        action: str,
        idempotency_key: str,
        account_id: str | None = None,
        scheduled_at: datetime | None = None,
        score: float = 0.0,
        reason: str | None = None,
        forecast_snapshot_hash: str | None = None,
        state_before_json: str | None = None,
        state_after_json: str | None = None,
        status: str = "planned",
        executed_at: datetime | None = None,
    ) -> QuotaPlannerDecision:
        values = {
            "mode": mode,
            "action": action,
            "account_id": account_id,
            "scheduled_at": _to_db_naive_utc(scheduled_at),
            "executed_at": _to_db_naive_utc(executed_at),
            "score": score,
            "reason": reason,
            "forecast_snapshot_hash": forecast_snapshot_hash,
            "state_before_json": state_before_json,
            "state_after_json": state_after_json,
            "status": status,
            "idempotency_key": idempotency_key,
        }
        # Idempotency-key upsert: concurrent writers (e.g. overlapping planner
        # leaders during a leadership handover) converge on the surviving row
        # instead of raising IntegrityError and aborting the planning tick.
        dialect = self._dialect_name()
        async with sqlite_writer_section():
            if is_mysql(dialect):
                # MySQL has neither ON CONFLICT DO NOTHING nor RETURNING: a
                # plain INSERT whose duplicate-key error means another writer
                # already owns the idempotency key, and the driver-reported
                # primary key identifies our row when the insert did win.
                try:
                    insert_result = await self._session.execute(mysql.insert(QuotaPlannerDecision).values(**values))
                except IntegrityError:
                    await self._session.rollback()
                    inserted_id = None
                else:
                    primary_key = typing_cast(Any, insert_result).inserted_primary_key
                    inserted_id = primary_key[0] if primary_key else None
                    await self._session.commit()
            else:
                insert_stmt = (
                    postgresql.insert(QuotaPlannerDecision)
                    if dialect == "postgresql"
                    else sqlite.insert(QuotaPlannerDecision)
                ).values(**values)
                stmt = insert_stmt.on_conflict_do_nothing(index_elements=["idempotency_key"]).returning(
                    QuotaPlannerDecision.id
                )
                inserted_id = await self._session.scalar(stmt)
                await self._session.commit()
        if inserted_id is not None:
            row = await self._session.get(QuotaPlannerDecision, inserted_id)
            if row is not None:
                return row
        surviving = await self._session.scalar(
            select(QuotaPlannerDecision).where(QuotaPlannerDecision.idempotency_key == idempotency_key)
        )
        if surviving is None:
            raise RuntimeError(f"Quota planner decision vanished for idempotency key {idempotency_key!r}")
        return surviving

    async def recent_decisions(self, limit: int = 50) -> list[QuotaPlannerDecision]:
        stmt = select(QuotaPlannerDecision).order_by(QuotaPlannerDecision.created_at.desc()).limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def get_decision(self, decision_id: str) -> QuotaPlannerDecision | None:
        return await self._session.get(QuotaPlannerDecision, decision_id)

    async def get_decision_fresh(self, decision_id: str) -> QuotaPlannerDecision | None:
        """Re-read a decision bypassing the identity map (fresh DB state)."""
        return await self._session.get(QuotaPlannerDecision, decision_id, populate_existing=True)

    async def claim_warmup_decision(
        self,
        decision_id: str,
        *,
        since: datetime,
        max_warmups: int,
        max_credits: float,
        claim_ttl_seconds: float = WARMUP_EXECUTION_CLAIM_TTL_SECONDS,
    ) -> QuotaPlannerDecision | None:
        """Atomically claim a planned warmup decision within the daily budgets.

        The planned -> executing transition is the single authoritative budget
        enforcement point: one conditional UPDATE whose WHERE clause embeds both
        daily guards. The count budget includes in-flight ``executing`` decisions
        in addition to ``executed`` ones so a probe reserves budget the moment it
        is claimed. The claim stamps its own timestamp into ``executed_at``
        (overwritten with the completion time when the probe finishes), and
        executing rows count against the day they were claimed: a decision the
        scheduler planned before midnight but that is claimed after midnight
        consumes the new day's budget even though its ``created_at`` is
        yesterday.

        PostgreSQL serializes concurrent claims with ``pg_advisory_xact_lock`` on
        a fixed warmup-budget key (released at commit); under READ COMMITTED two
        concurrent UPDATEs on different decision rows would otherwise each
        evaluate the count subquery against their own snapshot and could both
        pass. SQLite needs no lock: the whole UPDATE (subqueries included)
        executes atomically under SQLite's database-level single-writer lock,
        safe across processes sharing one file.

        Returns the claimed decision, or ``None`` when the claim was refused
        (already claimed elsewhere, or a budget guard failed).
        """
        since = to_utc_naive(since)
        dialect_name = self._dialect_name()
        if is_mysql(dialect_name):
            # MySQL refuses a subquery that reads the UPDATE target table
            # (error 1093, "You can't specify target table ... for update in
            # FROM clause"). Wrapping the count in an aggregate derived table
            # forces materialisation, so the outer UPDATE reads the budget from
            # a derived table instead of the target table directly.
            budget = (
                select(func.count(QuotaPlannerDecision.id).label("active_warmups"))
                .where(_active_warmup_budget_clause(since, dialect_name=dialect_name))
                .subquery()
            )
            active_warmups = select(budget.c.active_warmups).scalar_subquery()
        else:
            active_warmups = (
                select(func.count(QuotaPlannerDecision.id))
                .where(_active_warmup_budget_clause(since, dialect_name=dialect_name))
                .scalar_subquery()
            )
        warmup_cost = (
            select(func.coalesce(func.sum(RequestLog.cost_usd), 0.0))
            .where(
                and_(
                    RequestLog.request_kind == "warmup",
                    RequestLog.requested_at >= since,
                    RequestLog.deleted_at.is_(None),
                )
            )
            .scalar_subquery()
        )
        claim_now = _db_now_expr(dialect_name)
        claim_expires_at = _db_now_plus_seconds_expr(dialect_name, ttl_seconds=claim_ttl_seconds)
        stmt = (
            update(QuotaPlannerDecision)
            .where(
                QuotaPlannerDecision.id == decision_id,
                QuotaPlannerDecision.action == "warmup",
                or_(
                    QuotaPlannerDecision.status == "planned",
                    and_(
                        QuotaPlannerDecision.status == "executing",
                        _expired_warmup_claim_clause(dialect_name=dialect_name),
                    ),
                ),
                active_warmups < max_warmups,
                warmup_cost < max_credits,
            )
            .values(
                status="executing",
                reason="warmup_executing",
                executed_at=claim_now,
                lease_expires_at=claim_expires_at,
            )
        )
        async with sqlite_writer_section():
            # Issue the claim at the start of a fresh transaction so its
            # statement snapshot (and, on PostgreSQL, the advisory lock scope)
            # is not tied to earlier reads on this session.
            await self._session.commit()
            if dialect_name == "postgresql":
                await self._session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": _WARMUP_BUDGET_LOCK_KEY},
                )
            elif is_mysql(dialect_name):
                # MySQL has no transaction-scoped advisory lock; a fixed
                # sentinel row (created on demand) gives the same serialization
                # — the no-op upsert takes an exclusive row lock that is held
                # until this transaction commits.
                await self._session.execute(
                    text(
                        "INSERT INTO runtime_sentinels (name, value) "
                        "VALUES ('warmup_budget_lock', '') "
                        "ON DUPLICATE KEY UPDATE value = value"
                    )
                )
            result = await self._session.execute(stmt)
            await self._session.commit()
        # rowcount is the dialect-neutral verdict (MySQL has no RETURNING); the
        # claim pins the decision id, which is the id to read back.
        if cursor_rowcount(result) == 0:
            return None
        return await self._session.get(QuotaPlannerDecision, decision_id, populate_existing=True)

    async def list_expired_warmup_claims(self, *, limit: int = 100) -> list[QuotaPlannerDecision]:
        dialect_name = self._dialect_name()
        stmt = (
            select(QuotaPlannerDecision)
            .where(
                QuotaPlannerDecision.action == "warmup",
                QuotaPlannerDecision.status == "executing",
                _expired_warmup_claim_clause(dialect_name=dialect_name),
            )
            .order_by(QuotaPlannerDecision.lease_expires_at.asc(), QuotaPlannerDecision.created_at.asc())
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def update_decision_status(
        self,
        decision_id: str,
        *,
        status: str,
        reason: str | None = None,
        executed_at: datetime | None = None,
        state_after_json: str | None = None,
        expected_status: str | Collection[str] | None = None,
        expected_executed_at: datetime | None = None,
        expected_lease_expires_at: datetime | None = None,
    ) -> QuotaPlannerDecision | None:
        values: dict[str, object] = {"status": status}
        if reason is not None:
            values["reason"] = reason
        if executed_at is not None:
            values["executed_at"] = _to_db_naive_utc(executed_at)
        if status != "executing":
            values["lease_expires_at"] = None
        if state_after_json is not None:
            values["state_after_json"] = state_after_json
        stmt = update(QuotaPlannerDecision).where(QuotaPlannerDecision.id == decision_id).values(**values)
        if expected_status is not None:
            if isinstance(expected_status, str):
                stmt = stmt.where(QuotaPlannerDecision.status == expected_status)
            else:
                stmt = stmt.where(QuotaPlannerDecision.status.in_(tuple(expected_status)))
        if expected_executed_at is not None:
            stmt = stmt.where(QuotaPlannerDecision.executed_at == _to_db_naive_utc(expected_executed_at))
        if expected_lease_expires_at is not None:
            stmt = stmt.where(QuotaPlannerDecision.lease_expires_at == _to_db_naive_utc(expected_lease_expires_at))
        async with sqlite_writer_section():
            if is_mysql(self._dialect_name()):
                result = await self._session.execute(stmt)
                updated = cursor_rowcount(result) > 0
            else:
                updated = (await self._session.scalar(stmt.returning(QuotaPlannerDecision.id))) is not None
            await self._session.commit()
        # the guarded update pins the decision id, which is the id to read back.
        if not updated:
            return None
        row = await self._session.get(QuotaPlannerDecision, decision_id)
        if row is None:
            return None
        await self._session.refresh(row)
        return row

    async def skip_stale_warmup_claim(
        self,
        decision_id: str,
        *,
        reason: str,
        executed_at: datetime | None = None,
    ) -> QuotaPlannerDecision | None:
        dialect_name = self._dialect_name()
        values: dict[str, object] = {
            "status": "skipped",
            "reason": reason,
            "lease_expires_at": None,
        }
        if executed_at is not None:
            values["executed_at"] = _to_db_naive_utc(executed_at)
        stmt = (
            update(QuotaPlannerDecision)
            .where(
                QuotaPlannerDecision.id == decision_id,
                QuotaPlannerDecision.action == "warmup",
                QuotaPlannerDecision.status == "executing",
                _expired_warmup_claim_clause(dialect_name=dialect_name),
            )
            .values(**values)
        )
        async with sqlite_writer_section():
            result = await self._session.execute(stmt)
            await self._session.commit()
        # rowcount is the dialect-neutral verdict (MySQL has no RETURNING); the
        # guarded update pins the row id, which is the id to read back.
        if cursor_rowcount(result) == 0:
            return None
        row = await self._session.get(QuotaPlannerDecision, decision_id)
        if row is None:
            return None
        await self._session.refresh(row)
        return row

    async def count_active_warmups_since(self, since: datetime) -> int:
        """Count warmup decisions consuming the daily count budget.

        Includes ``executed`` decisions (by ``executed_at``) and in-flight
        ``executing`` decisions by the claim timestamp stamped into
        ``executed_at`` when they were claimed (see
        ``_active_warmup_budget_clause``).
        """
        since = to_utc_naive(since)
        stmt = select(func.count(QuotaPlannerDecision.id)).where(
            _active_warmup_budget_clause(since, dialect_name=self._dialect_name())
        )
        return int(await self._session.scalar(stmt) or 0)

    async def count_executed_warmups_since(self, since: datetime) -> int:
        since = to_utc_naive(since)
        stmt = select(func.count(QuotaPlannerDecision.id)).where(
            and_(
                QuotaPlannerDecision.action == "warmup",
                QuotaPlannerDecision.status == "executed",
                QuotaPlannerDecision.executed_at >= since,
            )
        )
        return int(await self._session.scalar(stmt) or 0)

    async def warmup_cost_since(self, since: datetime) -> float:
        since = to_utc_naive(since)
        stmt = select(func.coalesce(func.sum(RequestLog.cost_usd), 0.0)).where(
            and_(
                RequestLog.request_kind == "warmup",
                RequestLog.requested_at >= since,
                RequestLog.deleted_at.is_(None),
            )
        )
        return float(await self._session.scalar(stmt) or 0.0)

    async def latest_warmup_effect_observation(
        self,
        *,
        account_id: str,
        model: str,
    ) -> QuotaWindowObservation | None:
        stmt = (
            select(QuotaWindowObservation)
            .where(
                and_(
                    QuotaWindowObservation.account_id == account_id,
                    QuotaWindowObservation.model == model,
                    QuotaWindowObservation.source == "warmup_probe",
                    QuotaWindowObservation.confidence.in_(("observed", "known", "high")),
                )
            )
            .order_by(QuotaWindowObservation.observed_at.desc(), QuotaWindowObservation.id.desc())
            .limit(1)
        )
        return await self._session.scalar(stmt)

    async def add_window_observation(
        self,
        *,
        account_id: str,
        source: str,
        observed_at: datetime | None = None,
        model: str | None = None,
        primary_remaining_percent: float | None = None,
        primary_reset_at: int | None = None,
        secondary_remaining_percent: float | None = None,
        secondary_reset_at: int | None = None,
        confidence: str = "unknown",
    ) -> QuotaWindowObservation:
        row = QuotaWindowObservation(
            account_id=account_id,
            observed_at=_to_db_naive_utc(observed_at) or utcnow(),
            model=model,
            primary_remaining_percent=primary_remaining_percent,
            primary_reset_at=primary_reset_at,
            secondary_remaining_percent=secondary_remaining_percent,
            secondary_reset_at=secondary_reset_at,
            source=source,
            confidence=confidence,
        )
        self._session.add(row)
        async with sqlite_writer_section():
            await self._session.commit()
            await self._session.refresh(row)
        return row

    async def aggregate_demand_bins(
        self,
        *,
        since: datetime | None = None,
        bucket_seconds: int = 900,
    ) -> list[DemandBin]:
        since = to_utc_naive(since) if since is not None else (utcnow() - timedelta(days=28))
        bins: list[DemandBin] = []
        raw_windows: list[RawWindow] = [(since, None)]
        if bucket_seconds == QUARTER_SLOT_SECONDS:
            # Folded history from the quarter rollup (its native slot size);
            # the rollup keeps soft-deleted traffic as a dimension, so the
            # legacy `deleted_at IS NULL` filter becomes `is_deleted = false`.
            # Any other slot size degrades to the full raw scan.
            rollup_rows, raw_windows = await read_demand_window(
                self._session,
                since,
                filters=(RequestDemandQuarterRollup.is_deleted.is_(false()),),
            )
            bins.extend(
                DemandBin(
                    slot_epoch=row.slot_epoch,
                    account_id=from_dimension(row.account_id),
                    api_key_id=from_dimension(row.api_key_id),
                    model=row.model,
                    reasoning_effort=from_dimension(row.reasoning_effort),
                    request_kind=row.request_kind,
                    status=row.status,
                    input_tokens=row.input_tokens,
                    cached_input_tokens=row.cached_input_tokens,
                    output_tokens=row.output_or_reasoning_tokens,
                    cost_usd=row.cost_usd,
                    request_count=row.request_count,
                )
                for row in rollup_rows
            )
        if raw_windows:
            bins.extend(await self._aggregate_demand_bins_raw(raw_windows, bucket_seconds))
        bins.sort(key=lambda demand: demand.slot_epoch)
        return bins

    async def aggregate_demand_slot_units(
        self,
        *,
        since: datetime | None = None,
    ) -> list[DemandSlotUnitsRow]:
        """``aggregate_demand_bins`` reduced to units per ``(slot, request_kind)``.

        Same folded/raw partition as the bin reader, but ``_bin_demand_units``
        is applied per legacy-grain row inside SQL and summed per slot, so the
        result is bounded by slots x request kinds (a few thousand rows for
        the 28-day window) instead of one object per grain row. The planner
        tick and the forecast endpoint only ever consume per-slot totals, so
        this is exact — see the parity test against ``aggregate_demand_bins``.
        """
        since = to_utc_naive(since) if since is not None else (utcnow() - timedelta(days=28))
        slots, raw_windows = await read_demand_slot_units_window(
            self._session,
            since,
            filters=(RequestDemandQuarterRollup.is_deleted.is_(false()),),
        )
        slots = list(slots)
        if raw_windows:
            slots.extend(await self._aggregate_demand_slot_units_raw(raw_windows, QUARTER_SLOT_SECONDS))
        slots.sort(key=lambda slot: slot.slot_epoch)
        return slots

    async def _aggregate_demand_slot_units_raw(
        self, windows: list[RawWindow], bucket_seconds: int
    ) -> list[DemandSlotUnitsRow]:
        dialect = self._dialect_name()
        grain = self._raw_demand_bins_stmt(windows, bucket_seconds, dialect).subquery("demand_grain")
        units_expr = demand_units_sql_expr(
            dialect=dialect,
            input_tokens=grain.c.input_tokens,
            cached_input_tokens=grain.c.cached_input_tokens,
            output_tokens=grain.c.output_tokens,
            cost_usd=grain.c.cost_usd,
            request_count=grain.c.request_count,
        )
        stmt = (
            select(grain.c.slot_epoch, grain.c.request_kind, func.sum(units_expr).label("demand_units"))
            .group_by(grain.c.slot_epoch, grain.c.request_kind)
            .order_by(grain.c.slot_epoch)
        )
        result = await self._session.execute(stmt)
        return [
            DemandSlotUnitsRow(
                slot_epoch=int(row.slot_epoch),
                request_kind=row.request_kind,
                demand_units=float(row.demand_units or 0.0),
            )
            for row in result.all()
        ]

    def _dialect_name(self) -> str:
        bind = self._session.get_bind()
        return bind.dialect.name if bind else "sqlite"

    async def _aggregate_demand_bins_raw(self, windows: list[RawWindow], bucket_seconds: int) -> list[DemandBin]:
        stmt = self._raw_demand_bins_stmt(windows, bucket_seconds, self._dialect_name())
        result = await self._session.execute(stmt)
        return [
            DemandBin(
                slot_epoch=int(row.slot_epoch),
                account_id=row.account_id,
                api_key_id=row.api_key_id,
                model=row.model,
                reasoning_effort=row.reasoning_effort,
                request_kind=row.request_kind,
                status=row.status,
                input_tokens=int(row.input_tokens or 0),
                cached_input_tokens=int(row.cached_input_tokens or 0),
                output_tokens=int(row.output_tokens or 0),
                cost_usd=float(row.cost_usd or 0.0),
                request_count=int(row.request_count or 0),
            )
            for row in result.all()
        ]

    @staticmethod
    def _raw_demand_bins_stmt(windows: list[RawWindow], bucket_seconds: int, dialect: str):
        """Legacy-grain GROUP BY over the raw ``request_logs`` tail."""
        if dialect == "postgresql":
            bucket_expr = func.floor(func.extract("epoch", RequestLog.requested_at) / bucket_seconds) * bucket_seconds
        else:
            epoch_col = cast(epoch_seconds(RequestLog.requested_at), Integer)
            if is_mysql(dialect):
                # MySQL's signed CAST ROUNDS to the nearest integer while
                # SQLite's truncates (and PostgreSQL floors), so a row sitting
                # on a slot boundary with microseconds lands in the NEXT slot
                # here while every folded path floors it into the current one.
                # Floor explicitly so the legacy grain agrees with the rollups.
                bucket_expr = func.floor(epoch_col / bucket_seconds) * bucket_seconds
            else:
                bucket_expr = cast(epoch_col / bucket_seconds, Integer) * bucket_seconds
        bucket_col = bucket_expr.label("slot_epoch")
        request_kind = func.coalesce(RequestLog.request_kind, literal("real")).label("request_kind")
        stmt = (
            select(
                bucket_col,
                RequestLog.account_id,
                RequestLog.api_key_id,
                RequestLog.model,
                RequestLog.reasoning_effort,
                request_kind,
                RequestLog.status,
                func.coalesce(func.sum(RequestLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(RequestLog.cached_input_tokens), 0).label("cached_input_tokens"),
                func.coalesce(
                    func.sum(func.coalesce(RequestLog.output_tokens, RequestLog.reasoning_tokens, 0)),
                    0,
                ).label("output_tokens"),
                func.coalesce(func.sum(RequestLog.cost_usd), 0.0).label("cost_usd"),
                func.count(RequestLog.id).label("request_count"),
            )
            .where(and_(raw_windows_clause(windows), RequestLog.deleted_at.is_(None)))
            .group_by(
                bucket_col,
                RequestLog.account_id,
                RequestLog.api_key_id,
                RequestLog.model,
                RequestLog.reasoning_effort,
                request_kind,
                RequestLog.status,
            )
            .order_by(bucket_col)
        )
        return stmt


def _settings_from_row(row: QuotaPlannerSettings) -> PlannerSettings:
    return PlannerSettings(
        mode=row.mode,
        timezone=row.timezone,
        working_days=parse_working_days(row.working_days_json),
        working_hours_start=row.working_hours_start,
        working_hours_end=row.working_hours_end,
        prewarm_enabled=row.prewarm_enabled,
        prewarm_lead_minutes=row.prewarm_lead_minutes,
        max_warmups_per_day=row.max_warmups_per_day,
        max_warmup_credits_per_day=row.max_warmup_credits_per_day,
        min_expected_gain=row.min_expected_gain,
        forecast_quantile=row.forecast_quantile,
        allow_synthetic_traffic=row.allow_synthetic_traffic,
        warmup_model_preference=row.warmup_model_preference,
        dry_run=row.dry_run,
    )
