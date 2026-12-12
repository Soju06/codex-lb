from __future__ import annotations

import contextlib
import errno
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app import cli

pytestmark = pytest.mark.unit


def make_home(home: Path) -> None:
    sessions = home / "sessions"
    sessions.mkdir()
    for session_id, provider in (("split", "openai"), ("unrelated", "openai")):
        record = {"type": "session_meta", "payload": {"id": session_id, "model_provider": provider}}
        (sessions / f"{session_id}.jsonl").write_bytes(json.dumps(record).encode() + b"\nopaque transcript\r\n")
    with contextlib.closing(sqlite3.connect(home / "state_5.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT, title TEXT)")
        conn.executemany(
            "INSERT INTO threads VALUES (?, ?, ?)", [("split", "codex-lb", "Keep"), ("unrelated", "openai", "Keep")]
        )
    (home / "config.toml").write_text('model_provider = "openai"\n')


def snapshot(home: Path) -> dict[str, bytes]:
    return {str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise


def _require_linux_write_lease(tmp_path: Path, *, lease_type: int | None = None) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux write lease required")
    import fcntl

    probe = tmp_path / ".lease-probe"
    probe.write_bytes(b"probe")
    if lease_type is None:
        lease_type = fcntl.F_WRLCK
    mode = os.O_RDWR if lease_type == fcntl.F_WRLCK else os.O_RDONLY
    try:
        fd = os.open(probe, mode)
    finally:
        probe.unlink(missing_ok=True)
    try:
        fcntl.fcntl(fd, fcntl.F_SETLEASE, lease_type)
    except OSError as exc:
        if exc.errno in {errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EACCES, errno.EPERM}:
            pytest.skip(f"Filesystem does not support Linux leases on {tmp_path}: {exc}")
        raise
    finally:
        with contextlib.suppress(OSError):
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        os.close(fd)


def test_preview_reports_only_mismatch_without_writing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_home(tmp_path)
    before = snapshot(tmp_path)
    cli.main(
        ["codex-sessions", "metadata-mismatches", "--provider", "codex-lb", "--codex-home", str(tmp_path), "--json"]
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["mismatches"] == [{"session_id": "split", "providers": ["codex-lb", "openai"]}]
    assert snapshot(tmp_path) == before
    assert json.loads(captured.err.splitlines()[-1])["phase"] == "discovery"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permits backslashes in directory names")
def test_preview_reads_only_the_selected_codex_home(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    selected = tmp_path / r"work\codex #1"
    neighbor = tmp_path / "work" / "codex #1"
    for home in (selected, neighbor):
        home.mkdir(parents=True)
        make_home(home)
    with sqlite3.connect(neighbor / "state_5.sqlite") as conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
    cli.main(
        ["codex-sessions", "metadata-mismatches", "--provider", "codex-lb", "--codex-home", str(selected), "--json"]
    )
    assert json.loads(capsys.readouterr().out)["mismatches"] == [
        {"session_id": "split", "providers": ["codex-lb", "openai"]}
    ]


def test_confirmed_repair_preserves_other_sessions_and_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_home(tmp_path)
    before = snapshot(tmp_path)
    cli.main(
        [
            "codex-sessions",
            "repair-metadata",
            "--provider",
            "codex-lb",
            "--session-id",
            "split",
            "--yes",
            "--codex-home",
            str(tmp_path),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    backup = Path(result["backup_path"])
    assert result["session_ids"] == ["split"]
    assert (backup / "sessions/split.jsonl").read_bytes() == before["sessions/split.jsonl"]
    changed = (tmp_path / "sessions/split.jsonl").read_bytes()
    assert json.loads(changed.splitlines()[0])["payload"]["model_provider"] == "codex-lb"
    assert changed.split(b"\n", 1)[1] == b"opaque transcript\r\n"
    assert (tmp_path / "sessions/unrelated.jsonl").read_bytes() == before["sessions/unrelated.jsonl"]
    assert (tmp_path / "config.toml").read_bytes() == before["config.toml"]
    with sqlite3.connect(tmp_path / "state_5.sqlite") as conn:
        assert conn.execute("SELECT * FROM threads ORDER BY id").fetchall() == [
            ("split", "codex-lb", "Keep"),
            ("unrelated", "openai", "Keep"),
        ]
    phases = {json.loads(line)["phase"] for line in captured.err.splitlines()}
    assert {"discovery", "backup", "rewrite", "sqlite", "verification"} <= phases


def repair_args(home: Path, *extra: str) -> list[str]:
    return ["codex-sessions", "repair-metadata", "--codex-home", str(home), "--json", *extra]


@pytest.mark.parametrize(
    "extra",
    [
        ["--provider", "codex-lb", "--session-id", "split"],
        ["--provider", "codex-lb", "--session-id", "missing", "--yes"],
        ["--provider", "other", "--session-id", "split", "--yes"],
        ["--provider", "codex-lb", "--yes"],
    ],
)
def test_invalid_repair_does_not_write(tmp_path: Path, extra: list[str]) -> None:
    make_home(tmp_path)
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(repair_args(tmp_path, *extra))
    assert snapshot(tmp_path) == before


def test_repair_rejects_unsupported_observed_tag(tmp_path: Path) -> None:
    make_home(tmp_path)
    with sqlite3.connect(tmp_path / "state_5.sqlite") as conn:
        conn.execute("UPDATE threads SET model_provider = 'custom' WHERE id = 'split'")
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="unsupported"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert snapshot(tmp_path) == before


def test_sqlite_repair_keeps_snapshot_and_unrelated_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_home(tmp_path)
    before = snapshot(tmp_path)
    cli.main(repair_args(tmp_path, "--provider", "openai", "--session-id", "split", "--yes"))
    backup = Path(json.loads(capsys.readouterr().out)["backup_path"])
    with sqlite3.connect(backup / "state_5.sqlite") as conn:
        assert conn.execute("SELECT model_provider FROM threads WHERE id='split'").fetchone() == ("codex-lb",)
    with sqlite3.connect(tmp_path / "state_5.sqlite") as conn:
        assert conn.execute("SELECT * FROM threads ORDER BY id").fetchall() == [
            ("split", "openai", "Keep"),
            ("unrelated", "openai", "Keep"),
        ]
    assert (tmp_path / "sessions/split.jsonl").read_bytes() == before["sessions/split.jsonl"]


def test_copy_fallback_preserves_exact_jsonl_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    make_home(tmp_path)
    before = (tmp_path / "sessions/split.jsonl").read_bytes()

    def unavailable(*args: object, **kwargs: object) -> None:
        raise OSError("Hard links unavailable")

    monkeypatch.setattr(os, "link", unavailable)
    cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    backup = Path(json.loads(capsys.readouterr().out)["backup_path"])
    assert (backup / "sessions/split.jsonl").read_bytes() == before


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_state_commit_lock_is_acquired_before_jsonl_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journal_mode: str
) -> None:
    from app import codex_session_sqlite

    make_home(tmp_path)
    state = tmp_path / "state_5.sqlite"
    with sqlite3.connect(state) as setup:
        assert setup.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0].upper() == journal_mode
        setup.execute("UPDATE threads SET model_provider='openai' WHERE id='split'")

    connect = codex_session_sqlite.connect_sqlite

    def immediate_connect(path: Path, **kwargs: bool) -> sqlite3.Connection:
        conn = connect(path, **kwargs)
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", immediate_connect)
    target = tmp_path / "sessions/split.jsonl"
    original = target.read_bytes()
    with sqlite3.connect(state) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT model_provider FROM threads WHERE id='split'").fetchone() == ("openai",)
        args = repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes")
        if journal_mode == "DELETE":
            with pytest.raises(SystemExit, match="database is locked"):
                cli.main(args)
            assert target.read_bytes() == original
        else:
            cli.main(args)
            assert json.loads(target.read_bytes().splitlines()[0])["payload"]["model_provider"] == "codex-lb"
    with sqlite3.connect(state) as verified:
        expected = "openai" if journal_mode == "DELETE" else "codex-lb"
        assert verified.execute("SELECT model_provider FROM threads WHERE id='split'").fetchone() == (expected,)


def test_sqlite_write_failure_retains_recovery_location(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_home(tmp_path)
    with sqlite3.connect(tmp_path / "state_5.sqlite") as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE UPDATE ON threads BEGIN SELECT RAISE(ABORT, 'read-only fixture'); END"
        )
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="retained backup at"):
        cli.main(repair_args(tmp_path, "--provider", "openai", "--session-id", "split", "--yes"))
    assert capsys.readouterr().out == ""
    backups = list((tmp_path / "backups/session-metadata-repair").glob("repair-*/state_5.sqlite"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT model_provider FROM threads WHERE id='split'").fetchone() == ("codex-lb",)
    for path, content in before.items():
        assert (tmp_path / path).read_bytes() == content


def test_repair_rejects_null_selected_provider(tmp_path: Path) -> None:
    make_home(tmp_path)
    with sqlite3.connect(tmp_path / "state_5.sqlite") as conn:
        conn.execute("UPDATE threads SET model_provider = NULL WHERE id='split'")
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="provider"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert snapshot(tmp_path) == before


def test_duplicate_json_keys_fail_before_mutation(tmp_path: Path) -> None:
    make_home(tmp_path)
    (tmp_path / "sessions/split.jsonl").write_text(
        '{"type":"session_meta","payload":{"id":"split","model_provider":"openai","keep":1,"keep":2}}\n'
    )
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="Duplicate"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert snapshot(tmp_path) == before


def test_symlink_backup_directory_is_rejected(tmp_path: Path) -> None:
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    make_home(home)
    _symlink_or_skip(home / "backups", outside, target_is_directory=True)
    before = snapshot(home)
    with pytest.raises(SystemExit, match="backup"):
        cli.main(repair_args(home, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert snapshot(home) == before
    assert list(outside.iterdir()) == []


def test_preview_reports_consistent_unsupported_tags(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_home(tmp_path)
    for path in (tmp_path / "sessions").glob("*.jsonl"):
        path.write_bytes(path.read_bytes().replace(b"openai", b"custom"))
    with sqlite3.connect(tmp_path / "state_5.sqlite") as conn:
        conn.execute("UPDATE threads SET model_provider='custom'")
    cli.main(
        ["codex-sessions", "metadata-mismatches", "--provider", "codex-lb", "--codex-home", str(tmp_path), "--json"]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["unsupported_sessions"] == ["split", "unrelated"]


@pytest.mark.parametrize("replace_database", [False, True])
def test_stale_target_is_not_overwritten_after_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_database: bool
) -> None:
    import builtins

    make_home(tmp_path)
    real_print = builtins.print
    changed = False
    db_path = tmp_path / "state_5.sqlite"
    jsonl_path = tmp_path / "sessions/split.jsonl"

    def observe_progress(*args: object, **kwargs: Any) -> None:
        nonlocal changed
        real_print(*args, **kwargs)
        if changed or not args or not isinstance(args[0], str):
            return
        try:
            event = json.loads(args[0])
        except ValueError:
            return
        if event.get("phase") != "backup" or event.get("completed") != 1:
            return
        changed = True
        if replace_database:
            replacement = tmp_path / "replacement.sqlite"
            with sqlite3.connect(replacement) as conn:
                conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT, title TEXT)")
                conn.execute("INSERT INTO threads VALUES ('split', 'codex-lb', 'Replacement')")
            replacement.replace(db_path)
        else:
            with jsonl_path.open("ab") as handle:
                handle.write(b"new external transcript\n")

    monkeypatch.setattr(builtins, "print", observe_progress)
    with pytest.raises(SystemExit, match="changed"):
        cli.main(
            repair_args(
                tmp_path, "--provider", "openai" if replace_database else "codex-lb", "--session-id", "split", "--yes"
            )
        )
    assert changed
    if replace_database:
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT * FROM threads").fetchall() == [("split", "codex-lb", "Replacement")]
    else:
        assert json.loads(jsonl_path.read_bytes().splitlines()[0])["payload"]["model_provider"] == "openai"
        assert jsonl_path.read_bytes().endswith(b"new external transcript\n")


@pytest.mark.parametrize("force_copy", [False, True])
def test_archived_legacy_header_and_large_opaque_body(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, force_copy: bool
) -> None:
    import os

    if force_copy:

        def unavailable(*args: object, **kwargs: object) -> None:
            raise OSError("Hard links unavailable")

        monkeypatch.setattr(os, "link", unavailable)

    make_home(tmp_path)
    archive = tmp_path / "archived_sessions"
    archive.mkdir()
    body = b"\xffnot json\r\n" * 120000
    path = archive / "legacy.jsonl"
    original = b'{"id":"archived","model_provider":"openai","keep":42}\r\n' + body
    path.write_bytes(original)
    inode = path.stat().st_ino
    probe = tmp_path / "hard-link-probe"
    try:
        os.link(path, probe)
    except OSError:
        supports_hard_links = False
    else:
        supports_hard_links = True
        probe.unlink()
    cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "archived", "--yes"))
    captured = capsys.readouterr()
    backup = Path(json.loads(captured.out)["backup_path"])
    assert (backup / "archived_sessions/legacy.jsonl").read_bytes() == original
    if supports_hard_links:
        assert (backup / "archived_sessions/legacy.jsonl").stat().st_ino == inode
    assert path.read_bytes().split(b"\n", 1)[1] == body
    assert json.loads(path.read_bytes().split(b"\n", 1)[0]) == {
        "id": "archived",
        "model_provider": "codex-lb",
        "keep": 42,
    }
    assert len([line for line in captured.err.splitlines() if json.loads(line)["phase"] == "rewrite"]) >= 3


def test_oversized_header_is_rejected_before_backup(tmp_path: Path) -> None:
    make_home(tmp_path)
    (tmp_path / "sessions/split.jsonl").write_bytes(b" " * (1024 * 1024 + 1))
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="1 MiB"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert snapshot(tmp_path) == before


def test_noop_repair_verifies_without_backup(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_home(tmp_path)
    before = snapshot(tmp_path)
    cli.main(repair_args(tmp_path, "--provider", "openai", "--session-id", "unrelated", "--yes"))
    captured = capsys.readouterr()
    assert json.loads(captured.out)["backup_path"] is None
    assert json.loads(captured.err.splitlines()[-1])["phase"] == "verification"
    assert snapshot(tmp_path) == before


def test_directory_traversal_error_fails_closed_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    make_home(tmp_path)
    (tmp_path / "archived_sessions").mkdir()
    before = snapshot(tmp_path)
    real_scandir = os.scandir

    def unreadable(path: str | os.PathLike[str] = ".") -> object:
        if os.fsdecode(path).endswith("archived_sessions"):
            raise PermissionError("Permission denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", unreadable)
    with pytest.raises(SystemExit, match="Permission denied"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert snapshot(tmp_path) == before


@pytest.mark.skipif(sys.platform != "linux", reason="Linux write lease required")
def test_sqlite_direct_write_rejection_preserves_open_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    from app import codex_session_sqlite

    _require_linux_write_lease(tmp_path)
    make_home(tmp_path)
    real_connect = codex_session_sqlite.connect_sqlite
    state_path = (tmp_path / "state_5.sqlite").resolve()

    def reject_direct_write(path: Path, *, read_only: bool = False, immutable: bool = False) -> sqlite3.Connection:
        if not read_only and Path(path).resolve() == state_path:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(path, read_only=read_only, immutable=immutable)

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", reject_direct_write)
    with contextlib.closing(sqlite3.connect(state_path)) as conn, conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        before_rows = dict(conn.execute("SELECT id, model_provider FROM threads"))
    fd_closed = os.open(state_path, os.O_RDWR)
    try:
        fcntl.fcntl(fd_closed, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        fcntl.fcntl(fd_closed, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    finally:
        os.close(fd_closed)
    jsonl_path = tmp_path / "sessions/split.jsonl"
    before_jsonl = jsonl_path.read_bytes()
    # Even an idle connection could start writing later. A replacement would
    # leave that connection attached to the old inode.
    with contextlib.closing(sqlite3.connect(state_path)) as idle:
        idle.execute("SELECT count(*) FROM threads").fetchone()
        fd_open = os.open(state_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.fcntl(fd_open, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        finally:
            os.close(fd_open)
        with pytest.raises(SystemExit, match="exclusive access"):
            cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert jsonl_path.read_bytes() == before_jsonl
    capsys.readouterr()
    with sqlite3.connect(state_path) as conn:
        assert dict(conn.execute("SELECT id, model_provider FROM threads")) == before_rows
    backups = list((tmp_path / "backups/session-metadata-repair").glob("repair-*/state_5.sqlite"))
    assert len(backups) == 1


def test_interrupt_reports_retained_backup_before_propagating(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.codex_session_repair as repair

    make_home(tmp_path)

    def interrupted(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(repair, "_verify", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    backups = list((tmp_path / "backups/session-metadata-repair").glob("repair-*"))
    assert len(backups) == 1
    assert f"retained backup at {backups[0]}" in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(os, "chown"), reason="POSIX ownership API required")
def test_owner_preservation_failure_rejects_replacement_before_live_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_home(tmp_path)
    state_path = tmp_path / "state_5.sqlite"
    with sqlite3.connect(state_path) as conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
    before = (tmp_path / "sessions/split.jsonl").read_bytes()

    def refuse_chown(path: object, uid: int, gid: int, **kwargs: object) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(os, "chown", refuse_chown)
    with pytest.raises(SystemExit, match="owner"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert (tmp_path / "sessions/split.jsonl").read_bytes() == before
    with sqlite3.connect(state_path) as conn:
        assert conn.execute("SELECT model_provider FROM threads WHERE id='split'").fetchone() == ("openai",)


@pytest.mark.parametrize("command", ["metadata-mismatches", "repair-metadata"])
@pytest.mark.parametrize("id_field", ["", '"id": "", ', '"id": 42, '])
def test_invalid_jsonl_session_id_fails_without_changes(tmp_path: Path, command: str, id_field: str) -> None:
    make_home(tmp_path)
    (tmp_path / "sessions/split.jsonl").write_text(
        '{"type":"session_meta","payload":{' + id_field + '"model_provider":"openai"}}\n'
    )
    before = snapshot(tmp_path)
    args = ["codex-sessions", command, "--provider", "codex-lb", "--codex-home", str(tmp_path), "--session-id", "split"]
    if command == "repair-metadata":
        args.append("--yes")
    with pytest.raises(SystemExit, match="Missing or invalid session ID"):
        cli.main(args)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("wrapped", [False, True])
def test_repair_replaces_only_the_provider_value(tmp_path: Path, wrapped: bool) -> None:
    make_home(tmp_path)
    target = tmp_path / "sessions/split.jsonl"
    prefix = b'\xef\xbb\xbf { "type" : "session_meta", "model_provider":"openai", "payload" : ' if wrapped else b""
    suffix = b" }" if wrapped else b""
    fields = (
        rb'{ "id" : "split", "exact": 1.234567890123456789, "exponent": -0.00e-9999, '
        rb'"nested": {"model_provider":"openai", "items":[{"value":"openai"}]}, "model_\u0070rovider" : '
    )
    original_header = prefix + fields + rb'"ope\u006eai" }' + suffix + b" \r\n"
    body = b"openai\r\nopaque transcript\n"
    target.write_bytes(original_header + body)
    cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert target.read_bytes() == prefix + fields + b'"codex-lb" }' + suffix + b" \r\n" + body


def test_repair_when_posix_chown_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_home(tmp_path)
    monkeypatch.delattr(os, "chown", raising=False)
    cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert b'"codex-lb"' in (tmp_path / "sessions/split.jsonl").read_bytes()


@pytest.mark.parametrize("command", ["metadata-mismatches", "repair-metadata"])
def test_unreadable_state_database_fails_without_partial_result(
    tmp_path: Path, command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app import codex_session_sqlite

    make_home(tmp_path)
    (tmp_path / "state_5.sqlite-journal").touch()
    before = snapshot(tmp_path)

    def refuse_read(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
        assert read_only and path == tmp_path / "state_5.sqlite"
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", refuse_read)
    args = ["codex-sessions", command, "--provider", "codex-lb", "--codex-home", str(tmp_path), "--session-id", "split"]
    if command == "repair-metadata":
        args.append("--yes")
    with pytest.raises(SystemExit, match=r"Cannot read state database .*state_5[.]sqlite"):
        cli.main(args)
    assert capsys.readouterr().out == ""
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("writable", [True, False])
def test_mounted_backup_retains_rows_before_targeted_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writable: bool
) -> None:
    from app import codex_session_sqlite

    if not writable:
        _require_linux_write_lease(tmp_path)

    make_home(tmp_path)
    database = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
    before = snapshot(tmp_path)
    connect = codex_session_sqlite.connect_sqlite

    def restricted_open(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
        if path == database and (read_only or not writable):
            raise sqlite3.OperationalError("unable to open database file")
        return connect(path, read_only=read_only)

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", restricted_open)
    args = repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes")
    cli.main(args)
    assert (tmp_path / "sessions/split.jsonl").read_bytes().split(b"\n", 1)[1] == b"opaque transcript\r\n"
    backups = list((tmp_path / "backups/session-metadata-repair").glob("repair-*/state_5.sqlite"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert backup.execute("SELECT id, model_provider FROM threads ORDER BY id").fetchall() == [
            ("split", "openai"),
            ("unrelated", "openai"),
        ]
    with sqlite3.connect(database) as current:
        assert current.execute("SELECT id, model_provider FROM threads ORDER BY id").fetchall() == [
            ("split", "codex-lb"),
            ("unrelated", "openai"),
        ]
    assert (tmp_path / "sessions/unrelated.jsonl").read_bytes() == before["sessions/unrelated.jsonl"]


@pytest.mark.parametrize("obstacle", ["wal", "opener", "replace"])
def test_refused_mounted_replacement_preserves_both_originals(tmp_path: Path, monkeypatch, obstacle: str) -> None:
    from app import codex_session_repair as repair
    from app import codex_session_sqlite

    _require_linux_write_lease(tmp_path)
    make_home(tmp_path)
    database = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        conn.commit()
        if obstacle == "wal":
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    original = snapshot(tmp_path)
    connect = codex_session_sqlite.connect_sqlite
    update = repair._execute_state_updates

    def reject_write(path: Path, *, read_only: bool = False):
        if path == database and not read_only:
            raise sqlite3.OperationalError("unable to open database file")
        return connect(path, read_only=read_only)

    def open_while_staged(*args):
        update(*args)
        # A nonblocking opener requests a lease break without waiting for the writer.
        with pytest.raises(BlockingIOError):
            os.close(os.open(database, os.O_RDONLY | os.O_NONBLOCK))

    def reject_replacement(replacement: Path, target: Path):
        if target == database:
            raise PermissionError("mount rejected replacement")
        return codex_session_sqlite._exchange_files(replacement, target)

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", reject_write)
    if obstacle == "opener":
        monkeypatch.setattr(repair, "_execute_state_updates", open_while_staged)
    if obstacle == "replace":
        monkeypatch.setattr(codex_session_sqlite, "_exchange_files", reject_replacement)
    reason = {
        "wal": "SQLite sidecar -wal|rollback-journal format",
        "opener": "requested access",
        "replace": "mount rejected replacement",
    }
    with pytest.raises(SystemExit, match=reason[obstacle]):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert not list(tmp_path.glob(".codex-state-*"))
    assert all((tmp_path / name).read_bytes() == value for name, value in original.items())
    assert list((tmp_path / "backups/session-metadata-repair").glob("repair-*/state_5.sqlite"))


def test_failed_sqlite_snapshot_retains_backup_without_touching_originals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import codex_session_sqlite

    make_home(tmp_path)
    db_path = tmp_path / "state_5.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
    before = snapshot(tmp_path)

    def refuse_snapshot(source: sqlite3.Connection, destination: Path) -> None:
        assert source.execute("SELECT COUNT(*) FROM threads").fetchone() == (2,)
        assert destination.name == db_path.name
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(codex_session_sqlite, "backup_database", refuse_snapshot)
    with pytest.raises(SystemExit, match=r"retained backup at .*Cannot snapshot state database .*state_5[.]sqlite"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))

    assert {path: (tmp_path / path).read_bytes() for path in before} == before
    backups = list((tmp_path / "backups/session-metadata-repair").glob("repair-*/sessions/split.jsonl"))
    assert len(backups) == 1 and backups[0].read_bytes() == before["sessions/split.jsonl"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SQLite rollback locking required")
@pytest.mark.parametrize("journal", ["delete", "wal", "wal_without_sidecars", "writer", "file_mount"])
def test_preview_uses_only_clean_locked_rollback_snapshot(
    tmp_path: Path, journal: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import ExitStack, closing

    from app import codex_session_sqlite

    make_home(tmp_path)
    home = tmp_path
    database = home / "state_5.sqlite"
    connect = codex_session_sqlite.connect_sqlite

    def deny_mount(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
        if path == database:
            raise sqlite3.OperationalError("unable to open database file")
        return connect(path, read_only=read_only)

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", deny_mount)
    with ExitStack() as fixtures:
        if journal == "wal":
            connection = fixtures.enter_context(closing(sqlite3.connect(database)))
            assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            connection.execute("UPDATE threads SET title='Recent WAL write' WHERE id='split'")
            connection.commit()
        elif journal == "wal_without_sidecars":
            with closing(sqlite3.connect(database)) as connection:
                assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            assert not database.with_name(database.name + "-wal").exists()
        elif journal == "file_mount":
            mount_id = codex_session_sqlite._linux_mount_id

            def separate_mount(fd: int) -> str:
                if os.readlink(f"/proc/self/fd/{fd}") == str(database):
                    return "simulated-file-mount"
                return mount_id(fd)

            monkeypatch.setattr(codex_session_sqlite, "_linux_mount_id", separate_mount)
        elif journal == "writer":
            worker = fixtures.enter_context(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        "import sqlite3, sys; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN IMMEDIATE'); "
                        "print('locked', flush=True); sys.stdin.readline()",
                        str(database),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                )
            )
            assert worker.stdin is not None and worker.stdout is not None
            fixtures.callback(worker.stdin.close)
            assert worker.stdout.readline() == "locked\n"
        before = snapshot(home)
        args = ["codex-sessions", "metadata-mismatches", "--provider", "codex-lb", "--codex-home", str(home), "--json"]
        if journal == "delete":
            import fcntl

            _require_linux_write_lease(tmp_path, lease_type=fcntl.F_RDLCK)
            cli.main(args)
            result = json.loads(capsys.readouterr().out)
            assert result["mismatches"] == [{"session_id": "split", "providers": ["codex-lb", "openai"]}]
            assert snapshot(home) == before
            cli.main(repair_args(home, "--provider", "codex-lb", "--session-id", "split", "--yes"))
            backup = Path(json.loads(capsys.readouterr().out)["backup_path"])
            assert (backup / "sessions/split.jsonl").read_bytes() == before["sessions/split.jsonl"]
            repaired = (home / "sessions/split.jsonl").read_bytes()
            assert json.loads(repaired.splitlines()[0])["payload"]["model_provider"] == "codex-lb"
            assert repaired.partition(b"\n")[2] == before["sessions/split.jsonl"].partition(b"\n")[2]
            for name in before.keys() - {"sessions/split.jsonl"}:
                assert (home / name).read_bytes() == before[name]
        else:
            with pytest.raises(SystemExit, match="Cannot snapshot"):
                cli.main(args)
            assert capsys.readouterr().out == ""
            with pytest.raises(SystemExit, match="Cannot snapshot"):
                cli.main(repair_args(home, "--provider", "codex-lb", "--session-id", "split", "--yes"))
            assert snapshot(home) == before


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_mounted_replacement_rolls_back_if_destination_path_was_swapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback_fails: bool
) -> None:
    from app import codex_session_sqlite

    _require_linux_write_lease(tmp_path)
    make_home(tmp_path)
    database = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        conn.commit()
    newer_db = tmp_path / "newer.sqlite"
    newer_db.write_bytes(database.read_bytes())
    with contextlib.closing(sqlite3.connect(newer_db)) as conn, conn:
        conn.execute("UPDATE threads SET title = 'Restored Newer' WHERE id = 'unrelated'")
        conn.commit()
    newer_bytes = newer_db.read_bytes()

    connect = codex_session_sqlite.connect_sqlite
    exchange = codex_session_sqlite._exchange_files
    calls = 0

    def reject_write(path: Path, *, read_only: bool = False):
        if path == database and not read_only:
            raise sqlite3.OperationalError("unable to open database file")
        return connect(path, read_only=read_only)

    def swap_newer_db_before_publish(replacement: Path, target: Path) -> None:
        nonlocal calls
        if target == database:
            calls += 1
            if calls == 1:
                newer_db.replace(database)
            elif calls == 2 and rollback_fails:
                raise OSError("rollback exchange failed")
        exchange(replacement, target)

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", reject_write)
    monkeypatch.setattr(codex_session_sqlite, "_exchange_files", swap_newer_db_before_publish)
    pattern = "rollback failed" if rollback_fails else "Database changed during replacement"
    with pytest.raises(SystemExit, match=pattern) as exc_info:
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert calls == 2
    if rollback_fails:
        displaced = list(tmp_path.glob(".codex-state-*/state_5.sqlite"))
        assert len(displaced) == 1
        assert displaced[0].read_bytes() == newer_bytes
        assert str(displaced[0]) in str(exc_info.value)
    else:
        assert not list(tmp_path.glob(".codex-state-*"))
        assert database.read_bytes() == newer_bytes


def test_mounted_jsonl_only_repair_guards_source_before_jsonl_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    from app import codex_session_sqlite

    _require_linux_write_lease(tmp_path, lease_type=fcntl.F_RDLCK)
    make_home(tmp_path)
    database = tmp_path / "state_5.sqlite"
    before_jsonl = (tmp_path / "sessions/split.jsonl").read_bytes()
    connect = codex_session_sqlite.connect_sqlite

    def deny_mount(path: Path, *, read_only: bool = False):
        if path == database:
            raise sqlite3.OperationalError("unable to open database file")
        return connect(path, read_only=read_only)

    monkeypatch.setattr(codex_session_sqlite, "connect_sqlite", deny_mount)
    # Hold the database open for write so the mounted read lease cannot be established.
    with database.open("r+b"):
        with pytest.raises(SystemExit, match="Cannot obtain read lease"):
            cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert (tmp_path / "sessions/split.jsonl").read_bytes() == before_jsonl


def test_clean_wal_preview_leaves_no_sidecars_and_reads_active_wal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_home(tmp_path)
    database = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert not (tmp_path / "state_5.sqlite-wal").exists()
    assert not (tmp_path / "state_5.sqlite-shm").exists()

    cli.main(
        ["codex-sessions", "metadata-mismatches", "--provider", "codex-lb", "--codex-home", str(tmp_path), "--json"]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["mismatches"] == [{"session_id": "split", "providers": ["codex-lb", "openai"]}]
    assert not (tmp_path / "state_5.sqlite-wal").exists()
    assert not (tmp_path / "state_5.sqlite-shm").exists()

    # Committed WAL data in an active -wal sidecar is still read.
    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        conn.commit()
        cli.main(
            ["codex-sessions", "metadata-mismatches", "--provider", "codex-lb", "--codex-home", str(tmp_path), "--json"]
        )
    result_wal = json.loads(capsys.readouterr().out)
    assert result_wal["mismatches"] == []


def test_backup_database_times_out_promptly_on_competing_lock(tmp_path: Path) -> None:
    from app import codex_session_sqlite

    db_path = tmp_path / "locked.sqlite"
    with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO threads VALUES ('s1')")

    locker = sqlite3.connect(db_path)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        with contextlib.closing(sqlite3.connect(db_path)) as source:
            with pytest.raises(TimeoutError, match="Timed out backing up"):
                codex_session_sqlite.backup_database(source, tmp_path / "backup.sqlite", timeout_seconds=0.2)
    finally:
        locker.rollback()
        locker.close()


def test_symlinked_sessions_root_deduplicates_jsonl_while_keeping_distinct_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    archive = home / "archived_sessions"
    archive.mkdir()
    record = {"type": "session_meta", "payload": {"id": "dup", "model_provider": "openai"}}
    first = archive / "one.jsonl"
    second = archive / "two.jsonl"
    first.write_bytes(json.dumps(record).encode() + b"\nbody1\n")
    second.write_bytes(json.dumps(record).encode() + b"\nbody2\n")
    _symlink_or_skip(home / "sessions", archive, target_is_directory=True)
    with contextlib.closing(sqlite3.connect(home / "state_5.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT)")
        conn.execute("INSERT INTO threads VALUES ('dup', 'openai')")

    cli.main(repair_args(home, "--provider", "codex-lb", "--session-id", "dup", "--yes"))
    assert json.loads(first.read_bytes().splitlines()[0])["payload"]["model_provider"] == "codex-lb"
    assert json.loads(second.read_bytes().splitlines()[0])["payload"]["model_provider"] == "codex-lb"
    with sqlite3.connect(home / "state_5.sqlite") as conn:
        assert conn.execute("SELECT model_provider FROM threads WHERE id='dup'").fetchone() == ("codex-lb",)


def test_staged_update_rechecks_already_matching_selected_rows_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.codex_session_repair as repair

    make_home(tmp_path)
    state_path = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(state_path)) as conn, conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        conn.execute("UPDATE threads SET model_provider = 'codex-lb' WHERE id = 'unrelated'")
        conn.commit()
    before_split_jsonl = (tmp_path / "sessions/split.jsonl").read_bytes()
    before_unrelated_jsonl = (tmp_path / "sessions/unrelated.jsonl").read_bytes()

    real_stage = repair._stage_state_updates
    mutated = False

    def race_before_stage(transactions: Any, path: Path, rows: Any, provider: str, progress: Any) -> None:
        nonlocal mutated
        if not mutated:
            mutated = True
            with contextlib.closing(sqlite3.connect(state_path)) as raced, raced:
                raced.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'unrelated'")
        real_stage(transactions, path, rows, provider, progress)

    monkeypatch.setattr(repair, "_stage_state_updates", race_before_stage)
    with pytest.raises(SystemExit, match="Session changed before SQLite update: unrelated"):
        cli.main(
            repair_args(
                tmp_path, "--provider", "codex-lb", "--session-id", "split", "--session-id", "unrelated", "--yes"
            )
        )
    assert mutated
    assert (tmp_path / "sessions/split.jsonl").read_bytes() == before_split_jsonl
    assert (tmp_path / "sessions/unrelated.jsonl").read_bytes() == before_unrelated_jsonl
    with sqlite3.connect(state_path) as conn:
        assert conn.execute("SELECT id, model_provider FROM threads ORDER BY id").fetchall() == [
            ("split", "openai"),
            ("unrelated", "openai"),
        ]


def test_interrupt_propagates_when_stderr_broken_pipe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.codex_session_repair as repair

    make_home(tmp_path)
    broken = False

    class BrokenStream:
        def write(self, text: str) -> int:
            if broken:
                raise BrokenPipeError("broken stderr")
            return len(text)

        def flush(self) -> None:
            if broken:
                raise BrokenPipeError("broken stderr")

    def interrupted(*args: object, **kwargs: object) -> None:
        nonlocal broken
        broken = True
        raise KeyboardInterrupt

    monkeypatch.setattr(repair, "_verify", interrupted)
    monkeypatch.setattr(sys, "stderr", BrokenStream())
    monkeypatch.setattr(sys, "__stderr__", None)
    with pytest.raises(KeyboardInterrupt):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    backups = list((tmp_path / "backups/session-metadata-repair").glob("repair-*"))
    assert len(backups) == 1
    assert f"retained backup at {backups[0]}" in capsys.readouterr().out


def test_sqlite_trigger_modifying_unrelated_session_is_rejected(tmp_path: Path) -> None:
    make_home(tmp_path)
    state_path = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(state_path)) as conn, conn:
        conn.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        conn.execute(
            "CREATE TRIGGER side_effect AFTER UPDATE OF model_provider ON threads "
            "BEGIN UPDATE threads SET title = 'Mutated' WHERE id = 'unrelated'; END"
        )
    before_jsonl = (tmp_path / "sessions/split.jsonl").read_bytes()
    with pytest.raises(SystemExit, match="Unexpected SQLite side effects"):
        cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert (tmp_path / "sessions/split.jsonl").read_bytes() == before_jsonl
    with sqlite3.connect(state_path) as conn:
        assert conn.execute("SELECT * FROM threads ORDER BY id").fetchall() == [
            ("split", "openai", "Keep"),
            ("unrelated", "openai", "Keep"),
        ]


def test_connect_sqlite_reads_wal_commit_before_first_page_read(tmp_path: Path) -> None:
    from app import codex_session_sqlite

    db_path = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT)")
        conn.execute("INSERT INTO threads VALUES ('s1', 'openai')")
    assert not (tmp_path / "state_5.sqlite-wal").exists()

    with contextlib.closing(codex_session_sqlite.connect_sqlite(db_path, read_only=True)) as reader:
        with contextlib.closing(sqlite3.connect(db_path)) as writer, writer:
            writer.execute("UPDATE threads SET model_provider = 'codex-lb' WHERE id = 's1'")
        assert reader.execute("SELECT model_provider FROM threads WHERE id = 's1'").fetchone() == ("codex-lb",)


def test_wal_jsonl_only_repair_holds_sqlite_write_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.codex_session_repair as repair

    make_home(tmp_path)
    state_path = tmp_path / "state_5.sqlite"
    with contextlib.closing(sqlite3.connect(state_path)) as conn, conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    before_jsonl = (tmp_path / "sessions/split.jsonl").read_bytes()

    with contextlib.closing(sqlite3.connect(state_path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(SystemExit, match="database is locked"):
                cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
        finally:
            writer.rollback()
    assert (tmp_path / "sessions/split.jsonl").read_bytes() == before_jsonl

    real_rewrite = repair._rewrite
    checked_lock = False

    def assert_locked_during_rewrite(item: Any, header: bytes, progress: Any) -> None:
        nonlocal checked_lock
        checked_lock = True
        with contextlib.closing(sqlite3.connect(state_path, timeout=0)) as contender:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                contender.execute("UPDATE threads SET model_provider = 'openai' WHERE id = 'split'")
        real_rewrite(item, header, progress)

    monkeypatch.setattr(repair, "_rewrite", assert_locked_during_rewrite)
    cli.main(repair_args(tmp_path, "--provider", "codex-lb", "--session-id", "split", "--yes"))
    assert checked_lock
    rewritten_header = json.loads((tmp_path / "sessions/split.jsonl").read_bytes().splitlines()[0])
    assert rewritten_header["payload"]["model_provider"] == "codex-lb"
