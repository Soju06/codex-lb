"""Request-local recovery state for streaming subscription Chat on a local HTTP bridge."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.core.clients.native_egress import NativeWebSocketOpenTimeout
from app.core.clients.proxy import ProxyResponseError
from app.core.clock import Clock, Scheduler
from app.core.errors import openai_error
from app.core.openai.dispatch_recovery import ChatPreDispatchRetry, ChatZeroEventRetry
from app.core.utils.shared_future import _await_task_deferring_cancellation
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventPendingSettlement,
    ZeroEventRetryIdentity,
    log_zero_event_decision,
)

if TYPE_CHECKING:
    from app.modules.proxy._service.support import _HTTPBridgeSession, _WebSocketRequestState

logger = logging.getLogger("app.modules.proxy.service")
_CHAT_QUOTA_ACCOUNT_LIMIT = 64
_CHAT_RECONNECT_DELAYS = (0.1, 0.2, 0.4)


@dataclass(slots=True)
class _ChatBridgeRecovery:
    deadline: float
    quota_rejections: dict[str, int | float | None] = field(default_factory=dict)
    reconnects: int = 0
    unsent_owner: str | None = None
    retry: ChatPreDispatchRetry | None = None
    fresh_tool_replay: bool = False
    zero_event_retry: ChatZeroEventRetry | None = None
    zero_event_reconnects: int = 0
    zero_event_dispatched: bool = False
    zero_event_pending: _ChatZeroEventReplacement | None = None
    business_output_yielded: bool = False

    def check_deadline(self, clock: Clock, *, request_id: str) -> None:
        if clock.monotonic() >= self.deadline:
            logger.info("chat_bridge_recovery_stop request_id=%s reason=deadline", request_id)
            raise ProxyResponseError(504, openai_error("upstream_request_timeout", "Chat bridge request timed out"))

    async def backoff(
        self, exc: ProxyResponseError, *, reason: str, request_id: str, clock: Clock, scheduler: Scheduler
    ) -> None:
        retry = self.retry
        max_retries = retry.max_retries if retry is not None else len(_CHAT_RECONNECT_DELAYS)
        if retry is None:
            self.check_deadline(clock, request_id=request_id)
        if self.reconnects >= max_retries:
            logger.info("chat_bridge_recovery_stop request_id=%s reason=reconnect_budget", request_id)
            # Keep the established transport code and local v1 provenance.
            if retry is None:
                exc.payload["error"]["message"] = "Chat bridge pre-send reconnect budget exhausted"
            raise exc
        delay = retry.delay(self.reconnects) if retry is not None else _CHAT_RECONNECT_DELAYS[self.reconnects]
        if retry is not None and (not await retry.can_retry() or delay >= self.deadline - clock.monotonic()):
            raise exc
        self.reconnects += 1
        logger.info(
            "chat_bridge_pre_send_reconnect request_id=%s reason=%s retry=%d", request_id, reason, self.reconnects
        )
        await scheduler.sleep(min(delay, self.deadline - clock.monotonic()))
        if retry is not None:
            if not await retry.can_retry() or clock.monotonic() >= self.deadline:
                raise exc
        else:
            self.check_deadline(clock, request_id=request_id)

    def exclude_rejected_account(self, rejection: _ChatBridgeQuotaRejected, *, request_id: str) -> None:
        if rejection.account_id in self.quota_rejections:
            reason = "quota_no_progress"
        elif len(self.quota_rejections) >= _CHAT_QUOTA_ACCOUNT_LIMIT:
            reason = "quota_account_budget"
        else:
            self.quota_rejections[rejection.account_id] = rejection.resets_at
            self.unsent_owner = None
            self.fresh_tool_replay |= rejection.fresh_tool_replay
            logger.info(
                "chat_bridge_quota_switch request_id=%s rejected_account_id=%s excluded_count=%d",
                request_id,
                rejection.account_id,
                len(self.quota_rejections),
            )
            return
        logger.info("chat_bridge_recovery_stop request_id=%s reason=%s", request_id, reason)
        raise ProxyResponseError(503, openai_error(reason, "Chat account recovery stopped before pool exhaustion"))


@dataclass(slots=True)
class _ChatZeroEventReplacement:
    original: _WebSocketRequestState
    session: _HTTPBridgeSession
    settlement: ZeroEventPendingSettlement
    reader: asyncio.Task[None] | None = None

    @property
    def identity(self) -> ZeroEventRetryIdentity | None:
        return self.original.zero_event_identity

    async def settle_failure(self, *, scheduler: Scheduler, reason: str) -> None:
        self.original.zero_event_pending_settlement = False
        log_zero_event_decision(
            request_id=self.original.request_id,
            attempt=1,
            evidence=self.settlement.evidence,
            outcome=reason if reason in {"cancelled", "deadline"} else "ineligible",
            stop_reason=reason,
        )

        async def settle() -> bool:
            return await self.settlement.settle_failure()

        task = scheduler.create_task(settle())
        _, cancellation = await _await_task_deferring_cancellation(task)
        if cancellation is not None:
            raise cancellation


class _ChatZeroEventHandoff(Exception):
    """Unwind the original event iterator without publishing an intermediate failure."""


class _ChatZeroEventIdentityMismatch(ProxyResponseError):
    def __init__(self) -> None:
        super().__init__(502, openai_error("stream_incomplete", "Zero-event replacement identity changed"))


@dataclass(frozen=True, slots=True)
class _ChatBridgeQuotaRejected(Exception):
    account_id: str
    resets_at: int | float | None
    fresh_tool_replay: bool = False


def _chat_retryable_pre_send_transport(exc: ProxyResponseError, *, configured: bool) -> bool:
    return (
        exc.local_websocket_dial_failure
        or isinstance(exc, _HTTPBridgeExpiredBeforeDispatch)
        or (configured and isinstance(exc.__cause__, NativeWebSocketOpenTimeout))
    )


class _HTTPBridgeExpiredBeforeDispatch(ProxyResponseError):
    def __init__(self) -> None:
        super().__init__(502, openai_error("upstream_unavailable", "HTTP responses session bridge is retiring"))
