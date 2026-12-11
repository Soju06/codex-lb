from __future__ import annotations

import json

import pytest

from app.core.clients.proxy import CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY
from tests.integration.test_http_responses_bridge import (
    _assert_created_text_delta_completed,
    _cleanup_http_bridge_sessions,  # noqa: F401
    _collect_sse_events,
)
from tests.integration.test_http_responses_bridge import (
    promotion_transport as promotion_transport,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/responses/", "/backend-api/codex/responses"])
@pytest.mark.parametrize("lite", [False, True])
async def test_routes_normalize_only_lite_parallel_calls(
    async_client, promotion_transport, path: str, lite: bool
) -> None:
    upstreams, raw_calls, _ = promotion_transport
    items = [{"role": "user", "content": "hello"}]
    if lite:
        items.insert(0, {"type": "additional_tools", "role": "developer", "tools": []})
    body = {
        "model": "gpt-5.4",
        "instructions": "",
        "stream": True,
        "input": items,
        "parallel_tool_calls": True,
        "prompt_cache_key": "lite-parallel-route",
        "reasoning": {"effort": "high"},
    }

    events = await _collect_sse_events(async_client, path, json_body=body)

    _assert_created_text_delta_completed(events)
    assert len(upstreams) == 1 and not raw_calls
    sent = json.loads(upstreams[0].sent_text[0])
    assert sent["parallel_tool_calls"] is (not lite)
    assert sent["prompt_cache_key"] == body["prompt_cache_key"]
    assert sent["input"] == items
    assert sent["reasoning"]["effort"] == "high"
    marker = sent.get("client_metadata", {}).get(CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY)
    assert marker == ("true" if lite else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_mode", ["omitted", "true"])
async def test_anchored_lite_retry_matches_predeploy_unresolved_operation_and_blocks_duplicate_dispatch(
    async_client,
    app_instance,
    promotion_transport,
    parallel_mode: str,
) -> None:
    from sqlalchemy import select

    from app.core.openai.requests import ResponsesRequest
    from app.db.models import HttpBridgeOperationRecord, HttpBridgeSessionRecord
    from app.db.session import SessionLocal
    from app.modules.proxy._service.response_create import _response_create_client_metadata
    from app.modules.proxy.durable_bridge_repository import (
        durable_bridge_api_key_scope,
        durable_bridge_operation_fingerprint,
        durable_bridge_operation_id,
    )
    from tests.integration.test_http_responses_bridge import get_proxy_service_for_app

    upstreams, raw_calls, _ = promotion_transport
    items = [
        {"type": "additional_tools", "role": "developer", "tools": []},
        {"role": "user", "content": "turn 1"},
    ]
    turn1_body = {
        "model": "gpt-5.4",
        "instructions": "",
        "stream": True,
        "input": items,
        "prompt_cache_key": f"lite-predeploy-retry-{parallel_mode}",
        "reasoning": {"effort": "high"},
    }
    turn1_events = await _collect_sse_events(async_client, "/v1/responses", json_body=turn1_body)
    _assert_created_text_delta_completed(turn1_events)
    parent_response_id = turn1_events[-1]["response"]["id"]
    assert len(upstreams) == 1 and len(upstreams[0].sent_text) == 1 and not raw_calls

    retry_body: dict[str, object] = {
        "model": "gpt-5.4",
        "instructions": "",
        "stream": True,
        "previous_response_id": parent_response_id,
        "input": [
            {"type": "additional_tools", "role": "developer", "tools": []},
            {"role": "user", "content": "turn 2"},
        ],
        "prompt_cache_key": turn1_body["prompt_cache_key"],
        "reasoning": {"effort": "high"},
    }
    if parallel_mode == "true":
        retry_body["parallel_tool_calls"] = True

    service = get_proxy_service_for_app(app_instance)
    retry_model = ResponsesRequest.model_validate(retry_body)
    retry_client_metadata = _response_create_client_metadata(retry_model.to_payload(), headers={})
    if retry_client_metadata is not None:
        retry_model = retry_model.model_copy(update={"client_metadata": retry_client_metadata})
    _req_state, normalized_text = service._prepare_http_bridge_request(
        retry_model,
        headers={},
        api_key=None,
        api_key_reservation=None,
        preserve_responses_lite_client_metadata=True,
    )
    legacy_payload = json.loads(normalized_text)
    if parallel_mode == "omitted":
        legacy_payload.pop("parallel_tool_calls", None)
    else:
        legacy_payload["parallel_tool_calls"] = True
    legacy_text = json.dumps(legacy_payload, ensure_ascii=True, separators=(",", ":"))
    api_key_scope = durable_bridge_api_key_scope(None)
    legacy_fingerprint = durable_bridge_operation_fingerprint(
        api_key_scope=api_key_scope,
        request_text=legacy_text,
    )

    async with SessionLocal() as db:
        session_row = await db.scalar(
            select(HttpBridgeSessionRecord).where(
                HttpBridgeSessionRecord.session_key_value == turn1_body["prompt_cache_key"]
            )
        )
        assert session_row is not None
        legacy_operation_id = durable_bridge_operation_id(session_row.id, legacy_fingerprint)
        db.add(
            HttpBridgeOperationRecord(
                operation_id=legacy_operation_id,
                session_id=session_row.id,
                request_fingerprint=legacy_fingerprint,
                account_id=session_row.account_id,
                model="gpt-5.4",
                parent_response_id=parent_response_id,
                state="submitted",
                request_text=legacy_text,
            )
        )
        await db.commit()

    response = await async_client.post("/v1/responses", json=retry_body)

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "upstream_operation_status_unknown"
    assert len(upstreams[0].sent_text) == 1
    async with SessionLocal() as db:
        rows = list(
            await db.scalars(
                select(HttpBridgeOperationRecord).where(
                    HttpBridgeOperationRecord.parent_response_id == parent_response_id
                )
            )
        )
    assert [row.operation_id for row in rows] == [legacy_operation_id]
    assert rows[0].request_fingerprint == legacy_fingerprint
    assert rows[0].state == "submitted"
