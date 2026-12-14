from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import get_settings
from app.core.errors import TransportRetryExhaustedSse, response_failed_event
from app.core.openai.requests import ResponsesRequest
from app.core.types import JsonObject, JsonValue
from app.core.utils.sse import format_sse_event, parse_sse_data_json, split_sse_lines
from app.modules.api_keys.service import ApiKeyUsageReservationData
from app.modules.proxy.affinity import _codex_backend_identity
from app.modules.proxy.http_bridge_forwarding import (
    HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER,
    HTTP_BRIDGE_AFFINITY_KEY_HEADER,
    HTTP_BRIDGE_AFFINITY_KIND_HEADER,
    HTTP_BRIDGE_CLIENT_IP_HEADER,
    HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER,
    HTTP_BRIDGE_CODEX_AFFINITY_HEADER,
    HTTP_BRIDGE_FILE_OWNER_HEADER,
    HTTP_BRIDGE_FORWARDED_HEADER,
    HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE,
    HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER,
    HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER,
    HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER,
    HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER,
    HTTP_BRIDGE_RESERVATION_ID_HEADER,
    HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER,
    HTTP_BRIDGE_RESERVATION_MODEL_HEADER,
    HTTP_BRIDGE_SIGNATURE_HEADER,
    HTTP_BRIDGE_SIGNATURE_V2_HEADER,
    HTTP_BRIDGE_SIGNATURE_VERSION_HEADER,
    HTTP_BRIDGE_TARGET_INSTANCE_HEADER,
    HTTPBridgeForwardContext,
    HTTPBridgeOwnerClient,
    _bridge_forward_signature,
    _bridge_forward_tools_bound_signature,
    _decode_owner_relay_frame,
    _iter_sse_event_blocks,
    _owner_forward_receive_timeout,
    _owner_forward_timeout,
    _OwnerForwardStreamTimeoutError,
    _relay_terminal_event_type,
    _validate_relay_retry_exhaustion,
    build_owner_forward_headers,
    encode_owner_relay_frame,
    parse_forwarded_request,
)
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler


@pytest.fixture(autouse=True)
def _temp_bridge_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("CODEX_LB_ENCRYPTION_KEY_FILE", str(tmp_path / "bridge.key"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _payload() -> ResponsesRequest:
    return ResponsesRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": "hi"})


def _payload_with_file() -> ResponsesRequest:
    return ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "read"},
                        {"type": "input_file", "file_id": "file-owner-bound"},
                    ],
                }
            ],
        }
    )


def _use_legacy_forward_signature(
    headers: dict[str, str],
    *,
    payload: ResponsesRequest,
    context: HTTPBridgeForwardContext,
) -> None:
    headers.pop(HTTP_BRIDGE_SIGNATURE_VERSION_HEADER, None)
    headers.pop(HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER, None)
    # A genuinely pre-#1203 origin sends no tamper-proofing header, so the
    # receiver must exercise the primary-signature fallback rather than the
    # tamper-proofing fast path.
    headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER, None)
    headers[HTTP_BRIDGE_SIGNATURE_HEADER] = _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=False,
    )
    if context.client_ip is not None:
        headers[HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER] = _bridge_forward_signature(
            payload=payload,
            context=context,
            include_client_ip=True,
        )


def test_parse_forwarded_request_accepts_signed_internal_forward() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        reservation=ApiKeyUsageReservationData(
            reservation_id="res_123",
            key_id="key_123",
            model="gpt-5.4",
        ),
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context == context
    assert forwarded.context.original_affinity_kind is None
    assert forwarded.context.original_affinity_key is None


def test_parse_forwarded_request_preserves_signed_file_owner_proof() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_file_owner",
        file_owner_account_id="acc-file-owner",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context.file_owner_account_id == "acc-file-owner"


@pytest.mark.parametrize("downgrade", ["tamper", "strip_full_signature"])
def test_parse_forwarded_request_rejects_unbound_file_owner_proof(downgrade: str) -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
        file_owner_account_id="acc-file-owner",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    if downgrade == "tamper":
        headers[HTTP_BRIDGE_FILE_OWNER_HEADER] = "acc-attacker"
    else:
        headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_file_payload_without_full_context_signature() -> None:
    payload = _payload_with_file()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers.pop(HTTP_BRIDGE_FILE_OWNER_HEADER, None)
    headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_accepts_signed_internal_forward_with_client_ip() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        client_ip="203.0.113.42",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context == context
    assert forwarded.context.client_ip == "203.0.113.42"


def test_parse_forwarded_request_rejects_body_with_injected_empty_tools() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    body = payload.model_dump_for_forwarding()
    assert "tools" not in body

    # The tamper-proofing signature must be computed over the tools-less
    # forwarding dump that is actually posted: signing a body that carries an
    # explicit empty tools list must yield a different signature, otherwise a
    # body rewritten in transit to inject ``"tools": []`` would still verify.
    tampered_body = dict(body)
    tampered_body["tools"] = []
    tampered_payload = ResponsesRequest.model_validate(tampered_body)
    assert "tools" in tampered_payload.model_fields_set
    assert headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] == _bridge_forward_tools_bound_signature(
        payload=payload,
        context=context,
    )
    assert headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] != _bridge_forward_tools_bound_signature(
        payload=tampered_payload,
        context=context,
    )

    # Honest round-trip of the posted body still verifies (new -> new).
    honest_payload = ResponsesRequest.model_validate(body)
    forwarded, error = parse_forwarded_request(
        headers,
        payload=honest_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None

    # A tampered body with injected ``"tools": []`` fails the tamper-proofing
    # verification. Without the primary shim signature headers (the post-shim
    # contract), the forward is rejected outright, so the owner instance never
    # re-marks ``tools`` as explicitly set.
    tools_bound_only_headers = {
        key: value
        for key, value in headers.items()
        if key not in (HTTP_BRIDGE_SIGNATURE_HEADER, HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER)
    }
    forwarded, error = parse_forwarded_request(
        tools_bound_only_headers,
        payload=tampered_payload,
        current_instance="instance-b",
    )
    assert forwarded is None
    assert error is not None
    assert error.status_code == 400

    # ROLLOUT SHIM residual (documented; flips to rejected when tasks.md
    # task 13 removes the shim): while the primary signature is still sent for
    # pre-#1203 owners, the same tampered body downgrades to the plain-dump
    # digest — which cannot distinguish synthesized from injected empty tools
    # — and is accepted. This is exactly as strong as every pre-#1203 release
    # was.
    forwarded, error = parse_forwarded_request(
        headers,
        payload=tampered_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None

    # Generic body tampering (not the synthesized-tools equivalence class)
    # breaks both the tamper-proofing and primary digests and is rejected even
    # with the shim headers present.
    generic_tampered = ResponsesRequest.model_validate({**body, "instructions": "own the fleet"})
    forwarded, error = parse_forwarded_request(
        headers,
        payload=generic_tampered,
        current_instance="instance-b",
    )
    assert forwarded is None
    assert error is not None
    assert error.status_code == 400


def test_parse_forwarded_request_accepts_legacy_forward_with_spoofed_v2_header() -> None:
    # An external client can plant a garbage tamper-proofing header on an
    # honestly primary-signed forward. The tamper-proofing signature must be
    # authoritative only when it VALIDATES — a present-but-invalid header
    # falls through to the primary verification instead of denying the
    # legitimate forward.
    old_origin_payload = ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": "hi", "tools": []}
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=old_origin_payload, context=context)
    headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] = "spoofed-by-external-client"

    forwarded, error = parse_forwarded_request(
        headers,
        payload=old_origin_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None
    assert forwarded.context == context


def test_build_owner_forward_headers_drops_client_supplied_bridge_headers() -> None:
    # Upgraded origins must never relay externally injected
    # ``x-codex-bridge-*`` headers: the signature headers are recomputed from
    # the trusted context and unknown bridge headers are dropped outright.
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    inbound = {
        "x-codex-bridge-signature-v2": "client-spoofed",
        "x-codex-bridge-signature": "client-spoofed",
        "x-codex-bridge-future-unknown": "client-spoofed",
        "x-openai-client-version": "1.2.3",
    }
    headers = build_owner_forward_headers(headers=inbound, payload=payload, context=context)

    assert headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] == _bridge_forward_tools_bound_signature(
        payload=payload,
        context=context,
    )
    assert headers[HTTP_BRIDGE_SIGNATURE_HEADER] != "client-spoofed"
    assert "x-codex-bridge-future-unknown" not in headers
    assert headers["x-openai-client-version"] == "1.2.3"


