from __future__ import annotations

import os
import sqlite3
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from alembic.config import Config
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

import app.db.sqlite_utils as sqlite_utils
from app.db.migrate import _build_alembic_config
from app.db.migration_url import to_sync_database_url
from app.db.sqlite_utils import (
    normalize_sqlite_url,
    sqlalchemy_sqlite_url,
    sqlite_db_path_from_sqlalchemy_url,
    sqlite_db_path_from_url,
)
from app.modules.usage.repository import UsageRepository

# The shape SQLAlchemy's `URL.render_as_string()` produces for the Windows
# default SQLite path `C:\Users\me\.codex-lb\store.db` on a platform that
# percent-encodes backslashes (the exact string that reaches
# `sqlite_db_path_from_url` and `_build_alembic_config` at runtime on Windows,
# and the shape CI reproduces on Linux). Using the encoded form directly keeps
# the regression test platform-independent.
ENCODED_WINDOWS_URL = "sqlite:///C%3A%5CUsers%5Cme%5C.codex-lb%5Cstore.db"
DECODED_WINDOWS_PATH = r"C:\Users\me\.codex-lb\store.db"


def _encoded_windows_sqlite_url_for_path(path: Path) -> str:
    return "sqlite:///" + urllib.parse.quote(str(path), safe="")


def _dashboard_fixture_path_and_url(tmp_path: Path) -> tuple[Path, str]:
    if os.name == "nt":
        decoded_db_path = tmp_path / "store.db"
        return decoded_db_path, _encoded_windows_sqlite_url_for_path(decoded_db_path)
    return Path(DECODED_WINDOWS_PATH), ENCODED_WINDOWS_URL


