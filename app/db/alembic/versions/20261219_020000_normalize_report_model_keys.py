"""Normalize permanent report names without narrowing another key dimension.

Retained measures, not raw logs, are the migration source. This schema change
requires coordinated application/writer replacement; old report writers cannot
share the new report key. MySQL downgrade refuses populated affected tables
rather than narrowing accepted data or restoring insensitive key collisions.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import Connection

revision = "20261219_020000_normalize_report_model_keys"
down_revision = "20261219_010000_merge_mysql_credit_heads"
branch_labels = None
depends_on = None

_REPORTS = "request_report_hourly_rollups"
_MODELS = "request_report_models"
_MODEL_FK = "fk_report_hourly_model"
_REFLECTED_MODEL_FK = f"fk_{_REPORTS}_model_id"
_KEYS = ("bucket_epoch", "account_id", "api_key_id", "model", "useragent_group", "conversation_id")
# Frozen runtime columns; historical migration heuristics deliberately stay put.
_MODEL_TABLES = (
    ("request_usage_hourly_rollups", False),
    ("request_demand_quarter_rollups", False),
    ("request_logs", False),
    ("account_limit_warmups", False),
    ("api_key_usage_reservations", False),
    ("automation_jobs", False),
    ("automation_runs", True),
    ("quota_window_observations", True),
    ("http_bridge_sessions", True),
    ("http_bridge_recovery_attempts", True),
    ("http_bridge_operations", True),
)


def _mysql(bind: Connection) -> bool:
    return bind.dialect.name in ("mysql", "mariadb")


def _models(bind: Connection) -> sa.Table:
    return sa.Table(_MODELS, sa.MetaData(), autoload_with=bind)


def _replace_key(bind: Connection, *, normalized: bool) -> None:
    inspector = sa.inspect(bind)
    old_pk = inspector.get_pk_constraint(_REPORTS)["name"] or f"pk_{_REPORTS}"
    model_fk = None
    if not normalized:
        [foreign_key] = [
            fk
            for fk in inspector.get_foreign_keys(_REPORTS)
            if fk["constrained_columns"] == ["model_id"]
            and fk["referred_table"] == _MODELS
            and fk["referred_columns"] == ["id"]
        ]
        # Older metadata-created databases may use a server-assigned name or
        # an unnamed SQLite foreign key. Name the latter during batch reflection.
        model_fk = foreign_key["name"] or _REFLECTED_MODEL_FK
    with op.batch_alter_table(
        _REPORTS, naming_convention={"pk": "pk_%(table_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s"}
    ) as batch:
        if model_fk is not None:
            batch.drop_constraint(model_fk, type_="foreignkey")
        batch.drop_constraint(old_pk, type_="primary")
        batch.drop_column("model" if normalized else "model_id")
        batch.alter_column(
            "model_id" if normalized else "model",
            existing_type=sa.BigInteger() if normalized else sa.String(64) if _mysql(bind) else sa.String(),
            nullable=False,
        )
        batch.create_primary_key(
            f"pk_{_REPORTS}", ["model_id" if key == "model" and normalized else key for key in _KEYS]
        )
        if normalized:
            batch.create_foreign_key(_MODEL_FK, _MODELS, ["model_id"], ["id"])


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_MODELS):
        op.create_table(
            _MODELS,
            sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True),
            sa.Column(
                "model",
                sa.String().with_variant(mysql.VARBINARY(1020), "mysql", "mariadb"),
                nullable=False,
                unique=True,
            ),
        )
    columns = {column["name"] for column in inspector.get_columns(_REPORTS)}
    if "model" in columns:
        models = _models(bind)
        reports = sa.Table(_REPORTS, sa.MetaData(), autoload_with=bind)
        source_model = sa.cast(reports.c.model, mysql.BINARY()) if _mysql(bind) else reports.c.model
        names = sa.select(source_model.label("model")).distinct().where(reports.c.model.is_not(None))
        if _mysql(bind):
            stmt = mysql.insert(models).from_select(["model"], names).on_duplicate_key_update(model=models.c.model)
        elif bind.dialect.name == "postgresql":
            stmt = (
                postgresql.insert(models).from_select(["model"], names).on_conflict_do_nothing(index_elements=["model"])
            )
        else:
            stmt = sqlite.insert(models).from_select(["model"], names).on_conflict_do_nothing(index_elements=["model"])
        bind.execute(stmt)
        if "model_id" not in columns:
            op.add_column(_REPORTS, sa.Column("model_id", sa.BigInteger(), nullable=True))
        reports = sa.Table(_REPORTS, sa.MetaData(), autoload_with=bind)
        lookup_model = sa.cast(reports.c.model, mysql.BINARY()) if _mysql(bind) else reports.c.model
        lookup = sa.select(models.c.id).where(models.c.model == lookup_model).scalar_subquery()
        bind.execute(sa.update(reports).where(reports.c.model_id.is_(None)).values(model_id=lookup))
        if bind.scalar(sa.select(sa.func.count()).select_from(reports).where(reports.c.model_id.is_(None))):
            raise RuntimeError("Report-model backfill did not resolve every retained row")
        _replace_key(bind, normalized=True)
    if _mysql(bind):
        for table, nullable in _MODEL_TABLES:
            null_sql = "NULL" if nullable else "NOT NULL"
            bind.execute(sa.text(f"ALTER TABLE `{table}` MODIFY COLUMN `model` VARBINARY(1020) {null_sql}"))


def downgrade() -> None:
    bind = op.get_bind()
    if _mysql(bind):
        for table, _ in (*_MODEL_TABLES, (_REPORTS, False)):
            if bind.scalar(sa.text(f"SELECT COUNT(*) FROM `{table}`")):
                raise RuntimeError("Populated MySQL model storage is forward-only; restore a coordinated backup")
    models = _models(bind)
    reports = sa.Table(_REPORTS, sa.MetaData(), autoload_with=bind)
    op.add_column(_REPORTS, sa.Column("model", sa.String(64) if _mysql(bind) else sa.String(), nullable=True))
    reports = sa.Table(_REPORTS, sa.MetaData(), autoload_with=bind)
    lookup = sa.select(models.c.model).where(models.c.id == reports.c.model_id).scalar_subquery()
    bind.execute(sa.update(reports).values(model=lookup))
    _replace_key(bind, normalized=False)
    op.drop_table(_MODELS)
    if _mysql(bind):
        for table, nullable in _MODEL_TABLES:
            null_sql = "NULL" if nullable else "NOT NULL"
            bind.execute(sa.text(f"ALTER TABLE `{table}` MODIFY COLUMN `model` VARCHAR(64) {null_sql}"))
