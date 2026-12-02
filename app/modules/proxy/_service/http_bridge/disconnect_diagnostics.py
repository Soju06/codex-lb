"""Request-scoped observability for an upstream bridge disconnect."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.modules.proxy._service.support import _WebSocketRequestState

logger = logging.getLogger("app.modules.proxy.service")


@dataclass(slots=True)
class _DisconnectReplayTrace:
    task: asyncio.Task[object] | None = field(default_factory=asyncio.current_task)
    blockers: dict[tuple[int, int], str] = field(default_factory=dict)
    evaluated_attempts: dict[int, int] = field(default_factory=dict)
    shared_blocker: str | None = None
    attempted_request: tuple[int, int] | None = None

    def block(self, reason: str, request: _WebSocketRequestState | None = None) -> None:
        if request is None:
            self.shared_blocker = self.shared_blocker or reason
        else:
            key = _disconnect_attempt_key(request)
            self.evaluated_attempts[key[0]] = key[1]
            self.blockers.setdefault(key, reason)

    def mark_attempted(self, request: _WebSocketRequestState, *, source_attempt: tuple[int, int] | None = None) -> None:
        key = source_attempt if source_attempt is not None else _disconnect_attempt_key(request)
        self.evaluated_attempts[key[0]] = key[1]
        self.attempted_request = key

    def outcome(self, attempt_identity: tuple[int, int], *, replayed: bool) -> tuple[str, str | None]:
        request_identity, ordinal = attempt_identity
        if self.evaluated_attempts.get(request_identity, ordinal) != ordinal:
            return "not_evaluated", "attempt_changed_after_close"
        if attempt_identity == self.attempted_request:
            return ("replayed", None) if replayed else ("attempt_failed", None)
        return "blocked", (
            self.shared_blocker
            if self.shared_blocker == "retry_admission_denied"
            else self.blockers.get(attempt_identity) or self.shared_blocker or "not_selected"
        )


_disconnect_replay_trace: ContextVar[_DisconnectReplayTrace | None] = ContextVar(
    "http_bridge_disconnect_replay_trace", default=None
)


def _current_disconnect_replay_trace() -> _DisconnectReplayTrace | None:
    trace = _disconnect_replay_trace.get()
    return trace if trace is not None and trace.task is asyncio.current_task() else None


def _disconnect_attempt_key(request: _WebSocketRequestState) -> tuple[int, int]:
    return id(request), request.response_create_attempt_count


def _disconnect_snapshot(request: _WebSocketRequestState) -> dict[str, object]:
    attempt = request.response_create_attempt
    return {
        "request_scope_id": request.disconnect_request_scope_id,
        "request_id_sha256": hashlib.sha256(
            (request.archive_request_id or request.request_id).encode("utf-8", errors="surrogatepass")
        ).hexdigest(),
        "attempt": attempt.ordinal if attempt is not None else request.response_create_attempt_count,
        "acceptance": (
            "accepted"
            if attempt is not None and attempt.disconnect_accepted
            else "sent_unconfirmed"
            if request.response_create_attempt_count
            else "not_sent"
        ),
        "event_count": attempt.disconnect_event_count if attempt is not None else 0,
        "recent_event_types": list(attempt.disconnect_event_types or ()) if attempt is not None else [],
        "upstream_output_seen": attempt.disconnect_output_seen if attempt is not None else False,
        "downstream_visible": request.downstream_visible,
        "request_output_yielded_at_close": request.disconnect_output_yielded,
        "chat_lite": request.chat_lite_bridge_selected,
    }


def _log_disconnect_snapshots(
    snapshots: list[tuple[tuple[int, int], dict[str, object]]],
    trace: _DisconnectReplayTrace,
    *,
    close_code: int | None,
    classification: str,
    close_generation: int,
    replayed: bool,
    interrupted: bool,
) -> None:
    for identity, snapshot in snapshots:
        outcome, reason = trace.outcome(identity, replayed=replayed)
        if interrupted and reason == "not_selected":
            outcome, reason = "not_evaluated", "retry_path_interrupted"
        logger.warning(
            "http_bridge_disconnect %s",
            json.dumps(
                {
                    **snapshot,
                    "close_code": close_code,
                    "close_generation": close_generation,
                    "classification": classification,
                    "replay_outcome": outcome,
                    "replay_reason": reason,
                },
                separators=(",", ":"),
            ),
        )
