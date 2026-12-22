from __future__ import annotations

import sqlite3
from collections.abc import Collection, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from hashlib import sha256
from threading import RLock
from typing import Any, Callable, Literal, cast

from anyio import to_thread
from sqlalchemy import (
    BigInteger,
    Integer,
    String,
    and_,
    case,
    column,
    delete,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    true,
    tuple_,
    union_all,
    values,
)
from sqlalchemy import cast as sqlalchemy_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core import usage as usage_core
from app.core.config.settings import get_settings
from app.core.usage.types import UsageAggregateRow, UsageTrendBucket, UsageWindowRow
from app.core.utils.time import utcnow
from app.db.account_identity_lock import lock_postgresql_account_identities
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.db.session import relax_commit_durability, sqlite_writer_section
from app.db.sqlite_utils import sqlite_db_path_from_sqlalchemy_url, sqlite_engine_db_path
from app.modules.usage.additional_quota_keys import (
    AdditionalQuotaQueryScope,
    canonicalize_additional_quota_key,
    get_additional_quota_query_scope,
)

_PRIMARY_WINDOW_LITERAL = literal_column("'primary'")
NormalizedUsageWindow = Literal["primary", "secondary"]
_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE = "(used_percent != 0.0 or reset_at is not null or window_minutes > 0)"
_USAGE_LIMIT_UNAVAILABLE_STATUSES = (
    AccountStatus.PAUSED,
    AccountStatus.DEACTIVATED,
)
_SNAPSHOT_WINDOW_FIELDS = ("used_percent", "reset_at", "window_minutes", "recorded_at")


@dataclass(frozen=True, slots=True)
class UsageHistorySnapshot:
    id: int
    account_id: str
    used_percent: float
    recorded_at: datetime
    reset_at: float | None
    window_minutes: int | None


@dataclass(frozen=True, slots=True)
class UsageWindowWrite:
    window: str
    used_percent: float
    reset_at: int | None = None
    window_minutes: int | None = None
    credits_has: bool | None = None
    credits_unlimited: bool | None = None
    credits_balance: float | None = None
    reset_at_is_absolute: bool | None = None
    response_received_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LiveSnapshotSettlement:
    account_id: str
    usage_limit_enabled: bool


@dataclass(frozen=True, slots=True)
class AccountUsageLimitSnapshot:
    status: AccountStatus
    enabled: bool
    limit_percent: float | None
    plan_type: str
    primary: UsageWindowRow | None
    secondary: UsageWindowRow | None
    monthly: UsageWindowRow | None
    limit_5h_percent: float | None = None
    limit_weekly_percent: float | None = None


def _live_snapshot_settlement(owner: Any) -> LiveSnapshotSettlement:
    return LiveSnapshotSettlement(account_id=owner.id, usage_limit_enabled=bool(owner.usage_limit_enabled))


class LiveSnapshotOwnerIdentityRelockError(RuntimeError):
    """The selected live-snapshot owner's identity changed twice."""


def _account_snapshot_entries(
    account_id: str,
    windows: Collection[UsageWindowWrite],
    *,
    recorded_at: datetime | None = None,
) -> list[UsageHistory]:
    captured_at = recorded_at or utcnow()
    return [
        UsageHistory(
            account_id=account_id,
            used_percent=window.used_percent,
            input_tokens=None,
            output_tokens=None,
            window=window.window,
            reset_at=window.reset_at,
            reset_at_is_absolute=window.reset_at_is_absolute,
            response_received_at=window.response_received_at,
            window_minutes=window.window_minutes,
            credits_has=window.credits_has,
            credits_unlimited=window.credits_unlimited,
            credits_balance=window.credits_balance,
            recorded_at=captured_at,
        )
        for window in windows
    ]


@dataclass(frozen=True, slots=True)
class _BulkHistoryCacheMetadata:
    row_count: int
    max_id: int
    content_digest: str


@dataclass(slots=True)
class _BulkHistoryCacheEntry:
    since: datetime
    max_id: int
    metadata: _BulkHistoryCacheMetadata
    rows_by_account: dict[str, list[UsageHistorySnapshot]]


_BULK_HISTORY_SQLITE_CACHE: dict[tuple[str, tuple[str, ...], str], _BulkHistoryCacheEntry] = {}
_BULK_HISTORY_SQLITE_CACHE_LOCK = RLock()
_EMPTY_BULK_HISTORY_DIGEST = sha256().hexdigest()


def _normalized_sqlite_datetime_text(value) -> str:
    return str(_parse_sqlite_datetime(value))


class _BulkHistoryDigestAggregate:
    def __init__(self) -> None:
        self._digest = sha256()

    def step(
        self,
        row_id: int,
        account_id: str,
        used_percent: float,
        recorded_at: str,
        reset_at: float | None,
        window_minutes: int | None,
    ) -> None:
        self._digest.update(str(int(row_id)).encode("utf-8"))
        self._digest.update(b"\x1f")
        account_bytes = str(account_id).encode("utf-8")
        self._digest.update(str(len(account_bytes)).encode("ascii"))
        self._digest.update(b":")
        self._digest.update(account_bytes)
        self._digest.update(b"\x1f")
        self._digest.update(float(used_percent).hex().encode("ascii"))
        self._digest.update(b"\x1f")
        recorded_at_bytes = _normalized_sqlite_datetime_text(recorded_at).encode("utf-8")
        self._digest.update(str(len(recorded_at_bytes)).encode("ascii"))
        self._digest.update(b":")
        self._digest.update(recorded_at_bytes)
        self._digest.update(b"\x1f")
        self._digest.update(b"NULL" if reset_at is None else float(reset_at).hex().encode("ascii"))
        self._digest.update(b"\x1f")
        self._digest.update(b"NULL" if window_minutes is None else str(int(window_minutes)).encode("ascii"))
        self._digest.update(b"\x1e")

    def finalize(self) -> str:
        return self._digest.hexdigest()


def _clear_bulk_history_since_sqlite_cache() -> None:
    with _BULK_HISTORY_SQLITE_CACHE_LOCK:
        _BULK_HISTORY_SQLITE_CACHE.clear()


def _bulk_history_cache_key(
    db_path: str,
    account_ids: list[str],
    window: str,
) -> tuple[str, tuple[str, ...], str]:
    return (db_path, tuple(sorted(account_ids)), window)


def _clone_filtered_history(
    grouped: dict[str, list[UsageHistorySnapshot]],
    since: datetime,
) -> dict[str, list[UsageHistorySnapshot]]:
    filtered_grouped: dict[str, list[UsageHistorySnapshot]] = {}
    for account_id, rows in grouped.items():
        filtered = [row for row in rows if row.recorded_at >= since]
        if filtered:
            filtered_grouped[account_id] = filtered
    return filtered_grouped


def _bulk_history_metadata_from_grouped(
    grouped: dict[str, list[UsageHistorySnapshot]],
) -> _BulkHistoryCacheMetadata:
    digest = sha256()
    rows = sorted((row for rows in grouped.values() for row in rows), key=lambda row: (row.id, row.account_id))
    for row in rows:
        digest.update(str(int(row.id)).encode("utf-8"))
        digest.update(b"\x1f")
        account_bytes = str(row.account_id).encode("utf-8")
        digest.update(str(len(account_bytes)).encode("ascii"))
        digest.update(b":")
        digest.update(account_bytes)
        digest.update(b"\x1f")
        digest.update(float(row.used_percent).hex().encode("ascii"))
        digest.update(b"\x1f")
        recorded_at_bytes = str(row.recorded_at).encode("utf-8")
        digest.update(str(len(recorded_at_bytes)).encode("ascii"))
        digest.update(b":")
        digest.update(recorded_at_bytes)
        digest.update(b"\x1f")
        digest.update(b"NULL" if row.reset_at is None else float(row.reset_at).hex().encode("ascii"))
        digest.update(b"\x1f")
        digest.update(b"NULL" if row.window_minutes is None else str(int(row.window_minutes)).encode("ascii"))
        digest.update(b"\x1e")
    return _BulkHistoryCacheMetadata(
        row_count=len(rows),
        max_id=max((row.id for row in rows), default=0),
        content_digest=digest.hexdigest(),
    )


def _append_grouped_history(
    target: dict[str, list[UsageHistorySnapshot]],
    source: dict[str, list[UsageHistorySnapshot]],
) -> None:
    for account_id, rows in source.items():
        bucket = target.setdefault(account_id, [])
        bucket.extend(rows)
        bucket.sort(key=lambda row: (row.recorded_at, row.id))


