from __future__ import annotations

import os
import runpy
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, FunctionType
from typing import Final, Protocol, runtime_checkable

import pytest

if not hasattr(signal, "SIGCHLD") or not all(
    hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOWAIT", "CLD_EXITED")
):
    pytest.skip("requires POSIX SIGCHLD and waitid", allow_module_level=True)

pytestmark = pytest.mark.unit

ENTRYPOINT: Final = Path(__file__).parents[2] / "scripts/distroless-entrypoint.py"
CHILD_PID: Final = 4242

type ParentSignalHandler = Callable[[int, FrameType | None], None]


@runtime_checkable
class MigrationRunner(Protocol):
    def __call__(self) -> int: ...


@dataclass(frozen=True, slots=True)
class WaitObservation:
    si_pid: int
    si_uid: int = 0
    si_signo: int = signal.SIGCHLD
    si_status: int = 0
    si_code: int = os.CLD_EXITED


class SignalHarness:
    __slots__ = ("kill_attempts", "parent_handler", "waitid_calls")

    def __init__(self) -> None:
        self.parent_handler: ParentSignalHandler | None = None
        self.kill_attempts: list[tuple[int, int]] = []
        self.waitid_calls: list[tuple[int, int, int]] = []


class FakeChild:
    pid: int = CHILD_PID

    def __init__(self, harness: SignalHarness) -> None:
        self._harness = harness
        self.returncode: int | None = None

    def wait(self) -> int:
        assert self._harness.waitid_calls == [(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)]
        handler = self._harness.parent_handler
        assert handler is not None
        handler(signal.SIGTERM, None)
        assert self.returncode is None
        self.returncode = 0
        return self.returncode


