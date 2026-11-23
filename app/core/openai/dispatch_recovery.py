"""Opt-in Chat dispatch evidence; never deserialize it from an upstream error."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

DISPATCH_RECOVERY_HEADER = "x-codex-lb-dispatch-recovery"
DISPATCH_RECOVERY_FIELD = "codex_lb_dispatch"

type ChatDispatchState = Literal["not_dispatched", "unconfirmed", "accepted"]


class ChatDispatchDetail(TypedDict):
    version: Literal[1]
    state: ChatDispatchState
    retryable: bool


def chat_dispatch_detail(state: ChatDispatchState) -> ChatDispatchDetail:
    return {"version": 1, "state": state, "retryable": state == "not_dispatched"}


@dataclass(slots=True)
class LocalChatDispatchEvidence:
    """Shared by every in-process bridge attempt for one downstream request."""

    attempts: int = 0
    accepted: bool = False
    exclusive: bool = True

    def transport_failure(self) -> ChatDispatchState | None:
        if not self.exclusive or not self.attempts:
            return None
        return "accepted" if self.accepted else "unconfirmed"