def test_owner_forward_primary_signature_verifiable_by_pre_1203_owner() -> None:
    # ROLLOUT SHIM coverage (new origin -> pre-#1203 owner): an owner running
    # code that predates the tamper-proofing header recomputes the primary
    # digest from a plain ``model_dump`` of the parsed body, which
    # re-synthesizes ``"tools": []`` for a tools-less body. The forward must
    # keep the primary signature header equal to that recomputation so such
    # owners verify it unchanged.
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    body = payload.model_dump_for_forwarding()
    assert "tools" not in body

    # Old code's plain ``model_dump`` of the parsed tools-less body is
    # byte-identical to the dump of the same body with an explicit
    # ``"tools": []`` — simulate the old recomputation with the latter.
    old_owner_view = ResponsesRequest.model_validate({**body, "tools": []})
    assert headers[HTTP_BRIDGE_SIGNATURE_HEADER] == _bridge_forward_signature(
        payload=old_owner_view,
        context=context,
        include_client_ip=False,
    )


def test_parse_forwarded_request_falls_back_to_legacy_signature_without_v2() -> None:
    # ROLLOUT SHIM coverage (old origin -> new owner): a pre-v2 origin posts
    # a body with the synthesized ``"tools": []`` and signs only the legacy
    # headers. A new-code owner must fall back to legacy verification when
    # the v2 header is absent.
    old_origin_payload = ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": "hi", "tools": []}
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=old_origin_payload, context=context)
    del headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER]

    forwarded, error = parse_forwarded_request(
        headers,
        payload=old_origin_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None
    assert forwarded.context == context


def test_build_owner_forward_headers_uses_v2_signature_with_client_ip_header() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
        signature_version="2",
        client_ip="203.0.113.42",
    )

    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert headers[HTTP_BRIDGE_CLIENT_IP_HEADER] == "203.0.113.42"
    assert headers[HTTP_BRIDGE_SIGNATURE_VERSION_HEADER] == "2"
    assert headers[HTTP_BRIDGE_SIGNATURE_HEADER] == _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=False,
        signature_version="2",
    )
    assert headers[HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER] == _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=True,
        signature_version="2",
    )


@pytest.mark.parametrize("tamper", ["remove", "blank", "mutate"])
def test_parse_forwarded_request_v2_binds_client_ip_presence_and_value(tamper: str) -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
        client_ip="203.0.113.42",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    if tamper == "remove":
        headers.pop(HTTP_BRIDGE_CLIENT_IP_HEADER)
        headers.pop(HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER)
    elif tamper == "blank":
        headers[HTTP_BRIDGE_CLIENT_IP_HEADER] = "   "
    else:
        headers[HTTP_BRIDGE_CLIENT_IP_HEADER] = "198.51.100.44"

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_accepts_v2_without_client_ip_metadata() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert forwarded.context.client_ip is None


def test_build_owner_forward_headers_keeps_anchored_primary_signature_legacy_compatible() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="explicit_turn_state",
        original_affinity_kind="turn_state_header",
        original_affinity_key="explicit_turn_state",
        client_ip="203.0.113.42",
    )

    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert HTTP_BRIDGE_SIGNATURE_VERSION_HEADER not in headers
    assert HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER not in headers
    assert headers[HTTP_BRIDGE_SIGNATURE_HEADER] == _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=False,
    )
    assert headers[HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER] == _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=True,
    )


def test_parse_forwarded_request_accepts_legacy_signature_without_client_ip_header() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context.client_ip is None


def test_parse_forwarded_request_accepts_legacy_signature_with_bound_client_ip_header() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        client_ip="203.0.113.9",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)
    assert headers[HTTP_BRIDGE_CLIENT_IP_HEADER] == "203.0.113.9"

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context.client_ip == "203.0.113.9"


def test_parse_forwarded_request_rejects_legacy_signature_with_unbound_client_ip_header() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        client_ip="203.0.113.9",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)
    headers.pop(HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER, None)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_tampered_client_ip_header() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        client_ip="203.0.113.9",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_CLIENT_IP_HEADER] = "198.51.100.44"

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_accepts_legacy_signature_when_client_ip_header_is_blank() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        client_ip="203.0.113.9",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)
    headers[HTTP_BRIDGE_CLIENT_IP_HEADER] = "   "

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context.client_ip is None


def test_build_owner_forward_headers_preserves_original_affinity_key() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_123",
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )

    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert headers[HTTP_BRIDGE_AFFINITY_KIND_HEADER] == "session_header"
    assert headers[HTTP_BRIDGE_AFFINITY_KEY_HEADER] == "sid-123"


def test_parse_forwarded_request_preserves_signed_original_unanchored_status() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
        signature_version="2",
    )

    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert headers[HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER] == "1"
    assert headers[HTTP_BRIDGE_SIGNATURE_VERSION_HEADER] == "2"
    assert error is None
    assert forwarded is not None
    assert forwarded.context == context


def test_v2_signature_binds_original_unanchored_boolean() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )

    assert _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=False,
        signature_version="2",
    ) != _bridge_forward_signature(
        payload=payload,
        context=HTTPBridgeForwardContext(
            origin_instance=context.origin_instance,
            target_instance=context.target_instance,
            codex_session_affinity=context.codex_session_affinity,
            downstream_turn_state=context.downstream_turn_state,
            original_request_unanchored=False,
            original_affinity_kind=context.original_affinity_kind,
            original_affinity_key=context.original_affinity_key,
        ),
        include_client_ip=False,
        signature_version="2",
    )