def _query_bulk_history_since_sqlite(
    conn: sqlite3.Connection,
    account_ids: list[str],
    window: str,
    since: datetime,
    *,
    after_id: int | None = None,
) -> dict[str, list[UsageHistorySnapshot]]:
    placeholders = ",".join("?" for _ in account_ids)
    since_param = since.isoformat(sep=" ")
    id_clause = ""
    params: list[object]
    if window == "primary":
        window_clause = "coalesce(window, 'primary') = 'primary'"
        params = [*account_ids, since_param]
    else:
        window_clause = "window = ?"
        params = [*account_ids, window, since_param]
    if after_id is not None:
        id_clause = "and id > ?"
        params.append(after_id)
    sql = f"""
        select id, account_id, used_percent, recorded_at, reset_at, window_minutes
        from usage_history
        where account_id in ({placeholders})
          and {window_clause}
          and recorded_at >= ?
          and {_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE}
          {id_clause}
        order by account_id, recorded_at asc
    """
    grouped: dict[str, list[UsageHistorySnapshot]] = {}
    rows = conn.execute(sql, params)
    for row in rows:
        snapshot = UsageHistorySnapshot(
            id=int(row[0]),
            account_id=str(row[1]),
            used_percent=float(row[2]),
            recorded_at=_parse_sqlite_datetime(row[3]),
            reset_at=float(row[4]) if row[4] is not None else None,
            window_minutes=int(row[5]) if row[5] is not None else None,
        )
        grouped.setdefault(snapshot.account_id, []).append(snapshot)
    return grouped


def _query_bulk_history_metadata_sqlite(
    conn: sqlite3.Connection,
    account_ids: list[str],
    window: str,
    since: datetime,
    *,
    max_id: int | None = None,
) -> _BulkHistoryCacheMetadata:
    placeholders = ",".join("?" for _ in account_ids)
    since_param = since.isoformat(sep=" ")
    id_clause = ""
    params: list[object]
    if window == "primary":
        window_clause = "coalesce(window, 'primary') = 'primary'"
        params = [*account_ids, since_param]
    else:
        window_clause = "window = ?"
        params = [*account_ids, window, since_param]
    if max_id is not None:
        id_clause = "and id <= ?"
        params.append(max_id)
    conn.create_aggregate("clb_bulk_history_digest", 6, cast(Any, _BulkHistoryDigestAggregate))
    sql = f"""
        select count(*),
               coalesce(max(id), 0),
               coalesce(
                   clb_bulk_history_digest(id, account_id, used_percent, recorded_at, reset_at, window_minutes),
                   '{_EMPTY_BULK_HISTORY_DIGEST}'
               )
        from (
            select id, account_id, used_percent, recorded_at, reset_at, window_minutes
            from usage_history
            where account_id in ({placeholders})
              and {window_clause}
              and recorded_at >= ?
              and {_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE}
              {id_clause}
            order by id asc, account_id asc
        )
    """
    row = conn.execute(sql, params).fetchone()
    return _BulkHistoryCacheMetadata(
        row_count=int(row[0]),
        max_id=int(row[1]),
        content_digest=str(row[2]),
    )


def _normalized_window_expr():
    return func.coalesce(UsageHistory.window, _PRIMARY_WINDOW_LITERAL)


def _window_clause(window: str | None):
    if not window or window == "primary":
        return _normalized_window_expr() == "primary"
    return UsageHistory.window == window


def _real_usage_measurement_clause():
    """Exclude only the persisted no-data placeholder shape."""

    return or_(
        UsageHistory.used_percent != 0.0,
        UsageHistory.reset_at.is_not(None),
        UsageHistory.window_minutes > 0,
    )


def _sqlite_path_from_bind(bind) -> object | None:
    bind_url = getattr(bind, "url", None)
    if bind_url is not None:
        # SQLAlchemy 2.1 percent-encodes the database portion when rendering the URL.
        rendered = bind_url if isinstance(bind_url, str) else bind_url.render_as_string(hide_password=False)
        return sqlite_db_path_from_sqlalchemy_url(rendered)
    return sqlite_engine_db_path(get_settings().database_url)


