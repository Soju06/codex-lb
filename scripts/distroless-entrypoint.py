from __future__ import annotations

import os
import signal
import subprocess
import sys
from types import FrameType


class SupervisionState:
    """Mutable because signal handlers and the main wait path share evolving child state."""

    __slots__ = ("abort_on_signal", "child", "first_signal", "pending_signals")

    def __init__(self) -> None:
        self.first_signal: int | None = None
        self.pending_signals: list[int] = []
        self.child: subprocess.Popen[bytes] | None = None
        self.abort_on_signal: bool = False


def _signal_child(child: subprocess.Popen[bytes], signum: int) -> None:
    try:
        os.kill(child.pid, signum)
    except ProcessLookupError:
        return


def _migration_status(first_signal: int | None, child_returncode: int) -> int:
    if first_signal is not None:
        return 128 + first_signal
    if child_returncode < 0:
        return 128 + abs(child_returncode)
    return child_returncode


def run_migration(
    state: SupervisionState | None = None,
    *,
    restore_handlers: bool = True,
) -> int:
    if state is None:
        state = SupervisionState()

    def forward_signal(signum: int, _frame: FrameType | None) -> None:
        if state.first_signal is None:
            state.first_signal = signum
        if state.abort_on_signal:
            raise SystemExit(128 + state.first_signal)
        if state.child is None:
            state.pending_signals.append(signum)
            return
        _signal_child(state.child, signum)

    previous_sigterm = signal.signal(signal.SIGTERM, forward_signal)
    previous_sigint = signal.signal(signal.SIGINT, forward_signal)
    # Inherited SIG_IGN auto-reaps children before waitid can observe them.
    previous_sigchld = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    blocked_signals = {signal.SIGTERM, signal.SIGINT}
    try:
        try:
            child = subprocess.Popen([sys.executable, "-m", "app.db.migrate", "upgrade"])
        except OSError:
            if state.first_signal is not None:
                return _migration_status(state.first_signal, 0)
            raise
        state.child = child
        for signum in state.pending_signals:
            _signal_child(child, signum)
        state.pending_signals.clear()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        state.child = None
        child_returncode = child.wait()
    finally:
        signal.signal(signal.SIGCHLD, previous_sigchld)
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked_signals)
        try:
            pending_signals = signal.sigpending() & blocked_signals
        finally:
            # Unmask while forward_signal is still installed so any stop signal
            # arriving after sigpending() is recorded rather than discarded by
            # PID 1's SIG_DFL disposition.
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        if state.first_signal is None and not pending_signals:
            if restore_handlers:
                signal.signal(signal.SIGTERM, previous_sigterm)
                signal.signal(signal.SIGINT, previous_sigint)
            else:
                if previous_sigterm == signal.SIG_IGN:
                    signal.signal(signal.SIGTERM, previous_sigterm)
                if previous_sigint == signal.SIG_IGN:
                    signal.signal(signal.SIGINT, previous_sigint)
        # An interrupted launcher exits immediately. Keep its handlers in place
        # so a later stop signal cannot replace the recorded status on that path.
    return _migration_status(state.first_signal, child_returncode)


def main() -> int:
    state = SupervisionState()
    migration_status = run_migration(state, restore_handlers=False)
    if migration_status != 0:
        return migration_status
    os.environ["CODEX_LB_DATABASE_MIGRATE_ON_STARTUP"] = "false"
    state.abort_on_signal = True
    if state.first_signal is not None:
        return _migration_status(state.first_signal, 0)
    # app.cli, not `fastapi run`: the CLI wires ws_max_size (websocket ingress
    # budget) and timeout_keep_alive into uvicorn, matching docker-entrypoint.sh.
    os.execv(sys.executable, [sys.executable, "-m", "app.cli", "--host", "0.0.0.0", "--port", "2455"])


if __name__ == "__main__":
    raise SystemExit(main())