def test_parse_forwarded_request_rejects_original_unanchored_downgrade_to_false() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER] = "0"

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_stripped_v2_unanchored_marker() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers.pop(HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER)

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert forwarded is None
    assert error is not None
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_v2_fields_repacked_as_legacy_affinity() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers.pop(HTTP_BRIDGE_SIGNATURE_VERSION_HEADER)
    headers.pop(HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER)
    # This preserved the old delimiter-joined byte string while moving the v2
    # fields into attacker-controlled affinity values.
    headers[HTTP_BRIDGE_AFFINITY_KIND_HEADER] = "session_header|sid-123"
    headers[HTTP_BRIDGE_AFFINITY_KEY_HEADER] = "signature_version=2|original_request_unanchored=1"

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_genuine_legacy_delimiter_repacking() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_explicit",
        original_affinity_kind="session_header",
        original_affinity_key="left|right",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_AFFINITY_KIND_HEADER] = "session_header|left"
    headers[HTTP_BRIDGE_AFFINITY_KEY_HEADER] = "right"

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_v2_forward_fails_legacy_signature_validation() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert headers[HTTP_BRIDGE_SIGNATURE_HEADER] != _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=False,
    )


def test_parse_legacy_forward_defers_ambiguous_anchor_proof_to_bridge_service() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_generated",
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert forwarded.context.signature_version is None


def test_parse_forwarded_request_rejects_missing_signature() -> None:
    payload = _payload()
    headers = {
        HTTP_BRIDGE_FORWARDED_HEADER: "1",
        HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER: "instance-a",
        HTTP_BRIDGE_TARGET_INSTANCE_HEADER: "instance-b",
        HTTP_BRIDGE_CODEX_AFFINITY_HEADER: "0",
    }

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_tampered_signature() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
        reservation=ApiKeyUsageReservationData(
            reservation_id="res_123",
            key_id="key_123",
            model="gpt-5.4",
        ),
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_SIGNATURE_HEADER] = "bad-signature"

    # A validating v2 signature is authoritative, so a corrupted legacy
    # header alone does not reject.
    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None

    # Without the v2 header (pre-v2 origin), the tampered legacy signature
    # is rejected by the fallback verification.
    headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER, None)
    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"

    # An invalid v2 signature falls through to the legacy verification (see
    # the spoofed-v2 test); when the legacy signature is tampered too, the
    # forward is rejected.
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] = "bad-signature"
    headers[HTTP_BRIDGE_SIGNATURE_HEADER] = "bad-signature"
    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_tampered_reservation_fields() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
        reservation=ApiKeyUsageReservationData(
            reservation_id="res_123",
            key_id="key_123",
            model="gpt-5.4",
        ),
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER] = "key_tampered"
    headers[HTTP_BRIDGE_RESERVATION_MODEL_HEADER] = "gpt-5.5"

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_rejects_wrong_target_as_server_error() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-c",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 503
    assert error.payload["error"]["code"] == "bridge_owner_forward_failed"


def test_owner_forward_timeout_only_bounds_connect_phase() -> None:
    timeout = _owner_forward_timeout(connect_timeout_seconds=8.0, idle_timeout_seconds=300.0)

    assert timeout.total is None
    assert timeout.sock_connect == pytest.approx(8.0)
    assert timeout.sock_read == pytest.approx(300.0)


def test_owner_forward_receive_timeout_prefers_idle_timeout_with_budget_remaining() -> None:
    timeout = _owner_forward_receive_timeout(
        request_started_at=10.0,
        proxy_request_budget_seconds=300.0,
        stream_idle_timeout_seconds=45.0,
        now=100.0,
    )

    assert timeout.timeout_seconds == pytest.approx(45.0)
    assert timeout.error_code == "stream_idle_timeout"


def test_owner_forward_receive_timeout_clamps_to_remaining_budget() -> None:
    timeout = _owner_forward_receive_timeout(
        request_started_at=10.0,
        proxy_request_budget_seconds=95.0,
        stream_idle_timeout_seconds=45.0,
        now=100.0,
    )

    assert timeout.timeout_seconds == pytest.approx(5.0)
    assert timeout.error_code == "upstream_request_timeout"


def test_owner_forward_receive_timeout_prefers_idle_after_scheduler_jitter() -> None:
    timeout = _owner_forward_receive_timeout(
        request_started_at=10.0,
        proxy_request_budget_seconds=600.0,
        stream_idle_timeout_seconds=600.0,
        now=610.01,
    )

    assert timeout.timeout_seconds == pytest.approx(0.0)
    assert timeout.error_code == "stream_idle_timeout"


def test_owner_forward_receive_timeout_uses_budget_when_equal_budget_is_sooner() -> None:
    timeout = _owner_forward_receive_timeout(
        request_started_at=100.0,
        proxy_request_budget_seconds=600.0,
        stream_idle_timeout_seconds=600.0,
        now=400.0,
    )

    assert timeout.timeout_seconds == pytest.approx(300.0)
    assert timeout.error_code == "upstream_request_timeout"


def test_owner_forward_receive_timeout_allows_bridge_budget_beyond_proxy_budget() -> None:
    timeout = _owner_forward_receive_timeout(
        request_started_at=100.0,
        proxy_request_budget_seconds=7200.0,
        stream_idle_timeout_seconds=3600.0,
        now=700.0,
    )

    assert timeout.timeout_seconds == pytest.approx(3600.0)
    assert timeout.error_code == "stream_idle_timeout"


@pytest.mark.parametrize(
    ("framed", "decode_fault"),
    [(True, None), (False, None), (True, "structure"), (True, "utf8"), (False, "utf8")],
)
@pytest.mark.asyncio
async def test_owner_forward_framed_retry_carrier_and_legacy(
    monkeypatch: pytest.MonkeyPatch, framed: bool, decode_fault: str | None
) -> None:
    block = "retry: 1000\n" + format_sse_event(response_failed_event("stream_incomplete", "héllo", created_at=0))
    wire = encode_owner_relay_frame(TransportRetryExhaustedSse(block)) if framed else block
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200
        headers = {
            "Content-Type": HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE + "; charset=utf-8" if framed else "text/event-stream"
        }

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        @property
        def content(self) -> SimpleNamespace:
            async def chunks(_: int) -> AsyncIterator[bytes]:
                yield wire.encode("utf-8")
                if decode_fault == "utf8":
                    raise UnicodeDecodeError("utf-8", b"", 0, 0, "injected decode failure")

            return SimpleNamespace(iter_chunked=chunks)

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            pass

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    if decode_fault == "structure":

        def fail_decode(_: str) -> str:
            raise ValueError("injected frame validation failure")

        monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding._decode_owner_relay_frame", fail_decode)
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    ready = False

    def on_response_ready() -> None:
        nonlocal ready
        ready = True

    stream = HTTPBridgeOwnerClient().stream_responses(
        owner_endpoint="http://instance-b:2455",
        payload=_payload(),
        headers={"accept": "text/event-stream"},
        context=context,
        request_started_at=10.0,
        on_response_ready=on_response_ready,
        clock=VirtualClock(monotonic_value=10.0),
    )
    events = []
    if decode_fault is None:
        events = [event async for event in stream]
    elif framed:
        with pytest.raises(ProxyResponseError) as exc_info:
            async for event in stream:
                events.append(event)
        assert exc_info.value.status_code == 503
        assert exc_info.value.payload["error"]["code"] == "bridge_owner_unreachable"
        assert exc_info.value.payload["error"]["message"] == "HTTP bridge owner request failed"
        assert exc_info.value.failure_phase == "owner_forward"
        assert exc_info.value.failure_detail == "relay_decode"
    else:
        with pytest.raises(UnicodeDecodeError):
            async for event in stream:
                events.append(event)
    assert ready
    assert cast(dict[str, str], captured["headers"])["Accept"] == HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE
    assert captured["allow_redirects"] is False
    if decode_fault == "structure":
        assert events == []
        return
    assert events == [block]
    assert isinstance(events[0], TransportRetryExhaustedSse) is framed
    if framed:
        assert wire.startswith("event: response.failed\n")