def test_signal_after_exit_observation_does_not_target_stale_child_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    run_migration = namespace["run_migration"]
    assert isinstance(run_migration, MigrationRunner)
    harness = SignalHarness()

    def fake_popen(command: list[str]) -> FakeChild:
        assert command == [sys.executable, "-m", "app.db.migrate", "upgrade"]
        return FakeChild(harness)

    def fake_signal(
        _signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        if callable(handler):
            harness.parent_handler = handler
        elif _signum == signal.SIGINT:
            # A second stop signal arriving immediately after restoration
            # would raise via the launcher's previous SIGINT handler.
            raise KeyboardInterrupt
        return signal.SIG_DFL

    def record_kill(pid: int, signum: int) -> None:
        harness.kill_attempts.append((pid, signum))

    def observe_exit(idtype: int, pid: int, options: int) -> WaitObservation:
        harness.waitid_calls.append((idtype, pid, options))
        return WaitObservation(si_pid=pid)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(os, "kill", record_kill)
    monkeypatch.setattr(os, "waitid", observe_exit)

    try:
        status = run_migration()
    except KeyboardInterrupt:
        pytest.fail("later SIGINT replaced the latched SIGTERM exit")

    assert status == 143
    assert harness.kill_attempts == [], f"stale os.kill attempts after child exit observation: {harness.kill_attempts}"


def test_signals_during_spawn_are_forwarded_and_first_signal_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    run_migration = namespace["run_migration"]
    assert isinstance(run_migration, MigrationRunner)
    harness = SignalHarness()

    class CompletedChild:
        pid = CHILD_PID

        def wait(self) -> int:
            return 0

    def fake_signal(
        _signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        if callable(handler):
            harness.parent_handler = handler
        return signal.SIG_DFL

    def fake_popen(_command: list[str]) -> CompletedChild:
        handler = harness.parent_handler
        assert handler is not None
        handler(signal.SIGINT, None)
        handler(signal.SIGTERM, None)
        return CompletedChild()

    def record_kill(pid: int, signum: int) -> None:
        harness.kill_attempts.append((pid, signum))

    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(os, "kill", record_kill)
    monkeypatch.setattr(os, "waitid", lambda *_args: WaitObservation(si_pid=CHILD_PID))

    assert run_migration() == 130
    assert harness.kill_attempts == [(CHILD_PID, signal.SIGINT), (CHILD_PID, signal.SIGTERM)]


def test_popen_oserror_after_signal_returns_signal_status(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    run_migration = namespace["run_migration"]
    assert isinstance(run_migration, MigrationRunner)
    harness = SignalHarness()

    def fake_signal(
        _signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        if callable(handler):
            harness.parent_handler = handler
        return signal.SIG_DFL

    def interrupted_popen(_command: list[str]) -> object:
        handler = harness.parent_handler
        assert handler is not None
        handler(signal.SIGTERM, None)
        raise OSError("interrupted spawn")

    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(subprocess, "Popen", interrupted_popen)

    assert run_migration() == 143


def test_popen_oserror_without_signal_reraises(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    run_migration = namespace["run_migration"]
    assert isinstance(run_migration, MigrationRunner)

    def fake_signal(
        _signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        return signal.SIG_DFL

    def failing_popen(_command: list[str]) -> object:
        raise FileNotFoundError("missing python")

    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(subprocess, "Popen", failing_popen)

    with pytest.raises(FileNotFoundError, match="missing python"):
        run_migration()


def test_pending_signal_during_restore_keeps_handlers_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    run_migration = namespace["run_migration"]
    assert isinstance(run_migration, MigrationRunner)
    harness = SignalHarness()
    pending = False

    class CompletedChild:
        pid = CHILD_PID

        def wait(self) -> int:
            return 0

    def fake_signal(
        signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        if callable(handler):
            harness.parent_handler = handler
        elif signum in (signal.SIGTERM, signal.SIGINT):
            raise AssertionError("handlers must not be restored while stop signal is pending")
        return signal.SIG_DFL

    def fake_sigmask(how: int, mask: set[int]) -> set[int]:
        nonlocal pending
        if how == signal.SIG_BLOCK:
            pending = True
        elif how == signal.SIG_SETMASK and pending:
            pending = False
            handler = harness.parent_handler
            assert handler is not None
            handler(signal.SIGTERM, None)
        return set()

    def fake_sigpending() -> set[int]:
        return {signal.SIGTERM} if pending else set()

    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(signal, "pthread_sigmask", fake_sigmask)
    monkeypatch.setattr(signal, "sigpending", fake_sigpending)
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd: CompletedChild())
    monkeypatch.setattr(os, "waitid", lambda *_args: WaitObservation(si_pid=CHILD_PID))

    assert run_migration() == 143


def test_signal_after_pending_check_is_recorded_instead_of_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    run_migration = namespace["run_migration"]
    assert isinstance(run_migration, MigrationRunner)
    current_handlers: dict[int, ParentSignalHandler | signal.Handlers] = {
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGINT: signal.SIG_DFL,
    }
    blocked = False
    pending_after_check = False

    class CompletedChild:
        pid = CHILD_PID

        def wait(self) -> int:
            return 0

    def fake_signal(
        signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        previous = current_handlers.get(signum, signal.SIG_DFL)
        current_handlers[signum] = handler
        return previous

    def fake_sigpending() -> set[int]:
        nonlocal pending_after_check
        assert blocked
        # Signal arrives after sigpending() returns empty while still masked.
        pending_after_check = True
        return set()

    def fake_sigmask(how: int, _mask: set[int]) -> set[int]:
        nonlocal blocked, pending_after_check
        if how == signal.SIG_BLOCK:
            blocked = True
        elif how == signal.SIG_SETMASK:
            blocked = False
            if pending_after_check:
                pending_after_check = False
                handler = current_handlers[signal.SIGTERM]
                if callable(handler):
                    handler(signal.SIGTERM, None)
        return set()

    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(signal, "sigpending", fake_sigpending)
    monkeypatch.setattr(signal, "pthread_sigmask", fake_sigmask)
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd: CompletedChild())
    monkeypatch.setattr(os, "waitid", lambda *_args: WaitObservation(si_pid=CHILD_PID))

    assert run_migration() == 143
    assert callable(current_handlers[signal.SIGTERM])
    assert callable(current_handlers[signal.SIGINT])


def test_main_keeps_recording_handlers_until_execv_and_aborts_on_late_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    main_fn = namespace["main"]
    current_handlers: dict[int, ParentSignalHandler | signal.Handlers] = {
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGINT: signal.SIG_DFL,
    }
    exec_calls: list[tuple[str, list[str]]] = []

    class CompletedChild:
        pid = CHILD_PID

        def wait(self) -> int:
            return 0

    def fake_signal(
        signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        previous = current_handlers.get(signum, signal.SIG_DFL)
        current_handlers[signum] = handler
        return previous

    def fake_execv(path: str, argv: list[str]) -> None:
        exec_calls.append((path, argv))

    def fake_waitid(*_args: object) -> WaitObservation:
        return WaitObservation(si_pid=CHILD_PID)

    original_environ = os.environ.copy()
    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(signal, "sigpending", set)
    monkeypatch.setattr(signal, "pthread_sigmask", lambda _how, _mask: set())
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd: CompletedChild())
    monkeypatch.setattr(os, "waitid", fake_waitid)
    monkeypatch.setattr(os, "execv", fake_execv)

    def inject_late_signal_on_setmask(how: int, _mask: set[int]) -> set[int]:
        if how == signal.SIG_SETMASK:
            # Verify SIG_DFL was not restored and deliver late SIGTERM before execv.
            handler = current_handlers[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)
        return set()

    monkeypatch.setattr(signal, "pthread_sigmask", inject_late_signal_on_setmask)
    try:
        assert main_fn() == 143
        assert exec_calls == []
    finally:
        os.environ.clear()
        os.environ.update(original_environ)


def _setup_main_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[
    dict[str, object],
    dict[int, ParentSignalHandler | signal.Handlers],
    list[tuple[str, list[str]]],
    Callable[[str, list[str]], None],
]:
    namespace = runpy.run_path(str(ENTRYPOINT), run_name="distroless_entrypoint_under_test")
    current_handlers: dict[int, ParentSignalHandler | signal.Handlers] = {
        signal.SIGTERM: signal.SIG_DFL,
        signal.SIGINT: signal.SIG_DFL,
    }
    exec_calls: list[tuple[str, list[str]]] = []

    class CompletedChild:
        pid = CHILD_PID

        def wait(self) -> int:
            return 0

    def fake_signal(
        signum: int,
        handler: ParentSignalHandler | signal.Handlers,
    ) -> ParentSignalHandler | signal.Handlers:
        previous = current_handlers.get(signum, signal.SIG_DFL)
        current_handlers[signum] = handler
        return previous

    def fake_execv(path: str, argv: list[str]) -> None:
        exec_calls.append((path, argv))

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(signal, "signal", fake_signal)
    monkeypatch.setattr(signal, "sigpending", set)
    monkeypatch.setattr(signal, "pthread_sigmask", lambda _how, _mask: set())
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd: CompletedChild())
    monkeypatch.setattr(os, "waitid", lambda *_args: WaitObservation(si_pid=CHILD_PID))
    monkeypatch.setattr(os, "execv", fake_execv)
    return namespace, current_handlers, exec_calls, fake_execv


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"])
def test_main_aborts_when_signal_arrives_after_state_check_before_execv(
    monkeypatch: pytest.MonkeyPatch,
    signum: signal.Signals,
) -> None:
    namespace, current_handlers, exec_calls, fake_execv = _setup_main_harness(monkeypatch)
    main_fn = namespace["main"]
    assert isinstance(main_fn, FunctionType)

    class HandoffSignalOsProxy:
        def __getattr__(self, name: str) -> object:
            return getattr(os, name)

        @property
        def execv(self) -> Callable[[str, list[str]], None]:
            assert os.environ.get("CODEX_LB_DATABASE_MIGRATE_ON_STARTUP") == "false"
            handler = current_handlers[signum]
            assert callable(handler)
            handler(signum, None)
            return fake_execv

    monkeypatch.setitem(main_fn.__globals__, "os", HandoffSignalOsProxy())

    with pytest.raises(SystemExit) as exc_info:
        main_fn()

    assert exc_info.value.code == 128 + signum
    assert exec_calls == []


def test_main_aborts_when_signal_arrives_before_abort_mode_armed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace, current_handlers, exec_calls, _fake_execv = _setup_main_harness(monkeypatch)
    main_fn = namespace["main"]
    assert callable(main_fn)

    class SignalOnEnvWrite(dict[str, str]):
        def __setitem__(self, key: str, value: str) -> None:
            super().__setitem__(key, value)
            if key == "CODEX_LB_DATABASE_MIGRATE_ON_STARTUP":
                handler = current_handlers[signal.SIGTERM]
                assert callable(handler)
                handler(signal.SIGTERM, None)

    monkeypatch.setattr(os, "environ", SignalOnEnvWrite(os.environ))

    assert main_fn() == 143
    assert exec_calls == []