def _parse_sqlite_datetime(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _usage_history_from_sqlite_row(row) -> UsageHistory:
    return UsageHistory(
        id=int(row[0]),
        account_id=str(row[1]),
        recorded_at=_parse_sqlite_datetime(row[2]),
        window=row[3],
        used_percent=float(row[4]),
        input_tokens=int(row[5]) if row[5] is not None else None,
        output_tokens=int(row[6]) if row[6] is not None else None,
        reset_at=int(row[7]) if row[7] is not None else None,
        window_minutes=int(row[8]) if row[8] is not None else None,
        credits_has=bool(row[9]) if row[9] is not None else None,
        credits_unlimited=bool(row[10]) if row[10] is not None else None,
        credits_balance=float(row[11]) if row[11] is not None else None,
        response_received_at=_parse_sqlite_datetime(row[12]) if row[12] is not None else None,
        reset_at_is_absolute=bool(row[13]) if row[13] is not None else None,
    )


def _additional_usage_history_from_sqlite_row(row) -> AdditionalUsageHistory:
    return AdditionalUsageHistory(
        id=int(row[0]),
        account_id=str(row[1]),
        quota_key=str(row[2]),
        limit_name=str(row[3]),
        metered_feature=str(row[4]),
        window=str(row[5]),
        used_percent=float(row[6]),
        reset_at=int(row[7]) if row[7] is not None else None,
        window_minutes=int(row[8]) if row[8] is not None else None,
        recorded_at=_parse_sqlite_datetime(row[9]),
    )


def _latest_by_account_sqlite(
    db_path: str,
    window: str | None,
    account_ids: list[str] | None,
) -> dict[str, UsageHistory]:
    if account_ids is None:
        account_sql = "select id from accounts"
        account_params: list[object] = []
    elif not account_ids:
        return {}
    else:
        placeholders = ",".join("?" for _ in account_ids)
        account_sql = f"select id from accounts where id in ({placeholders})"
        account_params = list(account_ids)

    if not window or window == "primary":
        window_clause = "coalesce(window, 'primary') = 'primary'"
        window_params: list[object] = []
    else:
        window_clause = "window = ?"
        window_params = [window]
    latest_sql = f"""
        select id, account_id, recorded_at, window, used_percent,
               input_tokens, output_tokens, reset_at, window_minutes,
               credits_has, credits_unlimited, credits_balance, response_received_at, reset_at_is_absolute
        from usage_history
        where account_id = ?
          and {window_clause}
        order by recorded_at desc, id desc
        limit 1
    """

    latest: dict[str, UsageHistory] = {}
    with closing(sqlite3.connect(db_path, detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        accounts = [str(row[0]) for row in conn.execute(account_sql, account_params)]
        for account_id in accounts:
            row = conn.execute(latest_sql, [account_id, *window_params]).fetchone()
            if row is not None:
                entry = _usage_history_from_sqlite_row(row)
                latest[entry.account_id] = entry
    return latest


def _additional_scope_sqlite_clause(scope: AdditionalQuotaQueryScope) -> tuple[str, list[object]]:
    quota_values = tuple(scope.quota_key_match_values or {scope.quota_key})
    clauses = [f"quota_key in ({','.join('?' for _ in quota_values)})"]
    params: list[object] = list(quota_values)
    if scope.limit_name_match_values:
        clauses.append(f"lower(limit_name) in ({','.join('?' for _ in scope.limit_name_match_values)})")
        params.extend(scope.limit_name_match_values)
    if scope.metered_feature_match_values:
        clauses.append(f"lower(metered_feature) in ({','.join('?' for _ in scope.metered_feature_match_values)})")
        params.extend(scope.metered_feature_match_values)
    return f"({' or '.join(clauses)})", params


def _bulk_history_since_sqlite(
    db_path: str,
    account_ids: list[str],
    window: str,
    since: datetime,
) -> dict[str, list[UsageHistorySnapshot]]:
    cache_key = _bulk_history_cache_key(db_path, account_ids, window)
    with closing(sqlite3.connect(db_path, detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        with _BULK_HISTORY_SQLITE_CACHE_LOCK:
            cached = _BULK_HISTORY_SQLITE_CACHE.get(cache_key)
            if cached is not None and cached.since <= since:
                metadata = _query_bulk_history_metadata_sqlite(
                    conn,
                    account_ids,
                    window,
                    cached.since,
                    max_id=cached.max_id,
                )
                if metadata != cached.metadata:
                    grouped = _query_bulk_history_since_sqlite(conn, account_ids, window, cached.since)
                    cached.metadata = _bulk_history_metadata_from_grouped(grouped)
                    cached.max_id = cached.metadata.max_id
                    cached.rows_by_account = grouped
                    return _clone_filtered_history(grouped, since)

                new_rows = _query_bulk_history_since_sqlite(
                    conn,
                    account_ids,
                    window,
                    cached.since,
                    after_id=cached.max_id,
                )
                if new_rows:
                    _append_grouped_history(cached.rows_by_account, new_rows)
                    cached.metadata = _bulk_history_metadata_from_grouped(cached.rows_by_account)
                    cached.max_id = cached.metadata.max_id
                return _clone_filtered_history(cached.rows_by_account, since)

            grouped = _query_bulk_history_since_sqlite(conn, account_ids, window, since)
            metadata = _bulk_history_metadata_from_grouped(grouped)
            _BULK_HISTORY_SQLITE_CACHE[cache_key] = _BulkHistoryCacheEntry(
                since=since,
                max_id=metadata.max_id,
                metadata=metadata,
                rows_by_account=grouped,
            )
            return _clone_filtered_history(grouped, since)


def _bulk_history_since_capped_sqlite(
    db_path: str,
    account_ids: list[str],
    window: str,
    since: datetime,
    *,
    cutoffs: dict[str, datetime] | None = None,
    per_account_row_cap: int,
    uncapped_recent_floor: datetime | None = None,
) -> dict[str, list[UsageHistorySnapshot]]:
    """Per-account newest-first capped history fetch for SQLite.

    Mirrors _bulk_history_since_capped_postgresql using SQLite's composite
    indexes idx_usage_window_account_latest and idx_usage_window_account_time_covering.

    For each account, executes targeted index seeks:
    - If uncapped_recent_floor is None: probes at most per_account_row_cap newest
      rows >= cutoff.
    - If uncapped_recent_floor is provided: unions the capped tail [cutoff, uncapped_floor)
      bounded by per_account_row_cap with all uncapped rows >= uncapped_floor.
    """
    capped_tail_limit = max(0, per_account_row_cap)
    if not account_ids:
        return {}

    if window == "primary":
        window_clause = "coalesce(window, 'primary') = 'primary'"
        window_params: list[object] = []
    else:
        window_clause = "window = ?"
        window_params = [window]

    capped_only_sql = f"""
        select id, account_id, used_percent, recorded_at, reset_at, window_minutes
        from usage_history
        where account_id = ?
          and {window_clause}
          and {_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE}
          and recorded_at >= ?
        order by recorded_at desc, id desc
        limit ?
    """

    compound_floor_sql = f"""
        select id, account_id, used_percent, recorded_at, reset_at, window_minutes
        from (
            select id, account_id, used_percent, recorded_at, reset_at, window_minutes
            from usage_history
            where account_id = ?
              and {window_clause}
              and {_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE}
              and recorded_at >= ?
              and recorded_at < ?
            order by recorded_at desc, id desc
            limit ?
        )
        union all
        select id, account_id, used_percent, recorded_at, reset_at, window_minutes
        from usage_history
        where account_id = ?
          and {window_clause}
          and {_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE}
          and recorded_at >= ?
    """

    all_recent_sql = f"""
        select id, account_id, used_percent, recorded_at, reset_at, window_minutes
        from usage_history
        where account_id = ?
          and {window_clause}
          and {_REAL_USAGE_MEASUREMENT_SQLITE_CLAUSE}
          and recorded_at >= ?
        order by recorded_at asc, id asc
    """

    grouped: dict[str, list[UsageHistorySnapshot]] = {}

    with closing(sqlite3.connect(db_path, detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")

        for account_id in account_ids:
            cutoff = max(cutoffs.get(account_id, since), since) if cutoffs else since
            cutoff_param = cutoff.isoformat(sep=" ")

            if uncapped_recent_floor is None:
                query = capped_only_sql
                params: list[object] = [account_id, *window_params, cutoff_param, capped_tail_limit]
            else:
                uncapped_floor = max(cutoff, uncapped_recent_floor)
                if uncapped_floor <= cutoff:
                    # Floor covers the entire lookback; run uncapped query
                    query = all_recent_sql
                    params = [account_id, *window_params, cutoff_param]
                else:
                    floor_param = uncapped_floor.isoformat(sep=" ")
                    query = compound_floor_sql
                    params = [
                        account_id,
                        *window_params,
                        cutoff_param,
                        floor_param,
                        capped_tail_limit,
                        account_id,
                        *window_params,
                        floor_param,
                    ]

            rows = conn.execute(query, params).fetchall()
            if not rows:
                continue

            snapshots = [
                UsageHistorySnapshot(
                    id=int(r[0]),
                    account_id=str(r[1]),
                    used_percent=float(r[2]),
                    recorded_at=_parse_sqlite_datetime(r[3]),
                    reset_at=float(r[4]) if r[4] is not None else None,
                    window_minutes=int(r[5]) if r[5] is not None else None,
                )
                for r in rows
            ]
            # Order oldest-first by (recorded_at, id) matching PostgreSQL contract
            snapshots.sort(key=lambda s: (s.recorded_at, s.id))
            grouped[account_id] = snapshots

    return grouped


def _resolve_additional_quota_key(
    *,
    quota_key: str | None = None,
    limit_name: str | None = None,
    metered_feature: str | None = None,
) -> str | None:
    candidate_limit_name = quota_key if quota_key is not None else limit_name
    if candidate_limit_name is None and metered_feature is None:
        return None
    return canonicalize_additional_quota_key(
        quota_key=quota_key,
        limit_name=candidate_limit_name,
        metered_feature=metered_feature,
    )


def _resolve_additional_quota_query_scope(
    *,
    quota_key: str | None = None,
    limit_name: str | None = None,
    metered_feature: str | None = None,
) -> AdditionalQuotaQueryScope | None:
    return get_additional_quota_query_scope(
        quota_key=quota_key,
        limit_name=limit_name,
        metered_feature=metered_feature,
    )


def _additional_quota_match_clause(scope: AdditionalQuotaQueryScope, *, canonical_only: bool = False):
    clauses = [AdditionalUsageHistory.quota_key.in_(tuple(scope.quota_key_match_values or {scope.quota_key}))]
    if canonical_only:
        return clauses[0]
    alias_clause = _additional_quota_alias_match_clause(scope)
    if alias_clause is not None:
        clauses.append(alias_clause)
    return or_(*clauses)


def _additional_quota_alias_match_clause(scope: AdditionalQuotaQueryScope):
    clauses = []
    if scope.limit_name_match_values:
        clauses.append(func.lower(AdditionalUsageHistory.limit_name).in_(tuple(scope.limit_name_match_values)))
    if scope.metered_feature_match_values:
        clauses.append(
            func.lower(AdditionalUsageHistory.metered_feature).in_(tuple(scope.metered_feature_match_values))
        )
    if not clauses:
        return None
    return or_(*clauses)


def _newer_additional_usage_entry(
    current: AdditionalUsageHistory | None,
    candidate: AdditionalUsageHistory,
) -> AdditionalUsageHistory:
    if current is None:
        return candidate
    current_key = (
        current.recorded_at,
        current.used_percent,
        current.id,
    )
    candidate_key = (
        candidate.recorded_at,
        candidate.used_percent,
        candidate.id,
    )
    return candidate if candidate_key > current_key else current


def _merge_latest_additional_usage_entries(
    entries: dict[str, AdditionalUsageHistory],
    candidates: Collection[AdditionalUsageHistory],
) -> None:
    for candidate in candidates:
        entries[candidate.account_id] = _newer_additional_usage_entry(
            entries.get(candidate.account_id),
            candidate,
        )


class UsageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def latest_account_snapshot(self, account_id: str) -> list[UsageHistory]:
        windows = (UsageHistory.window.in_(("primary", "secondary", "monthly"))) | UsageHistory.window.is_(None)
        newest = select(func.max(UsageHistory.recorded_at)).where(UsageHistory.account_id == account_id, windows)
        rows = await self._session.scalars(
            select(UsageHistory).where(
                UsageHistory.account_id == account_id, windows, UsageHistory.recorded_at == newest.scalar_subquery()
            )
        )
        return list(rows)

    async def latest_entry_for_account(
        self,
        account_id: str,
        *,
        window: str | None = None,
    ) -> UsageHistory | None:
        stmt = (
            select(UsageHistory)
            .where(UsageHistory.account_id == account_id)
            .where(_window_clause(window))
            .order_by(UsageHistory.recorded_at.desc(), UsageHistory.id.desc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def account_usage_limit_snapshot(self, account_id: str) -> AccountUsageLimitSnapshot | None:
        """Read one account's usage-limit policy and standard windows atomically."""

        stmt = (
            select(
                Account.status,
                Account.usage_limit_enabled,
                Account.usage_limit_percent,
                Account.usage_limit_5h_percent,
                Account.usage_limit_weekly_percent,
                Account.plan_type,
            )
            .select_from(Account)
            .where(Account.id == account_id, Account.delete_requested_at.is_(None))
        )
        for window in ("primary", "secondary", "monthly"):
            history = aliased(UsageHistory, name=f"usage_limit_{window}")
            latest_id = (
                select(UsageHistory.id)
                .where(
                    UsageHistory.account_id == Account.id,
                    _window_clause(window),
                    Account.status.notin_(_USAGE_LIMIT_UNAVAILABLE_STATUSES),
                )
                .order_by(UsageHistory.recorded_at.desc(), UsageHistory.id.desc())
                .limit(1)
                .correlate(Account)
                .scalar_subquery()
            )
            stmt = stmt.outerjoin(history, history.id == latest_id).add_columns(
                *(getattr(history, field).label(f"{window}_{field}") for field in _SNAPSHOT_WINDOW_FIELDS)
            )
        row = (await self._session.execute(stmt)).one_or_none()
        if row is None:
            return None
        values = row._mapping

        def projected(window: str) -> UsageWindowRow | None:
            if values[f"{window}_used_percent"] is None:
                return None
            window_row = UsageWindowRow(
                account_id=account_id,
                used_percent=values[f"{window}_used_percent"],
                reset_at=values[f"{window}_reset_at"],
                window_minutes=values[f"{window}_window_minutes"],
                recorded_at=values[f"{window}_recorded_at"],
            )
            # Same projection as usage_history_to_window_row(): a placeholder is not 0% used.
            if usage_core.is_no_data_placeholder(window_row):
                return replace(window_row, used_percent=None)
            return window_row

        return AccountUsageLimitSnapshot(
            status=row.status,
            enabled=bool(row.usage_limit_enabled),
            limit_percent=row.usage_limit_percent,
            limit_5h_percent=row.usage_limit_5h_percent,
            limit_weekly_percent=row.usage_limit_weekly_percent,
            plan_type=row.plan_type,
            primary=projected("primary"),
            secondary=projected("secondary"),
            monthly=projected("monthly"),
        )

    async def add_entry(
        self,
        account_id: str,
        used_percent: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        recorded_at: datetime | None = None,
        window: str | None = None,
        reset_at: int | None = None,
        window_minutes: int | None = None,
        credits_has: bool | None = None,
        credits_unlimited: bool | None = None,
        credits_balance: float | None = None,
    ) -> UsageHistory:
        entry = UsageHistory(
            account_id=account_id,
            used_percent=used_percent,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            window=window,
            reset_at=reset_at,
            window_minutes=window_minutes,
            credits_has=credits_has,
            credits_unlimited=credits_unlimited,
            credits_balance=credits_balance,
            recorded_at=recorded_at or utcnow(),
        )
        async with sqlite_writer_section():
            # Telemetry write: this transaction only appends usage-history
            # rows, so its commit may skip the synchronous WAL flush.
            await relax_commit_durability(self._session)
            self._session.add(entry)
            await self._session.commit()
            await self._session.refresh(entry)
        return entry

    async def add_account_snapshot(
        self,
        account_id: str,
        windows: Collection[UsageWindowWrite],
        *,
        recorded_at: datetime | None = None,
    ) -> list[UsageHistory]:
        """Persist one account's standard usage windows atomically."""
        if not windows:
            return []
        entries = _account_snapshot_entries(account_id, windows, recorded_at=recorded_at)
        try:
            async with sqlite_writer_section():
                # Telemetry write: this transaction only appends usage-history
                # rows, so its commit may skip the synchronous WAL flush.
                await relax_commit_durability(self._session)
                self._session.add_all(entries)
                await self._session.commit()
        except BaseException:
            await self._session.rollback()
            raise
        return entries

    async def _resolve_postgresql_live_snapshot_owner(
        self,
        account_id: str | None,
        chatgpt_account_id: str | None,
    ) -> LiveSnapshotSettlement | None:
        locked_identities = (chatgpt_account_id,)
        fallback_identity = chatgpt_account_id
        relocked = False

        while True:
            await lock_postgresql_account_identities(self._session, locked_identities)
            locked_identity_values = frozenset(identity for identity in locked_identities if identity)
            identity_to_relock: str | None = None

            if account_id is not None:
                # Read before taking the row lock so MVCC preserves the
                # current recovery identity even when its writer has already
                # deleted the local row but not committed yet.
                observed = (
                    await self._session.execute(
                        select(Account.id, Account.chatgpt_account_id, Account.usage_limit_enabled).where(
                            Account.id == account_id
                        )
                    )
                ).one_or_none()
                if observed is not None:
                    observed_identity = observed.chatgpt_account_id
                    if observed_identity and observed_identity not in locked_identity_values:
                        identity_to_relock = observed_identity
                    else:
                        locked = (
                            await self._session.execute(
                                select(Account.id, Account.chatgpt_account_id, Account.usage_limit_enabled)
                                .where(Account.id == account_id)
                                .with_for_update(key_share=True)
                            )
                        ).one_or_none()
                        if locked is not None:
                            if locked.chatgpt_account_id and locked.chatgpt_account_id not in locked_identity_values:
                                identity_to_relock = locked.chatgpt_account_id
                            else:
                                return _live_snapshot_settlement(locked)

            if identity_to_relock is not None:
                if relocked:
                    raise LiveSnapshotOwnerIdentityRelockError(
                        "Live snapshot owner identity changed during PostgreSQL relock"
                    )
                # Release the first lock before adding another identity; the
                # shared helper can then reacquire the full set in canonical
                # order without inverting an account writer's lock order.
                await self._session.rollback()
                fallback_identity = identity_to_relock
                locked_identities = (chatgpt_account_id, identity_to_relock)
                relocked = True
                continue

            if fallback_identity:
                upstream_stmt = (
                    select(Account.id, Account.usage_limit_enabled)
                    .where(Account.chatgpt_account_id == fallback_identity)
                    .with_for_update(key_share=True)
                )
                matches = (await self._session.execute(upstream_stmt)).all()
                if len(matches) == 1:
                    return _live_snapshot_settlement(matches[0])
            return None

    async def settle_live_account_snapshot(
        self,
        *,
        account_id: str | None,
        chatgpt_account_id: str | None,
        windows: Collection[UsageWindowWrite],
        should_skip: Callable[[str, bool], bool] | None = None,
        coalesce_since: Callable[[str], datetime | None] | None = None,
        exact_coalesce_since: Callable[[str, bool], datetime | None] | None = None,
        recorded_at: datetime | None = None,
    ) -> LiveSnapshotSettlement | None:
        """Resolve a live snapshot owner and atomically persist its windows."""
        if not windows:
            return None

        try:
            async with sqlite_writer_section():
                bind = self._session.get_bind()
                dialect_name = bind.dialect.name if bind is not None else "sqlite"
                if dialect_name == "sqlite":
                    # Acquire SQLite's database-wide writer slot before owner
                    # lookup. Consolidation then commits before this lookup or
                    # waits until the snapshot commit, so the chosen FK owner
                    # cannot disappear between SELECT and INSERT.
                    await self._session.execute(text("BEGIN IMMEDIATE"))
                    settlement = None
                    if account_id is not None:
                        resolved = (
                            await self._session.execute(
                                select(Account.id, Account.usage_limit_enabled).where(Account.id == account_id)
                            )
                        ).one_or_none()
                        if resolved is not None:
                            settlement = _live_snapshot_settlement(resolved)
                    if settlement is None and chatgpt_account_id:
                        matches = (
                            await self._session.execute(
                                select(Account.id, Account.usage_limit_enabled).where(
                                    Account.chatgpt_account_id == chatgpt_account_id
                                )
                            )
                        ).all()
                        if len(matches) == 1:
                            settlement = _live_snapshot_settlement(matches[0])
                else:
                    settlement = await self._resolve_postgresql_live_snapshot_owner(
                        account_id,
                        chatgpt_account_id,
                    )

                if settlement is None or (
                    should_skip is not None and should_skip(settlement.account_id, settlement.usage_limit_enabled)
                ):
                    await self._session.rollback()
                    return None

                previous_at = (
                    exact_coalesce_since(settlement.account_id, settlement.usage_limit_enabled)
                    if exact_coalesce_since is not None
                    else (coalesce_since(settlement.account_id) if coalesce_since is not None else None)
                )
                # An older poll can still be in flight; preserve the newer exhaustion in history.
                newer_exhaustion = (
                    previous_at is not None
                    and recorded_at is not None
                    and recorded_at > previous_at
                    and any(window.used_percent >= 100 for window in windows)
                )
                if previous_at is not None and not newer_exhaustion:
                    # A poll or another live writer can supersede the cached fingerprint.
                    newer = await self._session.scalar(
                        select(UsageHistory.id)
                        .where(UsageHistory.account_id == settlement.account_id, UsageHistory.recorded_at > previous_at)
                        .limit(1)
                    )
                    if newer is None:
                        await self._session.rollback()
                        return None

                entries = _account_snapshot_entries(settlement.account_id, windows, recorded_at=recorded_at)
                # Telemetry write: this transaction only locks the owner and
                # appends usage-history rows, so it may skip synchronous WAL
                # flush just like add_account_snapshot().
                await relax_commit_durability(self._session)
                self._session.add_all(entries)
                await self._session.commit()
        except BaseException:
            await self._session.rollback()
            raise
        return settlement

    async def aggregate_since(
        self,
        since: datetime,
        window: str | None = None,
    ) -> list[UsageAggregateRow]:
        conditions = [
            UsageHistory.recorded_at >= since,
            _real_usage_measurement_clause(),
        ]
        if window:
            conditions.append(_window_clause(window))
        stmt = (
            select(
                UsageHistory.account_id,
                func.avg(UsageHistory.used_percent).label("used_percent_avg"),
                func.sum(UsageHistory.input_tokens).label("input_tokens_sum"),
                func.sum(UsageHistory.output_tokens).label("output_tokens_sum"),
                func.count(UsageHistory.id).label("samples"),
                func.max(UsageHistory.recorded_at).label("last_recorded_at"),
                func.max(UsageHistory.reset_at).label("reset_at_max"),
                func.max(UsageHistory.window_minutes).label("window_minutes_max"),
            )
            .where(*conditions)
            .group_by(UsageHistory.account_id)
        )
        result = await self._session.execute(stmt)
        rows = result.all()
        return [
            UsageAggregateRow(
                account_id=row.account_id,
                used_percent_avg=float(row.used_percent_avg) if row.used_percent_avg is not None else None,
                input_tokens_sum=int(row.input_tokens_sum) if row.input_tokens_sum is not None else None,
                output_tokens_sum=int(row.output_tokens_sum) if row.output_tokens_sum is not None else None,
                samples=int(row.samples),
                last_recorded_at=row.last_recorded_at,
                reset_at_max=int(row.reset_at_max) if row.reset_at_max is not None else None,
                window_minutes_max=int(row.window_minutes_max) if row.window_minutes_max is not None else None,
            )
            for row in rows
        ]

    async def positive_used_percent_deltas_by_account(
        self,
        account_windows: Mapping[str, NormalizedUsageWindow],
        *,
        since: datetime,
        until: datetime,
    ) -> dict[str, float]:
        if not account_windows:
            return {}
        account_window_pairs = tuple(account_windows.items())
        samples = (
            select(
                UsageHistory.account_id.label("account_id"),
                UsageHistory.used_percent.label("used_percent"),
                func.lag(UsageHistory.used_percent)
                .over(
                    partition_by=UsageHistory.account_id,
                    order_by=(UsageHistory.recorded_at, UsageHistory.id),
                )
                .label("previous_used_percent"),
            )
            .where(
                tuple_(UsageHistory.account_id, _normalized_window_expr()).in_(account_window_pairs),
                # Filter before lag(): an unavailable sample is not a reset to zero.
                _real_usage_measurement_clause(),
                UsageHistory.recorded_at >= since,
                UsageHistory.recorded_at <= until,
            )
            .subquery("weekly_demand_samples")
        )
        delta = samples.c.used_percent - samples.c.previous_used_percent
        statement = select(
            samples.c.account_id,
            func.coalesce(
                func.sum(case((delta > 0, delta), else_=0.0)),
                0.0,
            ).label("positive_delta"),
        ).group_by(samples.c.account_id)
        rows = (await self._session.execute(statement)).all()
        return {str(row.account_id): float(row.positive_delta) for row in rows}

    async def latest_by_account(
        self,
        window: str | None = None,
        *,
        account_ids: Collection[str] | None = None,
    ) -> dict[str, UsageHistory]:
        conditions = _window_clause(window)
        if account_ids is not None and not account_ids:
            return {}
        if account_ids is not None:
            conditions = and_(conditions, UsageHistory.account_id.in_(account_ids))
        bind = self._session.get_bind()
        dialect = bind.dialect.name if bind else "sqlite"
        sqlite_path = _sqlite_path_from_bind(bind) if dialect == "sqlite" else None
        if sqlite_path is not None:
            return await to_thread.run_sync(
                _latest_by_account_sqlite,
                str(sqlite_path),
                window,
                list(account_ids) if account_ids is not None else None,
            )
        if dialect == "postgresql":
            acct_stmt = select(Account.id)
            if account_ids is not None:
                acct_stmt = acct_stmt.where(Account.id.in_(account_ids))
            acct_subq = acct_stmt.subquery("accts")
            lateral = (
                select(UsageHistory.id)
                .where(
                    conditions,
                    UsageHistory.account_id == acct_subq.c.id,
                )
                .order_by(UsageHistory.recorded_at.desc(), UsageHistory.id.desc())
                .limit(1)
                .correlate(acct_subq)
                .lateral("latest")
            )
            id_query = (
                select(lateral.c.id).select_from(acct_subq.outerjoin(lateral, true())).where(lateral.c.id.is_not(None))
            )
            stmt = select(UsageHistory).where(UsageHistory.id.in_(id_query))
            result = await self._session.execute(stmt)
            return {entry.account_id: entry for entry in result.scalars().all()}

        acct_stmt = select(Account.id)
        if account_ids is not None:
            acct_stmt = acct_stmt.where(Account.id.in_(account_ids))
        acct_subq = acct_stmt.subquery("accts")
        latest_id = (
            select(UsageHistory.id)
            .where(
                conditions,
                UsageHistory.account_id == acct_subq.c.id,
            )
            .order_by(UsageHistory.recorded_at.desc(), UsageHistory.id.desc())
            .limit(1)
            .correlate(acct_subq)
            .scalar_subquery()
        )
        id_rows = select(latest_id.label("usage_id")).select_from(acct_subq).subquery("latest_ids")
        stmt = select(UsageHistory).join(id_rows, UsageHistory.id == id_rows.c.usage_id)
        result = await self._session.execute(stmt)
        return {entry.account_id: entry for entry in result.scalars().all()}

    async def reset_transition_candidates(
        self, latest: UsageHistory, *, tolerance_seconds: int, minimum_reset_jump_seconds: int
    ) -> list[tuple[UsageHistory, UsageHistory]]:
        """Read possible consecutive reset pairs through the supplied snapshot."""
        reset_at = latest.reset_at
        if reset_at is None:
            return []
        scope = (UsageHistory.account_id == latest.account_id, _window_clause(latest.window))
        reset_range = (reset_at - tolerance_seconds, reset_at + tolerance_seconds)
        row_order = (UsageHistory.recorded_at, UsageHistory.id)
        snapshot_end = tuple_(*row_order) <= tuple_(literal(latest.recorded_at), literal(latest.id))
        first_observation = (
            select(UsageHistory.recorded_at.label("recorded_at"))
            .where(*scope, snapshot_end, UsageHistory.reset_at.between(*reset_range))
            .order_by(*row_order)
            .limit(1)
            .cte("first_reset_observation")
        )
        since = select(first_observation.c.recorded_at).scalar_subquery()
        predecessor_time = (
            select(UsageHistory.recorded_at)
            .where(*scope, UsageHistory.recorded_at < since)
            .order_by(UsageHistory.recorded_at.desc(), UsageHistory.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        # Keep every sample in the interval while forming adjacent pairs. The
        # predecessor timestamp may tie, so include its peers in ID order.
        ordered = (
            select(
                UsageHistory.id,
                UsageHistory.recorded_at,
                UsageHistory.reset_at,
                func.lag(UsageHistory.id).over(order_by=row_order).label("before_id"),
                func.lag(UsageHistory.reset_at).over(order_by=row_order).label("before_reset_at"),
            )
            .where(*scope, snapshot_end, UsageHistory.recorded_at >= func.coalesce(predecessor_time, since))
            .subquery()
        )
        before = aliased(UsageHistory)
        after = aliased(UsageHistory)
        stmt = (
            select(before, after)
            .select_from(ordered)
            .join(before, before.id == ordered.c.before_id)
            .join(after, after.id == ordered.c.id)
            .where(
                ordered.c.recorded_at >= since,
                ordered.c.reset_at.between(*reset_range),
                sqlalchemy_cast(ordered.c.reset_at, BigInteger) - ordered.c.before_reset_at
                >= minimum_reset_jump_seconds,
            )
            .order_by(ordered.c.recorded_at.desc(), ordered.c.id.desc())
        )
        result = await self._session.execute(stmt)
        return [(left, right) for left, right in result]

    async def history_since(
        self,
        account_id: str,
        window: str,
        since: datetime,
    ) -> list[UsageHistory]:
        """Measured history for analytics; current-state reads retain unknowns."""
        stmt = (
            select(UsageHistory)
            .where(
                UsageHistory.account_id == account_id,
                _window_clause(window),
                _real_usage_measurement_clause(),
                UsageHistory.recorded_at >= since,
            )
            .order_by(UsageHistory.recorded_at.asc(), UsageHistory.id.asc())
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def bulk_history_since(
        self,
        account_ids: list[str],
        window: str,
        since: datetime,
        *,
        cutoffs: dict[str, datetime] | None = None,
        per_account_row_cap: int | None = None,
        uncapped_recent_floor: datetime | None = None,
    ) -> dict[str, list[UsageHistorySnapshot]]:
        """Fetch minimal usage history fields for multiple accounts in a single query.

        ``since`` is the global floor. ``cutoffs`` optionally tightens the
        lookback per account: callers whose accounts have different window
        lengths would otherwise widen the fetch to the longest window for
        every account and discard the surplus in Python. When
        ``per_account_row_cap`` is set on SQLite, ``_bulk_history_since_capped_sqlite``
        honors ``cutoffs``; the uncapped SQLite snapshot-cache path ignores
        ``cutoffs`` (its cache is keyed on the shared floor) where callers keep
        their own per-account trimming.

        ``per_account_row_cap`` additionally bounds each account's slice to
        its newest rows inside the cutoff (supported on both PostgreSQL and
        SQLite). Live snapshot ingestion appends usage rows per proxied request,
        so a busy account's 7-day window can hold tens of thousands of rows
        while the projection consumers (EWMA depletion, weekly-pace burn/smoothing)
        only read the recent tail. Each capped slice keeps oldest-first ordering.

        ``uncapped_recent_floor`` exempts rows at or after the given time
        from the row cap: every in-cutoff row newer than the floor is always
        returned, and the cap bounds only the older remainder. Consumers
        whose math weighs every sample in a fixed time window equally (the
        weekly-pace smoothing mean) pass their window start here so a
        write-rate burst can never silently truncate that window, while
        tail-weighted consumers (EWMA) stay covered by the cap alone.
        Honored whenever ``per_account_row_cap`` is set on PostgreSQL or SQLite.
        """
        if not account_ids:
            return {}
        bind = self._session.get_bind()
        dialect = bind.dialect.name if bind else "sqlite"
        sqlite_path = _sqlite_path_from_bind(bind) if dialect == "sqlite" else None
        if sqlite_path is not None:
            if per_account_row_cap is not None:
                return await to_thread.run_sync(
                    partial(
                        _bulk_history_since_capped_sqlite,
                        str(sqlite_path),
                        list(account_ids),
                        window,
                        since,
                        cutoffs=cutoffs,
                        per_account_row_cap=per_account_row_cap,
                        uncapped_recent_floor=uncapped_recent_floor,
                    )
                )
            return await to_thread.run_sync(
                _bulk_history_since_sqlite,
                str(sqlite_path),
                list(account_ids),
                window,
                since,
            )

        if per_account_row_cap is not None and dialect == "postgresql":
            return await self._bulk_history_since_capped_postgresql(
                account_ids,
                window,
                since,
                cutoffs=cutoffs,
                per_account_row_cap=per_account_row_cap,
                uncapped_recent_floor=uncapped_recent_floor,
            )

        if cutoffs:
            recency_clause = or_(
                *(
                    and_(
                        UsageHistory.account_id == account_id,
                        UsageHistory.recorded_at >= max(cutoffs.get(account_id, since), since),
                    )
                    for account_id in account_ids
                )
            )
        else:
            recency_clause = and_(
                UsageHistory.account_id.in_(account_ids),
                UsageHistory.recorded_at >= since,
            )
        stmt = (
            select(
                UsageHistory.id,
                UsageHistory.account_id,
                UsageHistory.used_percent,
                UsageHistory.recorded_at,
                UsageHistory.reset_at,
                UsageHistory.window_minutes,
            )
            .where(
                recency_clause,
                _window_clause(window),
                _real_usage_measurement_clause(),
            )
            .order_by(UsageHistory.account_id, UsageHistory.recorded_at.asc(), UsageHistory.id.asc())
        )
        result = await self._session.execute(stmt)
        grouped: dict[str, list[UsageHistorySnapshot]] = {}
        for id_, account_id, used_percent, recorded_at, reset_at, window_minutes in result.tuples():
            snapshot = UsageHistorySnapshot(
                id=int(id_),
                account_id=account_id,
                used_percent=float(used_percent),
                recorded_at=recorded_at,
                reset_at=float(reset_at) if reset_at is not None else None,
                window_minutes=int(window_minutes) if window_minutes is not None else None,
            )
            grouped.setdefault(account_id, []).append(snapshot)

        if per_account_row_cap is not None:
            capped_grouped: dict[str, list[UsageHistorySnapshot]] = {}
            for account_id, snapshots in grouped.items():
                if uncapped_recent_floor is None:
                    capped_grouped[account_id] = snapshots[-per_account_row_cap:] if per_account_row_cap > 0 else []
                else:
                    cutoff = max(cutoffs.get(account_id, since), since) if cutoffs else since
                    eff_floor = max(cutoff, uncapped_recent_floor)
                    recent = [s for s in snapshots if s.recorded_at >= eff_floor]
                    tail = [s for s in snapshots if s.recorded_at < eff_floor]
                    capped_tail = tail[-per_account_row_cap:] if per_account_row_cap > 0 else []
                    capped_grouped[account_id] = capped_tail + recent
            return capped_grouped

        return grouped

    async def _bulk_history_since_capped_postgresql(
        self,
        account_ids: list[str],
        window: str,
        since: datetime,
        *,
        cutoffs: dict[str, datetime] | None,
        per_account_row_cap: int,
        uncapped_recent_floor: datetime | None,
    ) -> dict[str, list[UsageHistorySnapshot]]:
        """Per-account newest-first capped fetch (PostgreSQL).

        One lateral top-N probe per account instead of one shared range scan:
        the probe descends idx_usage_window_account_time_covering (or its
        raw-window twin) backward and stops at the cap or the account's
        cutoff, whichever comes first, so the read never touches the bulk of
        a dense account's window. The OR-of-cutoffs shape this replaces
        returned every in-window row (hundreds of thousands on dense
        deployments) to Python only for the projection consumers to use the
        recent tail.

        With ``uncapped_recent_floor`` the probe splits into two disjoint
        branches over the same covering index: rows at or after the floor are
        returned in full (time-bounded, so still cheap), and the top-N cap
        applies only to rows between the cutoff and the floor. Snapshot
        ingestion writes per proxied request whenever the usage fingerprint
        moves, so a fixed row cap alone cannot guarantee it out-lasts a
        burst inside an equal-weight consumer window.
        """
        value_columns = [
            column("account_id", String()),
            column("cutoff", UsageHistory.recorded_at.type),
        ]
        if uncapped_recent_floor is not None:
            value_columns.append(column("uncapped_floor", UsageHistory.recorded_at.type))
        value_rows: list[tuple] = []
        for account_id in account_ids:
            cutoff = max(cutoffs.get(account_id, since), since) if cutoffs else since
            if uncapped_recent_floor is None:
                value_rows.append((account_id, cutoff))
            else:
                value_rows.append((account_id, cutoff, max(cutoff, uncapped_recent_floor)))
        account_cutoffs = values(*value_columns, name="account_cutoffs").data(value_rows)
        snapshot_columns = (
            UsageHistory.id,
            UsageHistory.account_id,
            UsageHistory.used_percent,
            UsageHistory.recorded_at,
            UsageHistory.reset_at,
            UsageHistory.window_minutes,
        )
        capped_tail = (
            select(*snapshot_columns)
            .where(
                UsageHistory.account_id == account_cutoffs.c.account_id,
                UsageHistory.recorded_at >= account_cutoffs.c.cutoff,
                *(
                    (UsageHistory.recorded_at < account_cutoffs.c.uncapped_floor,)
                    if uncapped_recent_floor is not None
                    else ()
                ),
                _window_clause(window),
                _real_usage_measurement_clause(),
            )
            .order_by(UsageHistory.recorded_at.desc(), UsageHistory.id.desc())
            .limit(per_account_row_cap)
            .correlate(account_cutoffs)
        )
        if uncapped_recent_floor is not None:
            uncapped_recent = (
                select(*snapshot_columns)
                .where(
                    UsageHistory.account_id == account_cutoffs.c.account_id,
                    UsageHistory.recorded_at >= account_cutoffs.c.uncapped_floor,
                    _window_clause(window),
                    _real_usage_measurement_clause(),
                )
                .correlate(account_cutoffs)
            )
            recent = union_all(uncapped_recent, capped_tail).lateral("recent")
        else:
            recent = capped_tail.lateral("recent")
        stmt = select(recent).select_from(account_cutoffs.join(recent, true()))
        result = await self._session.execute(stmt)
        grouped: dict[str, list[UsageHistorySnapshot]] = {}
        # Positional unpacking: Row attribute lookups dominated the per-row
        # cost of this loop on dense deployments (dashboard polls hydrate
        # thousands of rows per call). Column order follows snapshot_columns.
        for id_, account_id, used_percent, recorded_at, reset_at, window_minutes in result.tuples():
            snapshot = UsageHistorySnapshot(
                id=int(id_),
                account_id=account_id,
                used_percent=float(used_percent),
                recorded_at=recorded_at,
                reset_at=float(reset_at) if reset_at is not None else None,
                window_minutes=int(window_minutes) if window_minutes is not None else None,
            )
            grouped.setdefault(account_id, []).append(snapshot)
        for snapshots in grouped.values():
            snapshots.sort(key=lambda snapshot: (snapshot.recorded_at, snapshot.id))
        return grouped

    async def trends_by_bucket(
        self,
        since: datetime,
        bucket_seconds: int = 21600,
        window: str | None = None,
        account_id: str | None = None,
    ) -> list[UsageTrendBucket]:
        bind = self._session.get_bind()
        dialect = bind.dialect.name if bind else "sqlite"
        if dialect == "postgresql":
            bucket_expr = func.floor(func.extract("epoch", UsageHistory.recorded_at) / bucket_seconds) * bucket_seconds
        else:
            epoch_col = sqlalchemy_cast(func.strftime("%s", UsageHistory.recorded_at), Integer)
            bucket_expr = sqlalchemy_cast(epoch_col / bucket_seconds, Integer) * bucket_seconds
        bucket_col = bucket_expr.label("bucket_epoch")

        conditions: list = [
            UsageHistory.recorded_at >= since,
            _real_usage_measurement_clause(),
        ]
        if window:
            conditions.append(_window_clause(window))
        if account_id:
            conditions.append(UsageHistory.account_id == account_id)

        window_expr = _normalized_window_expr()
        if dialect == "sqlite":
            base_rows = (
                select(
                    bucket_col,
                    UsageHistory.id.label("usage_id"),
                    UsageHistory.account_id.label("account_id"),
                    window_expr.label("window"),
                    UsageHistory.used_percent.label("used_percent"),
                    UsageHistory.recorded_at.label("recorded_at"),
                )
                .where(*conditions)
                .subquery()
            )

            aggregate_rows = (
                select(
                    base_rows.c.bucket_epoch,
                    base_rows.c.account_id,
                    base_rows.c.window,
                    func.avg(base_rows.c.used_percent).label("avg_used_percent"),
                    func.count(base_rows.c.usage_id).label("samples"),
                    func.max(base_rows.c.recorded_at).label("max_recorded_at"),
                )
                .group_by(
                    base_rows.c.bucket_epoch,
                    base_rows.c.account_id,
                    base_rows.c.window,
                )
                .subquery()
            )

            latest_ids = (
                select(
                    aggregate_rows.c.bucket_epoch,
                    aggregate_rows.c.account_id,
                    aggregate_rows.c.window,
                    func.max(base_rows.c.usage_id).label("usage_id"),
                )
                .join(
                    base_rows,
                    and_(
                        base_rows.c.bucket_epoch == aggregate_rows.c.bucket_epoch,
                        base_rows.c.account_id == aggregate_rows.c.account_id,
                        base_rows.c.window == aggregate_rows.c.window,
                        base_rows.c.recorded_at == aggregate_rows.c.max_recorded_at,
                    ),
                )
                .group_by(
                    aggregate_rows.c.bucket_epoch,
                    aggregate_rows.c.account_id,
                    aggregate_rows.c.window,
                )
                .subquery()
            )

            stmt = (
                select(
                    aggregate_rows.c.bucket_epoch,
                    aggregate_rows.c.account_id,
                    aggregate_rows.c.window,
                    aggregate_rows.c.avg_used_percent,
                    aggregate_rows.c.samples,
                    UsageHistory.reset_at,
                    UsageHistory.window_minutes,
                    UsageHistory.recorded_at,
                )
                .join(
                    latest_ids,
                    and_(
                        latest_ids.c.bucket_epoch == aggregate_rows.c.bucket_epoch,
                        latest_ids.c.account_id == aggregate_rows.c.account_id,
                        latest_ids.c.window == aggregate_rows.c.window,
                    ),
                )
                .join(UsageHistory, UsageHistory.id == latest_ids.c.usage_id)
                .order_by(aggregate_rows.c.bucket_epoch)
            )
        else:
            base_rows = (
                select(
                    bucket_col,
                    UsageHistory.id.label("usage_id"),
                    UsageHistory.account_id.label("account_id"),
                    window_expr.label("window"),
                    UsageHistory.used_percent.label("used_percent"),
                    UsageHistory.reset_at.label("reset_at"),
                    UsageHistory.window_minutes.label("window_minutes"),
                    UsageHistory.recorded_at.label("recorded_at"),
                )
                .where(*conditions)
                .subquery()
            )

            aggregate_rows = (
                select(
                    base_rows.c.bucket_epoch,
                    base_rows.c.account_id,
                    base_rows.c.window,
                    func.avg(base_rows.c.used_percent).label("avg_used_percent"),
                    func.count(base_rows.c.usage_id).label("samples"),
                )
                .group_by(
                    base_rows.c.bucket_epoch,
                    base_rows.c.account_id,
                    base_rows.c.window,
                )
                .subquery()
            )

            latest_rows = select(
                base_rows.c.bucket_epoch,
                base_rows.c.account_id,
                base_rows.c.window,
                base_rows.c.reset_at,
                base_rows.c.window_minutes,
                base_rows.c.recorded_at,
                func.row_number()
                .over(
                    partition_by=(base_rows.c.bucket_epoch, base_rows.c.account_id, base_rows.c.window),
                    order_by=(base_rows.c.recorded_at.desc(), base_rows.c.usage_id.desc()),
                )
                .label("row_number"),
            ).subquery()

            stmt = (
                select(
                    aggregate_rows.c.bucket_epoch,
                    aggregate_rows.c.account_id,
                    aggregate_rows.c.window,
                    aggregate_rows.c.avg_used_percent,
                    aggregate_rows.c.samples,
                    latest_rows.c.reset_at,
                    latest_rows.c.window_minutes,
                    latest_rows.c.recorded_at,
                )
                .join(
                    latest_rows,
                    and_(
                        latest_rows.c.bucket_epoch == aggregate_rows.c.bucket_epoch,
                        latest_rows.c.account_id == aggregate_rows.c.account_id,
                        latest_rows.c.window == aggregate_rows.c.window,
                        latest_rows.c.row_number == 1,
                    ),
                )
                .order_by(aggregate_rows.c.bucket_epoch)
            )

        result = await self._session.execute(stmt)
        return [
            UsageTrendBucket(
                bucket_epoch=int(row.bucket_epoch),
                account_id=row.account_id,
                window=row.window,
                avg_used_percent=float(row.avg_used_percent) if row.avg_used_percent is not None else 0.0,
                samples=int(row.samples),
                reset_at=int(row.reset_at) if row.reset_at is not None else None,
                window_minutes=int(row.window_minutes) if row.window_minutes is not None else None,
                recorded_at=row.recorded_at,
            )
            for row in result.all()
        ]

    async def latest_window_minutes(self, window: str) -> int | None:
        conditions = _window_clause(window)
        result = await self._session.execute(select(func.max(UsageHistory.window_minutes)).where(conditions))
        value = result.scalar_one_or_none()
        return int(value) if value is not None else None


class AdditionalUsageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_entry(
        self,
        account_id: str,
        limit_name: str,
        metered_feature: str,
        window: str,
        used_percent: float,
        reset_at: int | None = None,
        window_minutes: int | None = None,
        recorded_at: datetime | None = None,
        quota_key: str | None = None,
    ) -> None:
        effective_quota_key = _resolve_additional_quota_key(
            quota_key=quota_key,
            limit_name=limit_name,
            metered_feature=metered_feature,
        )
        if effective_quota_key is None:
            raise ValueError("additional usage quota_key could not be determined")
        entry = AdditionalUsageHistory(
            account_id=account_id,
            quota_key=effective_quota_key,
            limit_name=limit_name,
            metered_feature=metered_feature,
            window=window,
            used_percent=used_percent,
            reset_at=reset_at,
            window_minutes=window_minutes,
            recorded_at=recorded_at or utcnow(),
        )
        async with sqlite_writer_section():
            # Telemetry write: this transaction only appends one
            # additional-usage-history row, so its commit may skip the
            # synchronous WAL flush.
            await relax_commit_durability(self._session)
            self._session.add(entry)
            await self._session.commit()

    async def delete_for_account(self, account_id: str) -> None:
        stmt = delete(AdditionalUsageHistory).where(AdditionalUsageHistory.account_id == account_id)
        async with sqlite_writer_section():
            await self._session.execute(stmt)
            await self._session.commit()

    async def delete_for_account_and_quota_key(self, account_id: str, quota_key: str) -> None:
        scope = _resolve_additional_quota_query_scope(quota_key=quota_key)
        if scope is None:
            raise ValueError("additional usage quota_key could not be determined")
        stmt = delete(AdditionalUsageHistory).where(
            AdditionalUsageHistory.account_id == account_id,
            _additional_quota_match_clause(scope),
        )
        async with sqlite_writer_section():
            await self._session.execute(stmt)
            await self._session.commit()

    async def delete_for_account_and_limit(self, account_id: str, limit_name: str) -> None:
        await self.delete_for_account_and_quota_key(account_id, limit_name)

    async def delete_for_account_quota_key_window(
        self,
        account_id: str,
        quota_key: str,
        window: str,
    ) -> None:
        scope = _resolve_additional_quota_query_scope(quota_key=quota_key)
        if scope is None:
            raise ValueError("additional usage quota_key could not be determined")
        stmt = delete(AdditionalUsageHistory).where(
            AdditionalUsageHistory.account_id == account_id,
            _additional_quota_match_clause(scope),
            AdditionalUsageHistory.window == window,
        )
        async with sqlite_writer_section():
            await self._session.execute(stmt)
            await self._session.commit()

    async def delete_for_account_limit_window(
        self,
        account_id: str,
        limit_name: str,
        window: str,
    ) -> None:
        await self.delete_for_account_quota_key_window(account_id, limit_name, window)

    async def latest_by_account(
        self,
        quota_key: str | None = None,
        window: str | None = None,
        *,
        limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> dict[str, AdditionalUsageHistory]:
        """Returns the latest effective entry per account for a canonical quota key + window."""
        scope = _resolve_additional_quota_query_scope(
            quota_key=quota_key,
            limit_name=limit_name,
        )
        if scope is None or window is None:
            raise ValueError("quota_key/limit_name and window are required")
        bind = self._session.get_bind()
        dialect = bind.dialect.name if bind else "sqlite"
        if account_ids is not None:
            account_ids = list(account_ids)
            if not account_ids:
                return {}
        if dialect == "postgresql":
            # Correlated top-1 probes per (account × match value) instead of
            # DISTINCT ON: the scan shape costs one btree descent per probe
            # (ix_additional_usage_quota_window_latest for canonical values,
            # the lower(...) alias twins for registry aliases), so the read
            # scales with the candidate account count rather than with how
            # many history rows the quota key has accumulated. Merging the
            # per-value winners under the same (recorded_at, used_percent,
            # id) ordering reproduces the DISTINCT ON result exactly.
            probe_targets: list[tuple[Any, str]] = [
                (AdditionalUsageHistory.quota_key, value)
                for value in sorted(scope.quota_key_match_values or {scope.quota_key})
            ]
            probe_targets.extend(
                (func.lower(AdditionalUsageHistory.limit_name), value)
                for value in sorted(scope.limit_name_match_values)
            )
            probe_targets.extend(
                (func.lower(AdditionalUsageHistory.metered_feature), value)
                for value in sorted(scope.metered_feature_match_values)
            )
            acct_stmt = select(Account.id)
            if account_ids is not None:
                acct_stmt = acct_stmt.where(Account.id.in_(account_ids))
            acct_subq = acct_stmt.subquery("accts")
            entries: dict[str, AdditionalUsageHistory] = {}
            for column_expr, value in probe_targets:
                lateral_conditions = [
                    AdditionalUsageHistory.account_id == acct_subq.c.id,
                    AdditionalUsageHistory.window == window,
                    column_expr == value,
                ]
                if since is not None:
                    lateral_conditions.append(AdditionalUsageHistory.recorded_at >= since)
                lateral = (
                    select(AdditionalUsageHistory.id)
                    .where(*lateral_conditions)
                    .order_by(
                        AdditionalUsageHistory.recorded_at.desc(),
                        AdditionalUsageHistory.used_percent.desc(),
                        AdditionalUsageHistory.id.desc(),
                    )
                    .limit(1)
                    .correlate(acct_subq)
                    .lateral("latest")
                )
                id_query = (
                    select(lateral.c.id)
                    .select_from(acct_subq.outerjoin(lateral, true()))
                    .where(lateral.c.id.is_not(None))
                )
                stmt = select(AdditionalUsageHistory).where(AdditionalUsageHistory.id.in_(id_query))
                result = await self._session.execute(stmt)
                _merge_latest_additional_usage_entries(entries, result.scalars().all())
            # Probe/plan order is not deterministic; callers pick response
            # metadata from the first entry, so restore the account order
            # the DISTINCT ON shape used to guarantee.
            return {account_id: entries[account_id] for account_id in sorted(entries)}

        if dialect == "sqlite":
            return await self._latest_by_scope_sqlite_probes(
                scope,
                window,
                account_ids=account_ids,
                since=since,
            )

        conditions = [
            _additional_quota_match_clause(scope),
            AdditionalUsageHistory.window == window,
        ]
        if account_ids is not None:
            conditions.append(AdditionalUsageHistory.account_id.in_(account_ids))
        if since is not None:
            conditions.append(AdditionalUsageHistory.recorded_at >= since)
        subq = (
            select(
                AdditionalUsageHistory.id.label("usage_id"),
                func.row_number()
                .over(
                    partition_by=AdditionalUsageHistory.account_id,
                    order_by=(
                        AdditionalUsageHistory.recorded_at.desc(),
                        AdditionalUsageHistory.used_percent.desc(),
                        AdditionalUsageHistory.id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(*conditions)
            .subquery()
        )
        stmt = (
            select(AdditionalUsageHistory)
            .join(subq, AdditionalUsageHistory.id == subq.c.usage_id)
            .where(subq.c.row_number == 1)
        )
        result = await self._session.execute(stmt)
        return {entry.account_id: entry for entry in result.scalars().all()}

    async def _latest_by_scope_sqlite_probes(
        self,
        scope: AdditionalQuotaQueryScope,
        window: str,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> dict[str, AdditionalUsageHistory]:
        account_values = list(account_ids) if account_ids is not None else None
        if account_values is not None and not account_values:
            return {}
        account_stmt = select(AdditionalUsageHistory.account_id).where(
            _additional_quota_match_clause(scope),
            AdditionalUsageHistory.window == window,
        )
        if account_values is not None:
            account_stmt = account_stmt.where(AdditionalUsageHistory.account_id.in_(account_values))
        if since is not None:
            account_stmt = account_stmt.where(AdditionalUsageHistory.recorded_at >= since)
        account_result = await self._session.execute(account_stmt.distinct())
        latest: dict[str, AdditionalUsageHistory] = {}
        for account_id in account_result.scalars().all():
            latest_stmt = (
                select(AdditionalUsageHistory)
                .where(
                    AdditionalUsageHistory.account_id == account_id,
                    _additional_quota_match_clause(scope),
                    AdditionalUsageHistory.window == window,
                )
                .order_by(
                    AdditionalUsageHistory.recorded_at.desc(),
                    AdditionalUsageHistory.used_percent.desc(),
                    AdditionalUsageHistory.id.desc(),
                )
                .limit(1)
            )
            if since is not None:
                latest_stmt = latest_stmt.where(AdditionalUsageHistory.recorded_at >= since)
            row_result = await self._session.execute(latest_stmt)
            entry = row_result.scalar_one_or_none()
            if entry is not None:
                latest[entry.account_id] = entry
        return latest

    async def latest_by_quota_key(
        self,
        quota_key: str,
        window: str,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> dict[str, AdditionalUsageHistory]:
        bind = self._session.get_bind()
        dialect = bind.dialect.name if bind else "sqlite"
        if dialect == "sqlite":
            scope = _resolve_additional_quota_query_scope(quota_key=quota_key)
            if scope is None:
                raise ValueError("quota_key and window are required")
            return await self._latest_by_scope_sqlite_probes(
                scope,
                window,
                account_ids=account_ids,
                since=since,
            )
        return await self.latest_by_account(
            quota_key=quota_key,
            window=window,
            account_ids=account_ids,
            since=since,
        )

    async def list_quota_keys(
        self,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> list[str]:
        bind = self._session.get_bind()
        dialect = bind.dialect.name if bind else "sqlite"
        if dialect == "postgresql" and since is None:
            label_rows = await self._distinct_label_tuples_postgres(account_ids=account_ids)
        else:
            stmt = select(
                AdditionalUsageHistory.quota_key,
                AdditionalUsageHistory.limit_name,
                AdditionalUsageHistory.metered_feature,
            ).distinct()
            if account_ids is not None:
                stmt = stmt.where(AdditionalUsageHistory.account_id.in_(account_ids))
            if since is not None:
                stmt = stmt.where(AdditionalUsageHistory.recorded_at >= since)
            result = await self._session.execute(stmt)
            label_rows = [(row[0], row[1], row[2]) for row in result.all()]
        resolved_keys = {
            resolved_key
            for quota_key_value, limit_name_value, metered_feature_value in label_rows
            if (
                resolved_key := canonicalize_additional_quota_key(
                    quota_key=quota_key_value,
                    limit_name=limit_name_value,
                    metered_feature=metered_feature_value,
                )
            )
            is not None
        }
        return sorted(resolved_keys)

    async def _distinct_label_tuples_postgres(
        self,
        *,
        account_ids: Collection[str] | None = None,
    ) -> list[tuple[str, str, str]]:
        """Loose-index-scan emulation for the distinct label listing.

        PostgreSQL has no native loose index scan, so a plain ``DISTINCT``
        over the label columns reads every history row. Row-value comparison
        probes over ``ix_additional_usage_distinct_labels`` instead step
        through the distinct ``(account_id, quota_key, limit_name,
        metered_feature)`` tuples — one btree descent per distinct tuple
        (the request-log facet listing emulates the same skip scan). Each
        probe is strictly ascending, so the walk terminates after the last
        distinct tuple.
        """
        columns = (
            AdditionalUsageHistory.account_id,
            AdditionalUsageHistory.quota_key,
            AdditionalUsageHistory.limit_name,
            AdditionalUsageHistory.metered_feature,
        )
        ordered = tuple_(*columns)
        labels: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        cursor: tuple[str, str, str, str] | None = None
        while True:
            stmt = select(*columns)
            if account_ids is not None:
                stmt = stmt.where(AdditionalUsageHistory.account_id.in_(account_ids))
            if cursor is not None:
                stmt = stmt.where(ordered > cursor)
            stmt = stmt.order_by(*(column.asc() for column in columns)).limit(1)
            row = (await self._session.execute(stmt)).first()
            if row is None:
                return labels
            cursor = (row[0], row[1], row[2], row[3])
            label = (row[1], row[2], row[3])
            if label not in seen:
                seen.add(label)
                labels.append(label)

    async def list_limit_names(
        self,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> list[str]:
        return await self.list_quota_keys(account_ids=account_ids, since=since)

    async def history_since(
        self,
        account_id: str,
        quota_key: str | None = None,
        window: str | None = None,
        since: datetime | None = None,
        *,
        limit_name: str | None = None,
    ) -> list[AdditionalUsageHistory]:
        """Returns time-series entries for EWMA computation."""
        scope = _resolve_additional_quota_query_scope(
            quota_key=quota_key,
            limit_name=limit_name,
        )
        if scope is None or window is None or since is None:
            raise ValueError("account_id, quota_key/limit_name, window, and since are required")
        stmt = (
            select(AdditionalUsageHistory)
            .where(
                AdditionalUsageHistory.account_id == account_id,
                _additional_quota_match_clause(scope),
                AdditionalUsageHistory.window == window,
                AdditionalUsageHistory.recorded_at >= since,
            )
            .order_by(AdditionalUsageHistory.recorded_at.asc())
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def latest_recorded_at_for_account(self, account_id: str) -> datetime | None:
        """Return the most recent recorded_at for any additional usage entry of this account."""
        stmt = select(func.max(AdditionalUsageHistory.recorded_at)).where(
            AdditionalUsageHistory.account_id == account_id
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def latest_recorded_at(self) -> datetime | None:
        """Return the most recent recorded_at across all additional usage entries."""
        stmt = select(func.max(AdditionalUsageHistory.recorded_at))
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()