@pytest.mark.parametrize(
    ("event_type", "payload_type"),
    [
        (None, "response.failed"),
        ("response.completed", "response.completed"),
        ("response.failed", "response.completed"),
        ("response.failed", None),
    ],
)
def test_owner_relay_retry_exhaustion_requires_failure_metadata(
    event_type: str | None, payload_type: str | None
) -> None:
    with pytest.raises(ValueError, match="Invalid owner relay frame"):
        _validate_relay_retry_exhaustion(event_type, {"type": payload_type} if payload_type is not None else None)


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {},
        {"error": []},
        {"error": {"message": "Upstream error"}},
        {"error": {"code": [], "message": "Upstream error"}},
        {"error": {"code": "invalid_request_error", "message": "Upstream error"}},
        {"error": {"code": "stream_incomplete"}},
        {"error": {"code": "stream_incomplete", "message": 42}},
        {"error": {"code": "stream_incomplete", "message": ""}},
    ],
)
def test_owner_relay_retry_exhaustion_requires_transport_error(response: JsonValue) -> None:
    payload: JsonObject = {"type": "response.failed", "response": response}
    with pytest.raises(ValueError, match="Invalid owner relay frame"):
        _validate_relay_retry_exhaustion("response.failed", payload)


@pytest.mark.parametrize("message", ["Upstream disconnected", " "])
def test_owner_relay_retry_exhaustion_accepts_producer_message(message: str) -> None:
    payload: JsonObject = {
        "type": "response.failed",
        "response": {"error": {"code": "stream_incomplete", "message": message}},
    }
    _validate_relay_retry_exhaustion("response.failed", payload)


def test_owner_relay_ordinary_terminal_stays_plain() -> None:
    block = 'event: response.failed\ndata: {"type":"response.failed"}\n\n'

    decoded = _decode_owner_relay_frame(encode_owner_relay_frame(block))

    assert decoded == block
    assert type(decoded) is str


@pytest.mark.parametrize("line_ending", ["\r", "\n", "\r\n"])
@pytest.mark.parametrize("event_field", ["event: response.completed", "event:response.completed"])
def test_owner_relay_terminal_accounting_uses_sse_lines(line_ending: str, event_field: str) -> None:
    data = 'data: {"type":"response.completed","text":"héllo\u2028world\u2029again"}'
    lines = ["retry: 1000", event_field, data, "", ""]
    block = line_ending.join(lines)

    assert split_sse_lines(block) == lines
    assert encode_owner_relay_frame(block).startswith("event: response.completed\n")
    # With only one final line ending there is no blank line to dispatch the event.
    incomplete = line_ending.join(lines[:-1])
    assert encode_owner_relay_frame(incomplete).startswith("data: ")
    assert _decode_owner_relay_frame(encode_owner_relay_frame(incomplete)) == incomplete


@pytest.mark.parametrize("line_ending", ["\r", "\n", "\r\n"])
@pytest.mark.parametrize(
    ("body_lines", "expected_type"),
    [
        (['data: {"type":"error","error":{"code":"server_error","message":"Failed"}}'], "error"),
        (['data: {"error":{"code":"server_error","message":"Failed"}}'], "error"),
        (
            ['data: {"type":"response.failed","response":{"error":{"code":"server_error","message":"Failed"}}}'],
            "response.failed",
        ),
        (['data: {"type":', 'data: "error"}'], "error"),
        (["event: message", 'data: {"type":"error"}'], "error"),
    ],
)
def test_owner_relay_terminal_accounting_recognizes_complete_data_only_json_terminals(
    line_ending: str, body_lines: list[str], expected_type: str
) -> None:
    complete = line_ending.join([*body_lines, "", ""])
    assert _relay_terminal_event_type(complete) == expected_type
    encoded = encode_owner_relay_frame(complete)
    assert encoded.startswith(f"event: {expected_type}\n")
    assert _decode_owner_relay_frame(encoded) == complete

    # Without a terminating blank line, data-only JSON blocks stay unclassified.
    incomplete_with_eol = line_ending.join([*body_lines, ""])
    incomplete_no_eol = line_ending.join(body_lines)
    for incomplete in (incomplete_with_eol, incomplete_no_eol):
        assert _relay_terminal_event_type(incomplete) is None
        assert encode_owner_relay_frame(incomplete).startswith("data: ")
        assert _decode_owner_relay_frame(encode_owner_relay_frame(incomplete)) == incomplete


