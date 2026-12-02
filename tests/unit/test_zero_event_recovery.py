from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventAttemptEvidence,
    ZeroEventFailureKind,
    ZeroEventRetryIdentity,
    is_zero_event_retry_eligible,
    record_zero_event_evidence,
    take_zero_event_evidence,
    zero_event_identity_matches,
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
    assert is_zero_event_retry_eligible(
        _evidence(), budget_remaining=True, deadline_live=True, cancelled=False
    )


def test_peer_1011_is_eligible_only_with_peer_provenance():
    assert is_zero_event_retry_eligible(
        _evidence(failure_kind=ZeroEventFailureKind.PEER_1011, close_origin="peer", close_code=1011),
        budget_remaining=True, deadline_live=True, cancelled=False,
    )
    for origin, code in (("local", 1011), ("peer", 1001), ("unknown", 1011)):
        assert not is_zero_event_retry_eligible(
            _evidence(failure_kind=ZeroEventFailureKind.PEER_1011, close_origin=origin, close_code=code),
            budget_remaining=True, deadline_live=True, cancelled=False,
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
            budget_remaining=True, deadline_live=True, cancelled=False,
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
    assert not zero_event_identity_matches(
        identity, ZeroEventRetryIdentity("account-b", "frame-digest", "cache-a")
    )
    assert not zero_event_identity_matches(
        identity, ZeroEventRetryIdentity("account-a", "other-digest", "cache-a")
    )
    assert not zero_event_identity_matches(
        identity, ZeroEventRetryIdentity("account-a", "frame-digest", "other-cache")
    )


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
