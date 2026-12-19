"""Preserve API-key credit fractions without changing public whole-credit units.

Pause every application writer for upgrade/downgrade: old processes use whole
credits in these columns. Downgrade discards fractions accumulated afterward.
"""

from alembic import op
from sqlalchemy import Column, String, inspect, text
from sqlalchemy.engine import Connection

from app.db.dialect_sql import is_mysql

revision = "20261219_000000_scale_api_key_credit_counters"
down_revision = "20261218_000000_merge_context_and_subscription_heads"
branch_labels = None
depends_on = None

# Historical storage contract: do not import mutable application constants.
_SCALE = 100_000_000
_MAX_WHOLE = (2**63 - 1) // _SCALE
_COUNTERS = (
    ("api_key_limits", ("max_value", "current_value")),
    ("api_key_usage_reservation_items", ("reserved_delta", "actual_delta")),
)
_MYSQL_JOURNAL = "_codex_lb_credit_scale_20261219"


def _has_credit_tier(connection: Connection) -> bool:
    return any(
        column["name"] == "credit_service_tier"
        for column in inspect(connection).get_columns("api_key_usage_reservations")
    )


def _validate_unscaled_counters(connection: Connection) -> None:
    pending_credit_reservation = connection.execute(
        text(
            "SELECT 1 FROM api_key_usage_reservations AS reservation "
            "JOIN api_key_usage_reservation_items AS item ON item.reservation_id = reservation.id "
            "WHERE reservation.status IN ('reserved', 'settling') AND item.limit_type = 'credits' LIMIT 1"
        )
    ).first()
    if pending_credit_reservation:
        raise RuntimeError(
            "Finish or release pending API-key credit reservations with the legacy application before upgrading"
        )

    # Check every table before any conversion; SQLite multiplication otherwise
    # promotes overflowing integers to imprecise REAL values.
    for table, columns in _COUNTERS:
        unsafe = " OR ".join(f"{column} < 0 OR {column} > {_MAX_WHOLE}" for column in columns)
        query = text(f"SELECT 1 FROM {table} WHERE limit_type = 'credits' AND ({unsafe}) LIMIT 1")
        if connection.execute(query).first():
            raise RuntimeError("API-key credit counters exceed the fixed-point storage range")


def _convert_counters(connection: Connection, *, upgrade: bool, mysql: bool) -> None:
    for table, columns in _COUNTERS:
        if upgrade:
            assignments = ", ".join(f"{column} = {column} * {_SCALE}" for column in columns)
        elif mysql:
            # MySQL's DIV keeps BIGINT arithmetic exact and truncates fractions.
            assignments = ", ".join(f"{column} = {column} DIV {_SCALE}" for column in columns)
        else:
            assignments = ", ".join(f"{column} = CAST({column} / {_SCALE} AS BIGINT)" for column in columns)
        connection.execute(text(f"UPDATE {table} SET {assignments} WHERE limit_type = 'credits'"))


def _mysql_journal_mode(connection: Connection) -> str | None:
    return connection.execute(text(f"SELECT units FROM {_MYSQL_JOURNAL} WHERE id = 1")).scalar_one_or_none()


def _mysql_convert(connection: Connection, *, upgrade: bool) -> None:
    # MySQL commits the DML before attempting ALTER TABLE, even if the ALTER
    # fails. Commit the replay marker with the DML, not with the later ALTER.
    expected_mode = "scaled" if upgrade else "whole"
    journal_exists = inspect(connection).has_table(_MYSQL_JOURNAL)
    if journal_exists:
        mode = _mysql_journal_mode(connection)
        if mode == expected_mode:
            return
        if mode is not None:
            raise RuntimeError("Finish the interrupted credit-counter migration before reversing direction")
    if upgrade:
        _validate_unscaled_counters(connection)
    if not journal_exists:
        connection.execute(
            text(f"CREATE TABLE {_MYSQL_JOURNAL} (id INTEGER PRIMARY KEY, units VARCHAR(8) NOT NULL) ENGINE=InnoDB")
        )
    tables = connection.execute(
        text(
            "SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN (:limits, :items, :journal)"
        ),
        {"limits": _COUNTERS[0][0], "items": _COUNTERS[1][0], "journal": _MYSQL_JOURNAL},
    ).all()
    if len(tables) != 3 or any(engine != "InnoDB" for _, engine in tables):
        raise RuntimeError("API-key credit conversion requires transactional InnoDB tables")
    with connection.begin_nested():
        _convert_counters(connection, upgrade=upgrade, mysql=True)
        connection.execute(
            text(f"INSERT INTO {_MYSQL_JOURNAL} (id, units) VALUES (1, :units)"), {"units": expected_mode}
        )


def _clear_mysql_journal(connection: Connection, completed_units: str) -> None:
    if not inspect(connection).has_table(_MYSQL_JOURNAL):
        return
    if _mysql_journal_mode(connection) != completed_units:
        raise RuntimeError("Unexpected credit-counter conversion journal; finish the original migration")
    connection.execute(text(f"DROP TABLE {_MYSQL_JOURNAL}"))


def upgrade() -> None:
    connection = op.get_bind()
    mysql = is_mysql(connection.dialect.name)
    if not _has_credit_tier(connection):
        if mysql:
            _mysql_convert(connection, upgrade=True)
        else:
            _validate_unscaled_counters(connection)
            _convert_counters(connection, upgrade=True, mysql=False)
        # On SQLite and PostgreSQL the last column change and DML share the transaction.
        op.add_column("api_key_usage_reservations", Column("credit_service_tier", String(), nullable=True))
    if mysql:
        _clear_mysql_journal(connection, "scaled")


def downgrade() -> None:
    connection = op.get_bind()
    mysql = is_mysql(connection.dialect.name)
    if _has_credit_tier(connection):
        if mysql:
            _mysql_convert(connection, upgrade=False)
        else:
            _convert_counters(connection, upgrade=False, mysql=False)
        op.drop_column("api_key_usage_reservations", "credit_service_tier")
    if mysql:
        _clear_mysql_journal(connection, "whole")