@pytest.mark.parametrize(
    "non_terminal_block",
    [
        'data: {"type":"response.output_text.delta","delta":"hi"}\n\n',
        "data: [DONE]\n\n",
        "data: {not-json}\n\n",
        'event: codex.keepalive\ndata: {"type":"error"}\n\n',
    ],
)
def test_owner_relay_terminal_accounting_ignores_non_terminal_data_only_blocks(non_terminal_block: str) -> None:
    assert _relay_terminal_event_type(non_terminal_block) is None
    encoded = encode_owner_relay_frame(non_terminal_block)
    assert encoded.startswith("data: ")
    assert _decode_owner_relay_frame(encoded) == non_terminal_block


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", [b"\n\n", b"\r\n\r\n", b"\r\r", b"\n\r", b"\r\n\n"])
@pytest.mark.parametrize("chunk_size", [1, 7, 65536])
@pytest.mark.parametrize("invalid_utf8", [False, True])
async def test_owner_forward_streams_separate_events_before_eof(
    monkeypatch: pytest.MonkeyPatch, separator: bytes, chunk_size: int, invalid_utf8: bool
) -> None:
    text = b"\xff" if invalid_utf8 else "é雪\u2028".encode()
    body = (
        b'data: {"type":"response.output_text.delta","delta":"'
        + text
        + b'"}'
        + separator
        + b'data: {"type":"response.completed","response":{"id":"resp-test"}}'
        + separator
    )
    reached_eof = False

    class FakeResponse:
        status = 200
        headers = {aiohttp.hdrs.CONTENT_TYPE: "text/event-stream"}

        async def __aenter__(self) -> FakeResponse:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        @property
        def content(self) -> SimpleNamespace:
            async def chunks(_: int) -> AsyncIterator[bytes]:
                nonlocal reached_eof
                for offset in range(0, len(body), chunk_size):
                    yield body[offset : offset + chunk_size]
                reached_eof = True

            return SimpleNamespace(iter_chunked=chunks)

    class FakeSession:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> FakeSession:
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    stream = HTTPBridgeOwnerClient().stream_responses(
        owner_endpoint="http://instance-b:2455",
        payload=_payload(),
        headers={},
        context=HTTPBridgeForwardContext(
            origin_instance="instance-a",
            target_instance="instance-b",
            codex_session_affinity=False,
            downstream_turn_state=None,
        ),
        request_started_at=10.0,
        clock=VirtualClock(monotonic_value=10.0),
    )
    try:
        first = await anext(stream)
        assert not reached_eof
        assert first.startswith("data:")
        assert parse_sse_data_json(first) == {
            "type": "response.output_text.delta",
            "delta": "\ufffd" if invalid_utf8 else "é雪\u2028",
        }
        terminal = await anext(stream)
        assert not reached_eof
        assert terminal.startswith("data:")
        assert parse_sse_data_json(terminal) == {"type": "response.completed", "response": {"id": "resp-test"}}
        assert [event async for event in stream] == []
        assert reached_eof
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_iter_sse_event_blocks_replaces_invalid_utf8_at_eof() -> None:
    async def chunks(_: int) -> AsyncIterator[bytes]:
        yield b'data: {"delta":"\xe9'
        yield b'"}'

    response = cast(aiohttp.ClientResponse, SimpleNamespace(content=SimpleNamespace(iter_chunked=chunks)))
    clock = VirtualClock(monotonic_value=10.0)
    scheduler = VirtualScheduler(clock)
    events = [
        event
        async for event in _iter_sse_event_blocks(
            response,
            request_started_at=10.0,
            proxy_request_budget_seconds=30.0,
            stream_idle_timeout_seconds=10.0,
            scheduler=scheduler,
            clock=clock,
        )
    ]
    assert events == ['data: {"delta":"\ufffd"}']
    assert scheduler.owned_tasks == frozenset()
    assert scheduler.pending_timers == 0


@pytest.mark.asyncio
async def test_owner_forward_uses_direct_session_without_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200
        headers: dict[str, str] = {}

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
            return ""

        @property
        def content(self) -> SimpleNamespace:
            async def _iter_chunked(_: int) -> AsyncIterator[bytes]:
                if False:
                    yield b""
                return

            return SimpleNamespace(iter_chunked=_iter_chunked)

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            captured["timeout"] = timeout
            captured["trust_env"] = trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            captured["skip_auto_headers"] = kwargs.get("skip_auto_headers")
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    monkeypatch.setenv("CODEX_LB_UPSTREAM_CONNECT_TIMEOUT_SECONDS", "7")
    monkeypatch.setenv("CODEX_LB_STREAM_IDLE_TIMEOUT_SECONDS", "11")
    get_settings.cache_clear()

    client = HTTPBridgeOwnerClient()
    response_state_calls: list[str] = []
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )

    events = [
        event
        async for event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=payload,
            headers={"Authorization": "Bearer proxy-key"},
            context=context,
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
            on_response_wait=lambda: response_state_calls.append("wait"),
            on_response_ready=lambda: response_state_calls.append("ready"),
        )
    ]

    assert len(events) == 1
    assert '"type":"response.failed"' in events[0]
    assert '"code":"stream_incomplete"' in events[0]
    assert response_state_calls == ["wait", "ready"]
    assert captured["trust_env"] is False
    skip_auto_headers = captured["skip_auto_headers"]
    assert isinstance(skip_auto_headers, frozenset)
    assert skip_auto_headers == {"Accept", "Accept-Encoding"}


@pytest.mark.asyncio
async def test_owner_forward_allows_json_content_type_for_internal_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200
        headers: dict[str, str] = {}

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
            return ""

        @property
        def content(self) -> SimpleNamespace:
            async def _iter_chunked(_: int) -> AsyncIterator[bytes]:
                if False:
                    yield b""
                return

            return SimpleNamespace(iter_chunked=_iter_chunked)

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            captured["trust_env"] = trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            captured["headers"] = kwargs.get("headers")
            captured["json"] = kwargs.get("json")
            captured["skip_auto_headers"] = kwargs.get("skip_auto_headers")
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)

    client = HTTPBridgeOwnerClient()
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )

    events = [
        event
        async for event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=payload,
            headers={
                "Authorization": "Bearer proxy-key",
                "Content-Type": "text/plain",
            },
            context=context,
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
        )
    ]

    assert len(events) == 1
    assert '"code":"stream_incomplete"' in events[0]
    headers = cast(dict[str, str], captured["headers"])
    forwarded_json = cast(dict[str, object], captured["json"])
    assert "tools" not in forwarded_json
    forwarded_payload = ResponsesRequest.model_validate(forwarded_json)
    assert "tools" not in forwarded_payload.model_fields_set
    assert "tools" not in forwarded_payload.to_payload()
    forwarded, error = parse_forwarded_request(
        headers,
        payload=forwarded_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None
    assert forwarded.context == context
    assert isinstance(headers, dict)
    assert "Content-Type" not in headers
    assert "content-type" not in headers
    assert headers["authorization"] == "Bearer proxy-key"
    skip_auto_headers = captured["skip_auto_headers"]
    assert isinstance(skip_auto_headers, frozenset)
    assert aiohttp.hdrs.CONTENT_TYPE not in skip_auto_headers


def _connector_error() -> aiohttp.ClientConnectorError:
    connection_key = ConnectionKey(
        host="instance-b",
        port=2455,
        is_ssl=False,
        ssl=False,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
    )
    return aiohttp.ClientConnectorError(connection_key, ConnectionRefusedError("connection refused"))


@pytest.mark.asyncio
async def test_owner_forward_connector_failure_does_not_mark_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        async def __aenter__(self) -> "FakeResponse":
            raise _connector_error()

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            del timeout, trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            del url, kwargs
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    dispatched = {"called": False}

    async def collect() -> None:
        client = HTTPBridgeOwnerClient()
        async for _event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=_payload(),
            headers={"Authorization": "Bearer proxy-key"},
            context=HTTPBridgeForwardContext(
                origin_instance="instance-a",
                target_instance="instance-b",
                codex_session_affinity=False,
                downstream_turn_state=None,
            ),
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
            on_request_dispatched=lambda: dispatched.__setitem__("called", True),
        ):
            return

    with pytest.raises(aiohttp.ClientConnectorError):
        await collect()
    assert dispatched["called"] is False


@pytest.mark.asyncio
async def test_owner_forward_midflight_transport_failure_marks_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        async def __aenter__(self) -> "FakeResponse":
            raise aiohttp.ClientError("connection reset after request")

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            del timeout, trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            del url, kwargs
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    dispatched = {"called": False}

    async def collect() -> None:
        client = HTTPBridgeOwnerClient()
        async for _event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=_payload(),
            headers={"Authorization": "Bearer proxy-key"},
            context=HTTPBridgeForwardContext(
                origin_instance="instance-a",
                target_instance="instance-b",
                codex_session_affinity=False,
                downstream_turn_state=None,
            ),
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
            on_request_dispatched=lambda: dispatched.__setitem__("called", True),
        ):
            return

    with pytest.raises(aiohttp.ClientError):
        await collect()
    assert dispatched["called"] is True