class TestSqlitePathFromUrlWindows:
    """Regression: ``sqlite_db_path_from_url`` must percent-decode the path.

    Before the fix, the literal ``C%3A%5CUsers%5C...`` reached
    ``sqlite3.connect()``, which either failed with "unable to open database
    file" or created a stray 0-byte database next to the CWD, breaking
    ``/api/accounts`` and ``/api/dashboard/overview`` with
    ``no such table: accounts`` while ``/health`` stayed 200.
    """

    def test_decodes_percent_encoded_windows_path(self) -> None:
        path = sqlite_db_path_from_url(ENCODED_WINDOWS_URL)
        assert path is not None
        # the real filesystem path is returned, not the percent-escaped literal
        assert str(path) == DECODED_WINDOWS_PATH

    def test_memory_database_returns_none(self) -> None:
        assert sqlite_db_path_from_url("sqlite+aiosqlite:///:memory:") is None

    @pytest.mark.parametrize(
        "url",
        [
            "sqlite+aiosqlite:///file:shared?mode=memory&cache=shared&uri=true",
            "sqlite:///file:shared?uri=true&cache=shared&mode=memory",
            "sqlite+aiosqlite:///file::memory:?cache=shared&uri=true",
        ],
    )
    def test_uri_memory_database_returns_none(self, url: str) -> None:
        """URI-mode memory databases must not receive file sidecars."""
        assert sqlite_db_path_from_url(url) is None

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "sqlite+aiosqlite:///file:shared?mode=rwc&uri=true",
                Path("shared"),
            ),
            (
                "sqlite+aiosqlite:///file:/tmp/store.db?mode=rwc&uri=true",
                Path("/tmp/store.db"),
            ),
            (
                "sqlite+aiosqlite:///file:/tmp/codex%20lb/store.db?mode=rwc&uri=true",
                Path("/tmp/codex lb/store.db"),
            ),
        ],
    )
    def test_uri_file_database_resolves_actual_filesystem_path(self, url: str, expected: Path) -> None:
        """URI-mode file databases need sidecars beside SQLite's real file."""
        assert sqlite_db_path_from_url(url) == expected

    def test_file_uri_without_uri_mode_keeps_literal_path(self) -> None:
        assert sqlite_db_path_from_url("sqlite+aiosqlite:///file:shared?mode=memory&cache=shared") == Path(
            "file:shared"
        )

    def test_file_uri_tilde_is_not_expanded(self) -> None:
        assert sqlite_db_path_from_url("sqlite+aiosqlite:///file:~/store.db?uri=true") == Path("~/store.db")

    def test_file_uri_unsupported_authority_is_not_a_lifecycle_path(self) -> None:
        assert sqlite_db_path_from_url("sqlite+aiosqlite:///file://remote/store.db?uri=true") is None

    @pytest.mark.parametrize("truthy", ["1", "true", "yes", "on", "y", "t"])
    def test_uri_mode_memory_database_returns_none_for_every_truthy_flag(self, truthy: str) -> None:
        url = f"sqlite+aiosqlite:///file:shared?mode=memory&cache=shared&uri={truthy}"

        assert sqlite_db_path_from_url(url) is None

    def test_uri_mode_file_path_resolves_to_its_filesystem_path(self, tmp_path: Path) -> None:
        source = tmp_path / "store.db"
        url = f"sqlite+aiosqlite:///file:{source}?uri=true"

        assert sqlite_db_path_from_url(url) == source

    def test_uri_mode_localhost_file_path_resolves_to_its_filesystem_path(self, tmp_path: Path) -> None:
        source = tmp_path / "store.db"
        url = f"sqlite+aiosqlite:///file://localhost{source}?uri=true"

        assert sqlite_db_path_from_url(url) == source

    def test_uri_mode_remote_file_authority_is_not_treated_as_a_local_path(self) -> None:
        assert sqlite_db_path_from_url("sqlite+aiosqlite:///file://server/share/store.db?uri=true") is None

    def test_uri_mode_windows_drive_file_path_preserves_leading_slash_on_posix(self) -> None:
        url = "sqlite+aiosqlite:///file:///C:/data/store.db?uri=true"

        if os.name == "nt":
            pytest.skip("POSIX URI semantics only")

        assert sqlite_db_path_from_url(url) == Path("/C:/data/store.db")

    def test_uri_mode_windows_drive_file_path_drops_uri_leading_slash_on_windows(self, monkeypatch) -> None:
        url = "sqlite+aiosqlite:///file:///C:/data/store.db?uri=true"

        monkeypatch.setattr(sqlite_utils, "_is_windows_platform", lambda: True)
        assert sqlite_utils._sqlite_uri_file_path("file:///C:/data/store.db") == "C:/data/store.db"
        assert sqlite_db_path_from_url(url) == Path("C:/data/store.db")

    def test_normalize_decodes_percent_encoded_file_path(self) -> None:
        assert normalize_sqlite_url(ENCODED_WINDOWS_URL) == f"sqlite:///{DECODED_WINDOWS_PATH}"

    def test_decodes_encoded_drive_with_unescaped_separators(self) -> None:
        url = "sqlite:///C%3A/Users/me/.codex-lb/store.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == "C:/Users/me/.codex-lb/store.db"
        assert normalize_sqlite_url(url) == "sqlite:///C:/Users/me/.codex-lb/store.db"

    def test_decodes_lowercase_encoded_drive_with_unescaped_separators(self) -> None:
        url = "sqlite:///c%3A/Users/me/.codex-lb/store.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == "c:/Users/me/.codex-lb/store.db"
        assert normalize_sqlite_url(url) == "sqlite:///c:/Users/me/.codex-lb/store.db"

    def test_preserves_literal_percent_sequences_from_data_dir_defaults(self) -> None:
        url = "sqlite+aiosqlite:////var/lib/codex%20lb/store.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == "/var/lib/codex%20lb/store.db"
        assert normalize_sqlite_url(url) == url

    def test_normalize_preserves_query_and_fragment(self) -> None:
        assert (
            normalize_sqlite_url(f"{ENCODED_WINDOWS_URL}?mode=ro#db") == f"sqlite:///{DECODED_WINDOWS_PATH}?mode=ro#db"
        )

    def test_decodes_encoded_hash_at_filesystem_boundary(self) -> None:
        url = "sqlite:///C%3A%5CUsers%5Cme%5Cfoo%23bar%5Cstore.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == r"C:\Users\me\foo#bar\store.db"

    def test_normalize_keeps_encoded_hash_in_url_path(self) -> None:
        url = "sqlite:///C%3A%5CUsers%5Cme%5Cfoo%23bar%5Cstore.db"

        normalized = normalize_sqlite_url(url)

        assert normalized == r"sqlite:///C:\Users\me\foo#bar\store.db"
        assert sqlite_db_path_from_url(normalized) == Path(r"C:\Users\me\foo#bar\store.db")

    def test_normalize_preserves_decoded_windows_space_and_percent_characters(self) -> None:
        url = "sqlite:///C%3A%5CUsers%5CFirst%20Last%5C100%25%5Cstore.db"

        normalized = normalize_sqlite_url(url)

        assert normalized == r"sqlite:///C:\Users\First Last\100%\store.db"
        assert sqlite_db_path_from_url(normalized) == Path(r"C:\Users\First Last\100%\store.db")

    def test_raw_windows_literal_percent_path_is_not_decoded(self) -> None:
        url = r"sqlite:///C:\codex%20lb\store.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == r"C:\codex%20lb\store.db"
        assert normalize_sqlite_url(url) == url

    def test_raw_windows_literal_encoded_hash_path_is_not_decoded(self) -> None:
        url = r"sqlite:///C:\data%23set\store.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == r"C:\data%23set\store.db"
        assert normalize_sqlite_url(url) == url

    def test_normalized_unc_path_keeps_hash_at_filesystem_boundary(self) -> None:
        # Regression: after normalize_sqlite_url() decodes an encoded UNC URL,
        # a legal '#' in the share path must not be stripped as a URL fragment
        # when the normalized URL is fed back into sqlite_db_path_from_url()
        # (init_db(), migration locks); previously the path was truncated to
        # '\\\\server\\share'.
        url = "sqlite:///%5C%5Cserver%5Cshare%23x%5Cstore.db"

        normalized = normalize_sqlite_url(url)

        assert normalized == r"sqlite:///\\server\share#x\store.db"
        assert sqlite_db_path_from_url(normalized) == Path(r"\\server\share#x\store.db")

    def test_encoded_unc_path_decodes_hash_directly(self) -> None:
        url = "sqlite:///%5C%5Cserver%5Cshare%23x%5Cstore.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == r"\\server\share#x\store.db"

    def test_raw_unc_path_preserves_query_suffix_only(self) -> None:
        url = r"sqlite:///\\server\share#x\store.db?mode=ro"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == r"\\server\share#x\store.db"

    def test_lowercase_windows_encoded_drive_segment_is_decoded(self) -> None:
        url = "sqlite+aiosqlite:///c%3A/cache.db"

        path = sqlite_db_path_from_url(url)

        assert path is not None
        assert str(path) == "c:/cache.db"
        assert normalize_sqlite_url(url) == "sqlite+aiosqlite:///c:/cache.db"


