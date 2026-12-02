from app.modules.proxy._service.http_bridge.upstream_events import _is_sse_comment_or_blank
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventAttemptEvidence,
    ZeroEventFailureKind,
    ZeroEventRetryIdentity,
    classify_zero_event_failure,
    is_zero_event_retry_eligible,
    record_zero_event_evidence,
    take_zero_event_evidence,
    zero_event_identity_matches,
)


def test_classify_exact_close_evidence():
    assert (
        classify_zero_event_failure(
            close_origin="peer",
            close_code=1011,
            error_message="received 1011 (internal error) keepalive ping timeout; then sent 1011",
        )
        is ZeroEventFailureKind.PEER_1011
    )
    assert (
        classify_zero_event_failure(
            close_origin="none",
            close_code=None,
            error_message="Upstream websocket closed before response.completed: no close frame received or sent",
        )
        is ZeroEventFailureKind.NO_CLOSE_FRAME
    )
    assert (
        classify_zero_event_failure(close_origin="local", close_code=1011, error_message="keepalive ping timeout")
        is None
    )
    assert (
        classify_zero_event_failure(
            close_origin="unknown", close_code=None, error_message="no close frame received or sent"
        )
        is None
    )
    assert classify_zero_event_failure(close_origin="none", close_code=None, error_message="generic 502") is None
    for reason in ("", "peer restarted"):
        assert (
            classify_zero_event_failure(close_origin="peer", close_code=1011, error_message=reason)
            is ZeroEventFailureKind.PEER_1011
        )


def test_close_origin_uses_frame_ordering():
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    from app.core.clients.proxy_websocket import _close_origin_from_exception

    frame = Close(1011, "keepalive ping timeout")
    assert _close_origin_from_exception(ConnectionClosedError(frame, frame, True)) == "peer"
    assert _close_origin_from_exception(ConnectionClosedError(frame, frame, False)) == "local"
    assert _close_origin_from_exception(ConnectionClosedError(None, None)) == "none"
    assert _close_origin_from_exception(ConnectionClosedError(frame, None)) == "peer"
    assert _close_origin_from_exception(ConnectionClosedError(None, frame)) == "local"


async def test_adapter_exposes_no_close_frame_origin():
    from websockets.exceptions import ConnectionClosedError

    from app.core.clients.proxy_websocket import WebsocketsUpstreamWebSocket

    class Connection:
        async def recv(self):
            raise ConnectionClosedError(None, None)

    message = await WebsocketsUpstreamWebSocket(Connection()).receive()
    assert message.close_origin == "none"
    assert message.close_code is None
    assert (
        classify_zero_event_failure(
            close_origin=message.close_origin, close_code=message.close_code, error_message=message.error or ""
        )
        is ZeroEventFailureKind.NO_CLOSE_FRAME
    )


def _evidence(**changes):
    base = dict(
        failure_kind=ZeroEventFailureKind.NO_CLOSE_FRAME,
        close_origin="none",
        close_code=None,
        sent_unconfirmed=True,
        application_event_seen=False,
        downstream_business_yielded=False,
    )
    base.update(changes)
    return ZeroEventAttemptEvidence(**base)


def test_exact_no_close_frame_is_eligible():
    assert is_zero_event_retry_eligible(_evidence(), budget_remaining=True, deadline_live=True, cancelled=False)


def test_peer_1011_is_eligible_only_with_peer_provenance():
    assert is_zero_event_retry_eligible(
        _evidence(failure_kind=ZeroEventFailureKind.PEER_1011, close_origin="peer", close_code=1011),
        budget_remaining=True,
        deadline_live=True,
        cancelled=False,
    )
    for origin, code in (("local", 1011), ("peer", 1001), ("unknown", 1011)):
        assert not is_zero_event_retry_eligible(
            _evidence(failure_kind=ZeroEventFailureKind.PEER_1011, close_origin=origin, close_code=code),
            budget_remaining=True,
            deadline_live=True,
            cancelled=False,
        )


def test_application_event_or_business_yield_blocks_retry():
    for changes in ({"application_event_seen": True}, {"downstream_business_yielded": True}):
        assert not is_zero_event_retry_eligible(
            _evidence(**changes), budget_remaining=True, deadline_live=True, cancelled=False
        )


def test_generic_failure_classes_are_ineligible():
    for origin, code in (("unknown", None), ("local", None), ("none", 502)):
        assert not is_zero_event_retry_eligible(
            _evidence(close_origin=origin, close_code=code),
            budget_remaining=True,
            deadline_live=True,
            cancelled=False,
        )


def test_accepted_or_confirmed_attempt_is_ineligible():
    assert not is_zero_event_retry_eligible(
        _evidence(sent_unconfirmed=False), budget_remaining=True, deadline_live=True, cancelled=False
    )


def test_identity_match_requires_both_sides_and_full_identity():
    identity = ZeroEventRetryIdentity("account-a", "frame-digest", "cache-a")
    assert zero_event_identity_matches(identity, identity)
    assert not zero_event_identity_matches(identity, None)
    assert not zero_event_identity_matches(None, identity)
    assert not zero_event_identity_matches(identity, ZeroEventRetryIdentity("account-b", "frame-digest", "cache-a"))
    assert not zero_event_identity_matches(identity, ZeroEventRetryIdentity("account-a", "other-digest", "cache-a"))
    assert not zero_event_identity_matches(identity, ZeroEventRetryIdentity("account-a", "frame-digest", "other-cache"))


def test_budget_deadline_and_cancellation_block_retry():
    for kwargs in (
        {"budget_remaining": False, "deadline_live": True, "cancelled": False},
        {"budget_remaining": True, "deadline_live": False, "cancelled": False},
        {"budget_remaining": True, "deadline_live": True, "cancelled": True},
    ):
        assert not is_zero_event_retry_eligible(_evidence(), **kwargs)


def test_request_local_evidence_can_be_recorded_and_taken():
    evidence = _evidence()
    record_zero_event_evidence(evidence)
    assert take_zero_event_evidence() is evidence
    assert take_zero_event_evidence() is evidence


def test_comment_only_and_blank_sse_frames_are_not_application_events():
    assert _is_sse_comment_or_blank(": keepalive\n\n")
    assert _is_sse_comment_or_blank("\n  \n")
    assert not _is_sse_comment_or_blank('data: {"type":"response.created"}\n\n')