@pytest.mark.asyncio
async def test_owner_forward_non_200_body_read_failure_keeps_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        status = 502

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
            raise aiohttp.ClientPayloadError("truncated owner error body")

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            del timeout, trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            del url, kwargs
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    dispatched = {"called": False}
    rejected = {"called": False}

    async def collect() -> None:
        client = HTTPBridgeOwnerClient()
        async for _event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=_payload(),
            headers={"Authorization": "Bearer proxy-key"},
            context=HTTPBridgeForwardContext(
                origin_instance="instance-a",
                target_instance="instance-b",
                codex_session_affinity=False,
                downstream_turn_state=None,
            ),
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
            on_request_dispatched=lambda: dispatched.__setitem__("called", True),
            on_response_rejected=lambda: rejected.__setitem__("called", True),
        ):
            return

    with pytest.raises(aiohttp.ClientPayloadError):
        await collect()
    assert rejected["called"] is True
    assert dispatched["called"] is False


@pytest.mark.parametrize(
    ("owner_headers", "expected_local_refusal"),
    [
        ({HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER: "1"}, True),
        ({}, False),
    ],
)
@pytest.mark.parametrize("owner_status", [502, 307, 308])
@pytest.mark.asyncio
async def test_owner_forward_non_200_carries_local_refusal_provenance(
    monkeypatch: pytest.MonkeyPatch,
    owner_status: int,
    owner_headers: dict[str, str],
    expected_local_refusal: bool,
) -> None:
    """The rebuilt error must keep what only the owner could know.

    A non-200 owner response is rebuilt into a fresh ``ProxyResponseError`` from
    the status and the body, and the body cannot express whether the owner
    refused before dispatch or observed a transport failure — both are
    ``stream_incomplete``. The owner's marker is the only carrier, and a non-200
    on its own must not be read as one (issue #2364).
    """

    class FakeResponse:
        status = owner_status
        headers = owner_headers

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
            assert owner_status == 502
            return (
                '{"error":{"message":"The previous response anchor was rejected upstream; '
                'retry the request.","type":"server_error","code":"stream_incomplete"}}'
            )

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            del timeout, trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            del url
            assert kwargs["allow_redirects"] is False
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    rejected = []

    async def collect() -> None:
        client = HTTPBridgeOwnerClient()
        async for _event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=_payload(),
            headers={"Authorization": "Bearer proxy-key"},
            context=HTTPBridgeForwardContext(
                origin_instance="instance-a",
                target_instance="instance-b",
                codex_session_affinity=False,
                downstream_turn_state=None,
            ),
            request_started_at=10.0,
            on_response_rejected=lambda: rejected.append(True),
            clock=VirtualClock(monotonic_value=10.0),
        ):
            return

    with pytest.raises(ProxyResponseError) as exc_info:
        await collect()

    assert exc_info.value.status_code == 502
    assert rejected == [True]
    assert exc_info.value.upstream_status_code == owner_status
    if owner_status == 502:
        assert exc_info.value.payload["error"]["code"] == "stream_incomplete"
        assert exc_info.value.local_pre_dispatch_refusal is expected_local_refusal
    else:
        assert exc_info.value.payload["error"]["code"] == "bridge_owner_unreachable"
        assert exc_info.value.failure_detail == "owner_forward_redirect"
        assert not exc_info.value.local_pre_dispatch_refusal


@pytest.mark.parametrize(
    ("owner_headers", "expected_retry_after", "expected_retry_after_seconds"),
    [
        ({HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER: "1", "Retry-After": "12"}, "12", 12),
        ({HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER: "1"}, None, None),
    ],
)
@pytest.mark.asyncio
async def test_owner_forward_non_200_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    owner_headers: dict[str, str],
    expected_retry_after: str | None,
    expected_retry_after_seconds: int | None,
) -> None:
    """A rebuilt owner refusal keeps the owner's Retry-After (issue #2388).

    The stale-anchor replay generation suppression refuses with a 503 and a
    retry delay. When it happens on the owner, the origin rebuilds the error
    from the status and the body, so the delay must be carried over from the
    owner's header or the origin's response goes out without it.
    """

    class FakeResponse:
        status = 503
        headers = owner_headers

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
            return (
                '{"error":{"message":"Stale-anchor replay was suppressed; retry the request.",'
                '"type":"server_error","code":"upstream_request_timeout"}}'
            )

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            del timeout, trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            del url, kwargs
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)

    async def collect() -> None:
        client = HTTPBridgeOwnerClient()
        async for _event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=_payload(),
            headers={"Authorization": "Bearer proxy-key"},
            context=HTTPBridgeForwardContext(
                origin_instance="instance-a",
                target_instance="instance-b",
                codex_session_affinity=False,
                downstream_turn_state=None,
            ),
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
        ):
            return

    with pytest.raises(ProxyResponseError) as exc_info:
        await collect()

    assert exc_info.value.status_code == 503
    assert exc_info.value.payload["error"]["code"] == "upstream_request_timeout"
    assert exc_info.value.local_pre_dispatch_refusal is True
    assert exc_info.value.retry_after_header == expected_retry_after
    assert exc_info.value.retry_after_seconds == expected_retry_after_seconds


@pytest.mark.asyncio
async def test_owner_forward_cancel_during_aenter_marks_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        async def __aenter__(self) -> "FakeResponse":
            raise asyncio.CancelledError()

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

    class FakeSession:
        def __init__(self, *, timeout: aiohttp.ClientTimeout, trust_env: bool) -> None:
            del timeout, trust_env

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            del url, kwargs
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    dispatched = {"called": False}

    async def collect() -> None:
        client = HTTPBridgeOwnerClient()
        async for _event in client.stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=_payload(),
            headers={"Authorization": "Bearer proxy-key"},
            context=HTTPBridgeForwardContext(
                origin_instance="instance-a",
                target_instance="instance-b",
                codex_session_affinity=False,
                downstream_turn_state=None,
            ),
            request_started_at=10.0,
            clock=VirtualClock(monotonic_value=10.0),
            on_request_dispatched=lambda: dispatched.__setitem__("called", True),
        ):
            return

    with pytest.raises(asyncio.CancelledError):
        await collect()
    assert dispatched["called"] is True


def test_build_owner_forward_headers_strips_hop_by_hop_headers() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    inbound = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Cookie": "session=abc",
        "x-request-id": "req-123",
    }

    headers = build_owner_forward_headers(headers=inbound, payload=payload, context=context)

    assert "Accept" not in headers
    assert "accept" not in headers
    assert "Accept-Encoding" not in headers
    assert "accept-encoding" not in headers
    assert "Connection" not in headers
    assert "connection" not in headers
    assert "Content-Type" not in headers
    assert "content-type" not in headers
    assert "Cookie" not in headers
    assert "cookie" not in headers
    assert headers.get("x-request-id") == "req-123"
    assert HTTP_BRIDGE_FORWARDED_HEADER in headers
    assert HTTP_BRIDGE_TARGET_INSTANCE_HEADER in headers