class TestBuildAlembicConfigWindowsUrl:
    """Regression: ``_build_alembic_config`` must escape ``%`` before ConfigParser.

    Before the fix, ``set_main_option`` raised ``ValueError: invalid
    interpolation syntax`` because Alembic's ``configparser`` uses
    ``BasicInterpolation``, which treats a bare ``%`` as interpolation syntax.
    On CI (Linux) the encoded URL above keeps its ``%`` so this test fails
    without the ``%%`` escape; on Windows the encoded form round-trips without
    ``%`` so the assertion is trivially satisfied there.
    """

    def test_does_not_raise_on_percent_encoded_url(self) -> None:
        # Must not raise ValueError: invalid interpolation syntax
        config = _build_alembic_config(ENCODED_WINDOWS_URL)
        assert isinstance(config, Config)

    def test_url_round_trips_through_configparser(self) -> None:
        config = _build_alembic_config(ENCODED_WINDOWS_URL)
        # get_main_option decodes '%%' back to '%', so SQLAlchemy sees the
        # original encoded URL unchanged.
        sqlalchemy_url = config.get_main_option("sqlalchemy.url")
        assert sqlalchemy_url is not None
        assert sqlalchemy_url == to_sync_database_url(ENCODED_WINDOWS_URL)
        # SQLAlchemy 2.1 renders the database portion percent-encoded; what
        # matters is the path it parses back out of that string.
        assert make_url(sqlalchemy_url).database == DECODED_WINDOWS_PATH


