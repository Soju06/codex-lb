"""Typed evidence and eligibility for Chat zero-event retries."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

logger = logging.getLogger("app.modules.proxy.service")


class ZeroEventFailureKind(StrEnum):
    PEER_1011 = "peer_1011"
    NO_CLOSE_FRAME = "no_close_frame"


def classify_zero_event_failure(
    *, close_origin: str, close_code: int | None, error_message: str
) -> ZeroEventFailureKind | None:
    if close_origin == "peer" and close_code == 1011 and "keepalive ping timeout" in error_message.lower():
        return ZeroEventFailureKind.PEER_1011
    if close_origin == "none" and close_code is None and "no close frame received or sent" in error_message.lower():
        return ZeroEventFailureKind.NO_CLOSE_FRAME
    return None


@dataclass(frozen=True, slots=True)
class ZeroEventAttemptEvidence:
    failure_kind: ZeroEventFailureKind
    close_origin: Literal["peer", "local", "none", "unknown"]
    close_code: int | None
    sent_unconfirmed: bool
    application_event_seen: bool
    downstream_business_yielded: bool


@dataclass(frozen=True, slots=True)
class ZeroEventPendingSettlement:
    """Evidence and the idempotent fallback for a denied replacement.

    The coordinator clears the pending flag before calling settle_failure.
    It must do so on cancellation or timeout after handoff as well as denial.
    Before handoff it can instead cancel the Future to leave cleanup with the reader.
    """

    evidence: ZeroEventAttemptEvidence
    settle_failure: Callable[[], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class ZeroEventRetryIdentity:
    account_id: str
    lite_frame_digest: str | None
    cache_identity: str


def zero_event_identity_matches(
    current: ZeroEventRetryIdentity | None, replacement: ZeroEventRetryIdentity | None
) -> bool:
    return current is not None and current == replacement


def is_zero_event_retry_eligible(
    evidence: ZeroEventAttemptEvidence,
    *,
    budget_remaining: bool,
    deadline_live: bool,
    cancelled: bool,
) -> bool:
    if cancelled or not deadline_live or not budget_remaining:
        return False
    if not evidence.sent_unconfirmed or evidence.application_event_seen or evidence.downstream_business_yielded:
        return False
    if evidence.failure_kind is ZeroEventFailureKind.PEER_1011:
        return evidence.close_origin == "peer" and evidence.close_code == 1011
    if evidence.failure_kind is ZeroEventFailureKind.NO_CLOSE_FRAME:
        return evidence.close_origin == "none" and evidence.close_code is None
    return False


_current_evidence: ContextVar[ZeroEventAttemptEvidence | None] = ContextVar("zero_event_attempt_evidence", default=None)


def record_zero_event_evidence(evidence: ZeroEventAttemptEvidence | None) -> None:
    _current_evidence.set(evidence)


def take_zero_event_evidence() -> ZeroEventAttemptEvidence | None:
    return _current_evidence.get()


def log_zero_event_decision(
    *,
    request_id: str,
    attempt: int,
    evidence: ZeroEventAttemptEvidence | None,
    outcome: str,
    stop_reason: str | None = None,
) -> None:
    logger.info(
        "chat_bridge_zero_event_retry request_id=%s attempt=%d failure_kind=%s close_origin=%s "
        "close_code=%s application_event_seen=%s downstream_business_yielded=%s outcome=%s stop_reason=%s",
        request_id,
        attempt,
        evidence.failure_kind.value if evidence else None,
        evidence.close_origin if evidence else None,
        evidence.close_code if evidence else None,
        evidence.application_event_seen if evidence else None,
        evidence.downstream_business_yielded if evidence else None,
        outcome,
        stop_reason,
    )
