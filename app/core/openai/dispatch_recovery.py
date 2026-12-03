"""Opt-in Chat dispatch evidence; never deserialize it from an upstream error."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal, TypedDict

DISPATCH_RECOVERY_HEADER = "x-codex-lb-dispatch-recovery"
DISPATCH_RECOVERY_FIELD = "codex_lb_dispatch"
CHAT_TRANSPORT_TERMINAL_CODES = frozenset(
    {
        "websocket_connection_limit_reached",
        "websocket_service_restart",
        "websocket_no_close_frame",
        "websocket_closed_before_completed_1000",
    }
)
CHAT_RETRY_HEADER = "x-codex-lb-pre-dispatch-retry"
_CHAT_RETRY_VALUE = re.compile(
    r"[ \t]*v=1[ \t]*;[ \t]*retries=([0-5])[ \t]*;[ \t]*initial-backoff-ms=([0-9]{1,5})[ \t]*"
)
ZERO_EVENT_RETRY_HEADER = "x-codex-lb-zero-event-retry"
_ZERO_EVENT_RETRY_VALUE = re.compile(
    r"[ \t]*v=1[ \t]*;[ \t]*retries=([0-1])[ \t]*;[ \t]*initial-backoff-ms=([0-9]{1,5})[ \t]*"
)

type ChatDispatchState = Literal["not_dispatched", "unconfirmed", "accepted"]


class ChatDispatchDetail(TypedDict):
    version: Literal[1]
    state: ChatDispatchState
    retryable: bool


def chat_dispatch_detail(state: ChatDispatchState) -> ChatDispatchDetail:
    return {"version": 1, "state": state, "retryable": state == "not_dispatched"}


@dataclass(slots=True)
class ChatPreDispatchRetry:
    max_retries: int
    initial_backoff_ms: int
    poll_disconnect: Callable[[], Awaitable[bool]] | None = None
    disconnected: bool = False
    output_started: bool = False

    def delay(self, index: int) -> float:
        return min(10_000, self.initial_backoff_ms * 2**index) / 1000

    async def is_disconnected(self) -> bool:
        if not self.disconnected and self.poll_disconnect is not None:
            self.disconnected = await self.poll_disconnect()
        return self.disconnected

    async def can_retry(self) -> bool:
        return not await self.is_disconnected() and not self.output_started


def parse_chat_retry(values: Sequence[str]) -> ChatPreDispatchRetry:
    match = _CHAT_RETRY_VALUE.fullmatch(values[0]) if len(values) == 1 else None
    if match is None or int(match[2]) > 10_000:
        raise ValueError("Expected v=1; retries=0..5; initial-backoff-ms=0..10000")
    return ChatPreDispatchRetry(int(match[1]), int(match[2]))


@dataclass(slots=True)
class ChatZeroEventRetry:
    max_retries: int
    initial_backoff_ms: int

    def delay(self, index: int) -> float:
        return min(10_000, self.initial_backoff_ms * 2**index) / 1000


def parse_chat_zero_event_retry(values: Sequence[str]) -> ChatZeroEventRetry | None:
    match = _ZERO_EVENT_RETRY_VALUE.fullmatch(values[0]) if len(values) == 1 else None
    if match is None or int(match[2]) > 10_000:
        return None
    return ChatZeroEventRetry(int(match[1]), int(match[2]))


@dataclass(slots=True)
class LocalChatDispatchEvidence:
    """Shared by every in-process bridge attempt for one downstream request."""

    attempts: int = 0
    accepted: bool = False
    exclusive: bool = True
    report: bool = True
    retry: ChatPreDispatchRetry | None = None

    def transport_failure(self) -> ChatDispatchState | None:
        if not self.report or not self.exclusive or not self.attempts:
            return None
        return "accepted" if self.accepted else "unconfirmed"