def test_to_sync_database_url_decodes_percent_encoded_sqlite_path() -> None:
    # SQLAlchemy 2.1 keeps the database portion percent-encoded when it renders
    # a URL (and decodes it when it parses one), so the string form is the
    # encoded one; the equivalence that matters is the path the engine opens.
    sync_url = to_sync_database_url(ENCODED_WINDOWS_URL)
    assert make_url(sync_url).database == DECODED_WINDOWS_PATH
    assert sqlite_db_path_from_sqlalchemy_url(sync_url) == Path(DECODED_WINDOWS_PATH)


def test_to_sync_database_url_preserves_literal_percent_path() -> None:
    literal_percent_url = "sqlite+aiosqlite:////var/lib/codex%20lb/store.db"

    sync_url = to_sync_database_url(literal_percent_url)

    # SQLAlchemy 2.1 percent-decodes URLs it parses, so the literal ``%`` of the
    # raw path must be escaped (``%2520``) for the engine to open
    # ``/var/lib/codex%20lb/store.db`` and not ``/var/lib/codex lb/store.db``.
    assert sync_url == "sqlite:////var/lib/codex%2520lb/store.db"
    assert make_url(sync_url).database == "/var/lib/codex%20lb/store.db"
    assert sqlite_db_path_from_sqlalchemy_url(sync_url) == Path("/var/lib/codex%20lb/store.db")


def test_sqlalchemy_sqlite_url_opens_the_file_the_path_helpers_name(tmp_path: Path) -> None:
    """The engine, the migration lock and the runstate code must agree on one file."""

    literal_dir = tmp_path / "codex%20lb"
    literal_dir.mkdir()
    raw_url = f"sqlite+aiosqlite:///{literal_dir / 'store.db'}"

    assert make_url(sqlalchemy_sqlite_url(raw_url)).database == str(literal_dir / "store.db")
    assert sqlite_db_path_from_url(raw_url) == literal_dir / "store.db"
    assert sqlalchemy_sqlite_url("sqlite+aiosqlite:///:memory:") == "sqlite+aiosqlite:///:memory:"
    assert sqlalchemy_sqlite_url("sqlite+aiosqlite:///x.db?uri=true&a=%41") == "sqlite+aiosqlite:///x.db?uri=true&a=%41"