def test_build_owner_forward_headers_strips_inbound_internal_bridge_headers() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    inbound = {
        HTTP_BRIDGE_SIGNATURE_VERSION_HEADER: "2",
        HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER: "1",
        HTTP_BRIDGE_RESERVATION_ID_HEADER: "spoofed-reservation",
        "x-codex-bridge-future-internal": "spoofed",
    }

    headers = build_owner_forward_headers(headers=inbound, payload=payload, context=context)

    assert HTTP_BRIDGE_SIGNATURE_VERSION_HEADER not in headers
    assert HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER not in headers
    assert HTTP_BRIDGE_RESERVATION_ID_HEADER not in headers
    assert "x-codex-bridge-future-internal" not in headers


def test_build_owner_forward_headers_preserves_authorization_strips_host() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    inbound = {
        "Authorization": "Bearer downstream-key",
        "Host": "client.example.com",
        "content-length": "42",
        "x-openai-client-version": "1.2.3",
    }

    headers = build_owner_forward_headers(headers=inbound, payload=payload, context=context)

    # The owner instance re-validates the client API key from Authorization
    # (see _validate_internal_bridge_api_key) before swapping in its own
    # upstream token, so the header must survive the forward.
    assert headers.get("authorization") == "Bearer downstream-key"
    assert "Host" not in headers
    assert "host" not in headers
    assert "content-length" not in headers
    assert headers.get("x-openai-client-version") == "1.2.3"


def test_build_owner_forward_headers_drops_connection_named_headers() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    inbound = {
        "Connection": "keep-alive, X-Custom-Hop",
        "X-Custom-Hop": "drop-me",
        "x-request-id": "req-123",
    }

    headers = build_owner_forward_headers(headers=inbound, payload=payload, context=context)

    assert "X-Custom-Hop" not in headers
    assert "x-custom-hop" not in headers
    assert "Connection" not in headers
    assert "connection" not in headers
    assert headers.get("x-request-id") == "req-123"


@pytest.mark.asyncio
async def test_iter_sse_event_blocks_receive_timeout_is_scheduler_owned() -> None:
    """The per-chunk receive wait is bounded by the injected scheduler and clock.

    Under raw ``asyncio.wait_for`` this test would need 45 real seconds to
    reach the idle timeout; under the virtual scheduler it advances there.
    """
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    release = asyncio.Event()

    async def blocked_chunks(_: int) -> AsyncIterator[bytes]:
        await release.wait()
        yield b""

    response = cast(
        aiohttp.ClientResponse,
        SimpleNamespace(content=SimpleNamespace(iter_chunked=blocked_chunks)),
    )

    async def collect() -> list[str]:
        return [
            block
            async for block in _iter_sse_event_blocks(
                response,
                request_started_at=100.0,
                proxy_request_budget_seconds=300.0,
                stream_idle_timeout_seconds=45.0,
                scheduler=scheduler,
                clock=clock,
            )
        ]

    reader = scheduler.create_task(collect())
    await scheduler.drain()
    assert not reader.done()

    await scheduler.advance(44.0)
    assert not reader.done()
    await scheduler.advance(1.0)

    with pytest.raises(_OwnerForwardStreamTimeoutError) as exc_info:
        await reader
    assert exc_info.value.error_code == "stream_idle_timeout"
    await scheduler.cancel_owned_tasks()
    assert scheduler.owned_tasks == frozenset()
    assert scheduler.pending_timers == 0


def _thread_selection_key(thread_id: str = "thread-2655", session_id: str | None = None) -> str:
    headers = {"thread-id": thread_id}
    if session_id is not None:
        headers["session_id"] = session_id
    key = _codex_backend_identity(headers).thread_selection_key
    assert key is not None and key.startswith("\n")
    return key


def _thread_forward_context(key: str, *, unanchored: bool) -> HTTPBridgeForwardContext:
    return HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None if unanchored else "http_turn_2655",
        original_request_unanchored=unanchored,
        original_affinity_kind="thread_header",
        original_affinity_key=key,
    )


@pytest.mark.parametrize("unanchored", [False, True])
@pytest.mark.parametrize("session_id", [None, "process-1"])
def test_thread_selection_key_round_trips_in_encoded_header(unanchored: bool, session_id: str | None) -> None:
    payload = _payload()
    key = _thread_selection_key(session_id=session_id)
    context = _thread_forward_context(key, unanchored=unanchored)

    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert HTTP_BRIDGE_AFFINITY_KEY_HEADER not in headers
    assert headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] == base64.urlsafe_b64encode(key.encode()).decode()
    assert all("\n" not in value for value in headers.values())
    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")
    assert error is None
    assert forwarded is not None
    assert forwarded.context == replace(context, signature_version="2" if unanchored else None)
    assert forwarded.context.original_affinity_key == key


def test_thread_selection_key_verifies_through_legacy_primary_signature() -> None:
    payload = _payload()
    key = _thread_selection_key()
    context = _thread_forward_context(key, unanchored=False)
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert forwarded.context.original_affinity_key == key


@pytest.mark.parametrize(
    ("kind", "key"),
    [("session_header", "sid-123"), ("turn_state_header", "b64:c2lkLTEyMw=="), ("thread_header", "plain-thread")],
)
def test_header_safe_affinity_keys_keep_plain_header(kind: str, key: str) -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
        original_affinity_kind=kind,
        original_affinity_key=key,
    )

    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert headers[HTTP_BRIDGE_AFFINITY_KEY_HEADER] == key
    assert HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER not in headers
    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")
    assert error is None
    assert forwarded is not None
    assert forwarded.context.original_affinity_key == key


@pytest.mark.parametrize(
    ("kind", "key"),
    [
        ("prompt_cache", "cache\nkey"),
        ("thread_header", "\nfoo"),
        ("thread_header", "\ncodex-lb-affinity-v1:thread_header:thread_only:not-a-digest"),
        ("thread_header", _thread_selection_key() + "\n"),
        ("session_header", _thread_selection_key()),
        ("turn_state_header", _thread_selection_key()),
    ],
)
def test_control_char_affinity_keys_that_are_not_thread_keys_fail_closed(kind: str, key: str) -> None:
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
        original_affinity_kind=kind,
        original_affinity_key=key,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        build_owner_forward_headers(headers={}, payload=_payload(), context=context)

    assert exc_info.value.status_code == 400
    assert exc_info.value.payload["error"]["code"] == "bridge_forward_invalid"


def _signed_plain_forward() -> tuple[ResponsesRequest, dict[str, str]]:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="sid-123",
    )
    return payload, build_owner_forward_headers(headers={}, payload=payload, context=context)


_INVALID_AFFINITY_KEY_MESSAGE = "Internal bridge forward affinity key is invalid"


def _assert_bridge_forward_invalid(
    headers: dict[str, str], payload: ResponsesRequest, *, message: str | None = None
) -> None:
    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")
    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"
    if message is not None:
        assert error.payload["error"]["message"] == message


