from app.core.openai.dispatch_recovery import (
    ZERO_EVENT_RETRY_HEADER,
    ChatZeroEventRetry,
    parse_chat_zero_event_retry,
)


def test_zero_event_retry_header_value():
    assert ZERO_EVENT_RETRY_HEADER == "x-codex-lb-zero-event-retry"


def test_parse_zero_event_retry_accepts_one_replacement():
    parsed = parse_chat_zero_event_retry(["v=1; retries=1; initial-backoff-ms=1000"])
    assert parsed == ChatZeroEventRetry(max_retries=1, initial_backoff_ms=1000)
    assert parsed.delay(0) == 1.0


def test_parse_zero_event_retry_missing_or_malformed_is_inactive():
    assert parse_chat_zero_event_retry([]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=2; initial-backoff-ms=0"]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=-1; initial-backoff-ms=0"]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=1; initial-backoff-ms=10001"]) is None
    assert parse_chat_zero_event_retry(["v=1; retries=1; initial-backoff-ms=0", "v=1; retries=1; initial-backoff-ms=0"]) is None