def test_background_engine_creation_decodes_percent_encoded_sqlite_url(tmp_path, monkeypatch) -> None:
    from app.db import session as session_module

    decoded_db_path = DECODED_WINDOWS_PATH
    encoded_url = ENCODED_WINDOWS_URL.replace("sqlite:///", "sqlite+aiosqlite:///")
    created_urls: list[str] = []

    class FakeEngine:
        sync_engine = object()

    def fake_create_async_engine(url: str, **kwargs):
        del kwargs
        created_urls.append(url)
        return FakeEngine()

    monkeypatch.setattr(session_module, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(session_module, "_configure_sqlite_engine", lambda *args, **kwargs: None)
    monkeypatch.setattr(session_module, "async_sessionmaker", lambda *args, **kwargs: object())

    try:
        session_module.init_background_db(encoded_url)

        assert created_urls == [f"sqlite+aiosqlite:///{decoded_db_path}"]
    finally:
        session_module._background_engine = None
        session_module._background_session_factory = None


def test_background_engine_creation_decodes_encoded_hash_for_sqlalchemy(monkeypatch) -> None:
    from app.db import session as session_module

    encoded_url = "sqlite+aiosqlite:///C%3A%5Cdata%23set%5Cstore.db"
    created_urls: list[str] = []

    class FakeEngine:
        sync_engine = object()

    def fake_create_async_engine(url: str, **kwargs):
        del kwargs
        created_urls.append(url)
        return FakeEngine()

    monkeypatch.setattr(session_module, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(session_module, "_configure_sqlite_engine", lambda *args, **kwargs: None)
    monkeypatch.setattr(session_module, "async_sessionmaker", lambda *args, **kwargs: object())

    try:
        session_module.init_background_db(encoded_url)

        assert created_urls == [r"sqlite+aiosqlite:///C:\data#set\store.db"]
    finally:
        session_module._background_engine = None
        session_module._background_session_factory = None


@pytest.mark.asyncio
async def test_startup_init_db_decodes_percent_encoded_sqlite_path(tmp_path, monkeypatch) -> None:
    """Regression: startup must not create/check the percent-literal DB path.

    The production failure happens before serving requests when startup walks
    through ``init_db()``. This exercises that product path instead of only the
    helper that decodes URLs.
    """

    from app.db import session as session_module
    from app.db.sqlite_utils import IntegrityCheck

    monkeypatch.chdir(tmp_path)
    decoded_db_path, encoded_url = _dashboard_fixture_path_and_url(tmp_path)
    encoded_url = encoded_url.replace("sqlite:///", "sqlite+aiosqlite:///")
    checked_paths: list[str] = []

    monkeypatch.setattr(
        session_module,
        "_settings",
        SimpleNamespace(
            database_url=encoded_url,
            database_sqlite_startup_check_mode="quick",
            database_migrate_on_startup=True,
            database_sqlite_pre_migrate_backup_enabled=False,
            database_migrations_fail_fast=True,
        ),
    )

    def fake_check_sqlite_integrity(path, *, mode):
        del mode
        checked_paths.append(str(path))
        return IntegrityCheck(ok=True, details=None)

    async def fake_run_startup_migrations(database_url: str):
        assert database_url == f"sqlite+aiosqlite:///{decoded_db_path}"
        return SimpleNamespace(
            current_revision="head",
            bootstrap=SimpleNamespace(stamped_revision=None, legacy_row_count=0),
        )

    monkeypatch.setattr(session_module, "check_sqlite_integrity", fake_check_sqlite_integrity)
    monkeypatch.setattr(
        session_module,
        "_load_migration_entrypoints",
        lambda: (
            lambda database_url: SimpleNamespace(needs_upgrade=False),
            fake_run_startup_migrations,
            lambda database_url: (),
        ),
    )

    await session_module.init_db()

    assert checked_paths == [str(decoded_db_path)]
    assert not (tmp_path / "C%3A%5CUsers%5Cme%5C.codex-lb%5Cstore.db").exists()


@pytest.mark.asyncio
async def test_startup_init_db_preserves_literal_percent_data_dir_path(tmp_path, monkeypatch) -> None:
    """Regression: a raw data_dir path containing ``%20`` is not URL-decoded."""

    from app.db import session as session_module
    from app.db.sqlite_utils import IntegrityCheck

    literal_percent_db_path = tmp_path / "codex%20lb" / "store.db"
    literal_percent_url = f"sqlite+aiosqlite:///{literal_percent_db_path}"
    checked_paths: list[str] = []

    monkeypatch.setattr(
        session_module,
        "_settings",
        SimpleNamespace(
            database_url=literal_percent_url,
            database_sqlite_startup_check_mode="quick",
            database_migrate_on_startup=True,
            database_sqlite_pre_migrate_backup_enabled=False,
            database_migrations_fail_fast=True,
        ),
    )

    def fake_check_sqlite_integrity(path, *, mode):
        del mode
        checked_paths.append(str(path))
        return IntegrityCheck(ok=True, details=None)

    async def fake_run_startup_migrations(database_url: str):
        assert database_url == literal_percent_url
        return SimpleNamespace(
            current_revision="head",
            bootstrap=SimpleNamespace(stamped_revision=None, legacy_row_count=0),
        )

    monkeypatch.setattr(session_module, "check_sqlite_integrity", fake_check_sqlite_integrity)
    monkeypatch.setattr(
        session_module,
        "_load_migration_entrypoints",
        lambda: (
            lambda database_url: SimpleNamespace(needs_upgrade=False),
            fake_run_startup_migrations,
            lambda database_url: (),
        ),
    )

    await session_module.init_db()

    assert checked_paths == [str(literal_percent_db_path)]
    assert literal_percent_db_path.parent.is_dir()
    assert not (tmp_path / "codex lb").exists()


@pytest.mark.asyncio
async def test_startup_init_db_keeps_hash_in_data_dir_path(tmp_path, monkeypatch) -> None:
    """Regression: file-side startup state follows the engine's path, not a ``#``-truncated one."""

    from app.db import session as session_module
    from app.db.sqlite_utils import IntegrityCheck

    hash_db_path = tmp_path / "a#b" / "store.db"
    hash_url = f"sqlite+aiosqlite:///{hash_db_path}"
    checked_paths: list[str] = []

    monkeypatch.setattr(
        session_module,
        "_settings",
        SimpleNamespace(
            database_url=hash_url,
            database_sqlite_startup_check_mode="quick",
            database_migrate_on_startup=True,
            database_sqlite_pre_migrate_backup_enabled=False,
            database_migrations_fail_fast=True,
        ),
    )

    def fake_check_sqlite_integrity(path, *, mode):
        del mode
        checked_paths.append(str(path))
        return IntegrityCheck(ok=True, details=None)

    async def fake_run_startup_migrations(database_url: str):
        return SimpleNamespace(
            current_revision="head",
            bootstrap=SimpleNamespace(stamped_revision=None, legacy_row_count=0),
        )

    monkeypatch.setattr(session_module, "check_sqlite_integrity", fake_check_sqlite_integrity)
    monkeypatch.setattr(
        session_module,
        "_load_migration_entrypoints",
        lambda: (
            lambda database_url: SimpleNamespace(needs_upgrade=False),
            fake_run_startup_migrations,
            lambda database_url: (),
        ),
    )

    await session_module.init_db()

    assert make_url(sqlalchemy_sqlite_url(hash_url)).database == str(hash_db_path)
    assert checked_paths == [str(hash_db_path)]
    assert hash_db_path.parent.is_dir()
    assert session_module._sqlite_lifetime_lock_path == hash_db_path


@pytest.mark.asyncio
async def test_dashboard_usage_sqlite_fast_path_decodes_percent_encoded_bind_url(tmp_path, monkeypatch) -> None:
    """Regression: dashboard/account usage reads open the real decoded DB file.

    ``/api/accounts`` and ``/api/dashboard/overview`` reach usage data through
    ``DashboardRepository.latest_usage_by_account`` /
    ``UsageRepository.latest_by_account``. On SQLite that path intentionally
    uses direct read-only ``sqlite3.connect`` calls, so it must decode an
    encoded SQLAlchemy bind URL before opening the file.
    """

    monkeypatch.chdir(tmp_path)
    decoded_db_path, encoded_url = _dashboard_fixture_path_and_url(tmp_path)

    with sqlite3.connect(decoded_db_path) as conn:
        conn.execute("create table accounts (id text primary key)")
        conn.execute(
            """
            create table usage_history (
                id integer primary key,
                account_id text not null,
                recorded_at text not null,
                window text,
                used_percent real not null,
                input_tokens integer,
                output_tokens integer,
                reset_at integer,
                window_minutes integer,
                credits_has integer,
                credits_unlimited integer,
                credits_balance real,
                response_received_at text,
                reset_at_is_absolute integer
            )
            """
        )
        conn.execute("insert into accounts (id) values (?)", ("acc_dash",))
        conn.execute(
            """
            insert into usage_history (
                id, account_id, recorded_at, window, used_percent, window_minutes
            )
            values (?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                "acc_dash",
                datetime(2026, 7, 18, 0, 0, tzinfo=UTC).isoformat(),
                "primary",
                42.0,
                300,
            ),
        )

    bind = SimpleNamespace(
        dialect=SimpleNamespace(name="sqlite"),
        url=encoded_url,
    )
    repository = UsageRepository(cast(AsyncSession, SimpleNamespace(get_bind=lambda: bind)))

    latest = await repository.latest_by_account("primary")

    assert latest["acc_dash"].used_percent == pytest.approx(42.0)
    assert not Path("C%3A%5CUsers%5Cme%5C.codex-lb%5Cstore.db").exists()


def test_sync_engine_from_raw_literal_percent_url_creates_the_literal_path(tmp_path: Path) -> None:
    from sqlalchemy import create_engine, text

    literal_dir = tmp_path / "codex%20lb"
    literal_dir.mkdir()
    db_file = literal_dir / "store.db"

    engine = create_engine(to_sync_database_url(f"sqlite+aiosqlite:///{db_file}"))
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE t (id INTEGER)"))
    finally:
        engine.dispose()

    assert db_file.exists()
    assert not (tmp_path / "codex lb").exists()
