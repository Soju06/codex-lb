from __future__ import annotations

from app.core.openai.models import OpenAIEvent
from app.core.openai.parsing import _LIFECYCLE_EVENT_TYPES, classify_event_type, parse_sse_event_payload
from app.core.types import JsonValue
from app.core.utils.sse import parse_sse_data_json
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy._service.streaming.helpers import (
    _publish_http_response_owner,
    _rewrite_malformed_stream_error_event,
)
from app.modules.proxy._service.streaming.protocol import _StreamingServiceProtocol


def _prepare_stream_frame(
    proxy: _StreamingServiceProtocol,
    line: str,
    *,
    response_id: str,
    account_id: str,
    api_key: ApiKeyData | None,
    session_id: str | None,
    enforce_openai_sdk_contract: bool,
) -> tuple[str, OpenAIEvent | None, dict[str, JsonValue] | None, str | None, bool]:
    event_payload = parse_sse_data_json(line)
    event_type = classify_event_type(event_payload)
    event = parse_sse_event_payload(event_payload) if event_type in _LIFECYCLE_EVENT_TYPES else None
    _publish_http_response_owner(proxy, event, event_payload, line, account_id, api_key, session_id)
    preserve_raw_sse_line = not enforce_openai_sdk_contract and event_type == "error"
    malformed_error_rewrite = _rewrite_malformed_stream_error_event(
        enforce_openai_sdk_contract=enforce_openai_sdk_contract,
        event=event,
        event_type=event_type,
        event_payload=event_payload,
        response_id=response_id,
    )
    if malformed_error_rewrite is not None:
        line, event, event_payload, event_type = malformed_error_rewrite
    return line, event, event_payload, event_type, preserve_raw_sse_line