@pytest.mark.parametrize("encoded", ["!!!not-base64!!!", "/w==", "_w==", "YQ", "YQ==\x00", "", "c2lkLTEyMw"])
def test_parse_forwarded_request_rejects_malformed_encoded_affinity_key(encoded: str) -> None:
    payload, headers = _signed_plain_forward()
    headers.pop(HTTP_BRIDGE_AFFINITY_KEY_HEADER)
    headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] = encoded

    _assert_bridge_forward_invalid(headers, payload, message=_INVALID_AFFINITY_KEY_MESSAGE)


def test_parse_forwarded_request_rejects_encoded_key_that_is_not_a_thread_key() -> None:
    payload, headers = _signed_plain_forward()
    headers.pop(HTTP_BRIDGE_AFFINITY_KEY_HEADER)
    headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] = base64.urlsafe_b64encode(b"sid-123").decode()

    _assert_bridge_forward_invalid(headers, payload, message=_INVALID_AFFINITY_KEY_MESSAGE)


def _signed_thread_forward() -> tuple[ResponsesRequest, dict[str, str], str]:
    payload = _payload()
    key = _thread_selection_key()
    headers = build_owner_forward_headers(
        headers={}, payload=payload, context=_thread_forward_context(key, unanchored=True)
    )
    return payload, headers, key


def test_parse_forwarded_request_rejects_non_canonical_encoding_of_signed_thread_key() -> None:
    payload, headers, key = _signed_thread_forward()
    canonical = headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER]
    # The key's byte length leaves unused low bits in the last Base64 character before the padding;
    # setting one gives another spelling that lenient decoders map to the same signed bytes.
    assert len(key.encode()) % 3 == 1 and canonical.endswith("==")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = canonical[-3]
    non_canonical = canonical[:-3] + alphabet[alphabet.index(last) ^ 1] + "=="
    assert non_canonical != canonical
    assert base64.urlsafe_b64decode(non_canonical) == key.encode()
    headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] = non_canonical

    _assert_bridge_forward_invalid(headers, payload, message=_INVALID_AFFINITY_KEY_MESSAGE)


def test_parse_forwarded_request_rejects_signed_thread_forward_with_both_key_headers() -> None:
    payload, headers, _ = _signed_thread_forward()
    headers[HTTP_BRIDGE_AFFINITY_KEY_HEADER] = "sid-123"

    _assert_bridge_forward_invalid(headers, payload, message=_INVALID_AFFINITY_KEY_MESSAGE)


@pytest.mark.parametrize("keep_plain_header", [False, True])
@pytest.mark.parametrize("kind", ["session_header", "thread_header"])
def test_parse_forwarded_request_rejects_planted_thread_key(keep_plain_header: bool, kind: str) -> None:
    payload, headers = _signed_plain_forward()
    if not keep_plain_header:
        headers.pop(HTTP_BRIDGE_AFFINITY_KEY_HEADER)
    headers[HTTP_BRIDGE_AFFINITY_KIND_HEADER] = kind
    headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] = base64.urlsafe_b64encode(_thread_selection_key().encode()).decode()

    _assert_bridge_forward_invalid(headers, payload)


def test_parse_forwarded_request_rejects_thread_key_swapped_for_another() -> None:
    payload = _payload()
    context = _thread_forward_context(_thread_selection_key("thread-a"), unanchored=True)
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] = base64.urlsafe_b64encode(
        _thread_selection_key("thread-b").encode()
    ).decode()

    _assert_bridge_forward_invalid(headers, payload)


def test_parse_forwarded_request_preserves_signed_hoisted_instruction_positions() -> None:
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [
                {"role": "user", "content": "first"},
                {"role": "developer", "content": "late one"},
                {"role": "developer", "content": "late two"},
            ],
        }
    )
    assert payload._codex_lb_hoisted_instruction_positions == (1, 1)
    forward_body = payload.model_dump_for_forwarding()
    upstream_body = payload.to_payload()
    assert "_codex_lb_hoisted_instruction_positions" not in forward_body
    assert "_codex_lb_hoisted_instruction_positions" not in upstream_body

    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    assert headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] == "1,1"
    assert HTTP_BRIDGE_SIGNATURE_HEADER not in headers

    reconstructed = ResponsesRequest.model_validate(forward_body)
    assert reconstructed._codex_lb_hoisted_instruction_positions == ()

    forwarded, error = parse_forwarded_request(
        headers,
        payload=reconstructed,
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert forwarded.context.hoisted_instruction_positions == (1, 1)


@pytest.mark.parametrize(
    "mutation",
    [
        "tamper_value",
        "strip_positions",
        "strip_v2_signature",
        "strip_both",
        "leading_zero",
        "descending",
        "negative",
        "empty",
        "oversized_int",
    ],
)
def test_parse_forwarded_request_rejects_tampered_or_downgraded_hoisted_positions(mutation: str) -> None:
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [
                {"role": "user", "content": "first"},
                {"role": "developer", "content": "late"},
            ],
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
        hoisted_instruction_positions=payload._codex_lb_hoisted_instruction_positions,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    if mutation == "tamper_value":
        headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = "0"
    elif mutation == "strip_positions":
        headers.pop(HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER)
    elif mutation == "strip_v2_signature":
        headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER)
    elif mutation == "strip_both":
        headers.pop(HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER)
        headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER)
    elif mutation == "leading_zero":
        headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = "01"
    elif mutation == "descending":
        headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = "2,1"
    elif mutation == "negative":
        headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = "-1"
    elif mutation == "empty":
        headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = ""
    elif mutation == "oversized_int":
        headers[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = "9" * 5000

    reconstructed = ResponsesRequest.model_validate(payload.model_dump_for_forwarding())
    forwarded, error = parse_forwarded_request(
        headers,
        payload=reconstructed,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


def test_parse_forwarded_request_accepts_legacy_empty_hoisted_positions_signature() -> None:
    import hashlib
    import json

    from app.modules.proxy.http_bridge_forwarding import _sign_bridge_payload

    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": "hello"}],
        }
    )
    assert payload._codex_lb_hoisted_instruction_positions == ()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state=None,
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key="session-legacy-compat",
        signature_version="2",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    assert HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER not in headers

    payload_json = json.dumps(
        payload.model_dump_for_forwarding(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    body_digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    legacy_signed = json.dumps(
        {
            "body_digest": body_digest,
            "client_ip": None,
            "client_ip_present": False,
            "codex_session_affinity": True,
            "downstream_turn_state": None,
            "file_owner_account_id": None,
            "include_client_ip": True,
            "origin_instance": "instance-a",
            "original_affinity_key": "session-legacy-compat",
            "original_affinity_kind": "session_header",
            "original_request_unanchored": True,
            "protocol": "codex-lb-http-bridge-forward-tools-bound",
            "reservation": None,
            "signature_version": "2",
            "target_instance": "instance-b",
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] == _sign_bridge_payload(legacy_signed)

    forwarded, error = parse_forwarded_request(
        headers,
        payload=ResponsesRequest.model_validate(payload.model_dump_for_forwarding()),
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None
    assert forwarded.context.hoisted_instruction_positions == ()
