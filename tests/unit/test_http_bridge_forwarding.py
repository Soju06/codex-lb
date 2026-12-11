from __future__ import annotations

import asyncio
import base64
import json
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
from app.core.crypto import get_or_create_key
from app.core.openai.requests import ResponsesRequest
from app.core.utils.sse import parse_sse_data_json
from app.modules.api_keys.service import ApiKeyUsageReservationData
from app.modules.proxy._service.http_bridge import helpers as http_bridge_helpers_module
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
    HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER,
    HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER,
    HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER,
    HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER,
    HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER,
    HTTP_BRIDGE_OWNER_PROCESS_EPOCH_HEADER,
    HTTP_BRIDGE_RESERVATION_ID_HEADER,
    HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER,
    HTTP_BRIDGE_RESERVATION_MODEL_HEADER,
    HTTP_BRIDGE_SIGNATURE_HEADER,
    HTTP_BRIDGE_SIGNATURE_V2_HEADER,
    HTTP_BRIDGE_SIGNATURE_VERSION_HEADER,
    HTTP_BRIDGE_TARGET_INSTANCE_HEADER,
    HTTPBridgeForwardContext,
    HTTPBridgeOwnerClient,
    _bridge_forward_input_shape_signature,
    _bridge_forward_signature,
    _bridge_forward_tools_bound_signature,
    _iter_sse_event_blocks,
    _owner_forward_receive_timeout,
    _owner_forward_timeout,
    _OwnerForwardStreamTimeoutError,
    build_owner_forward_headers,
    build_owner_forward_request,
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
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER, None)
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER, None)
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


def _frozen_upstream_v1_tools_bound_signature(
    *,
    payload: ResponsesRequest,
    context: HTTPBridgeForwardContext,
    signature_version: str | None = None,
) -> str:
    """Independent public codec from before the input-shape change."""

    import hashlib
    import hmac

    body_json = json.dumps(
        payload.model_dump_for_forwarding(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    body_digest = hashlib.sha256(body_json.encode("utf-8")).hexdigest()
    signing_payload = json.dumps(
        {
            "body_digest": body_digest,
            "client_ip": context.client_ip,
            "client_ip_present": context.client_ip is not None,
            "codex_session_affinity": context.codex_session_affinity,
            "downstream_turn_state": context.downstream_turn_state,
            "file_owner_account_id": context.file_owner_account_id,
            "include_client_ip": True,
            "origin_instance": context.origin_instance,
            "original_affinity_key": context.original_affinity_key,
            "original_affinity_kind": context.original_affinity_kind,
            "original_request_unanchored": context.original_request_unanchored,
            "protocol": "codex-lb-http-bridge-forward-tools-bound",
            "reservation": (
                {
                    "id": context.reservation.reservation_id,
                    "key_id": context.reservation.key_id,
                    "model": context.reservation.model,
                }
                if context.reservation is not None
                else None
            ),
            "signature_version": signature_version,
            "target_instance": context.target_instance,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    secret = get_or_create_key(get_settings().encryption_key_file)
    return hmac.new(secret, signing_payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _frozen_deployed_shape_v2_signature(
    *,
    payload: ResponsesRequest,
    context: HTTPBridgeForwardContext,
    input_shape_version: str | None = "2",
) -> str:
    """Independent codec from deployed 9ede3db, before the header split."""

    import hashlib
    import hmac

    body_json = json.dumps(
        payload.model_dump_for_http_bridge_owner_forwarding(),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    body_digest = hashlib.sha256(body_json.encode("utf-8")).hexdigest()
    fields: dict[str, object] = {
        "body_digest": body_digest,
        "client_ip": context.client_ip,
        "client_ip_present": context.client_ip is not None,
        "codex_session_affinity": context.codex_session_affinity,
        "downstream_turn_state": context.downstream_turn_state,
        "file_owner_account_id": context.file_owner_account_id,
        "include_client_ip": True,
        "origin_instance": context.origin_instance,
        "original_affinity_key": context.original_affinity_key,
        "original_affinity_kind": context.original_affinity_kind,
        "original_request_unanchored": context.original_request_unanchored,
        "protocol": "codex-lb-http-bridge-forward-tools-bound",
        "reservation": None,
        "signature_version": None,
        "target_instance": context.target_instance,
    }
    if input_shape_version is not None:
        fields["input_shape_version"] = input_shape_version
    if context.expected_owner_process_epoch is not None:
        fields["expected_owner_process_epoch"] = context.expected_owner_process_epoch
    signing_payload = json.dumps(fields, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    secret = get_or_create_key(get_settings().encryption_key_file)
    return hmac.new(secret, signing_payload.encode("utf-8"), hashlib.sha256).hexdigest()


@pytest.mark.parametrize("with_file", [False, True])
def test_upstream_v1_codec_replays_both_directions(with_file: bool) -> None:
    payload = _payload_with_file() if with_file else _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_cross_version",
        file_owner_account_id="acc-file-owner" if with_file else None,
    )
    old_signature = _frozen_upstream_v1_tools_bound_signature(payload=payload, context=context)

    new_headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    assert new_headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] == old_signature

    old_headers = {
        HTTP_BRIDGE_FORWARDED_HEADER: "1",
        HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER: context.origin_instance,
        HTTP_BRIDGE_TARGET_INSTANCE_HEADER: context.target_instance,
        HTTP_BRIDGE_CODEX_AFFINITY_HEADER: "1",
        HTTP_BRIDGE_SIGNATURE_V2_HEADER: old_signature,
        "x-codex-turn-state": "http_turn_cross_version",
    }
    if context.file_owner_account_id is not None:
        old_headers[HTTP_BRIDGE_FILE_OWNER_HEADER] = context.file_owner_account_id

    forwarded, error = parse_forwarded_request(old_headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert forwarded.context == context
    assert payload._codex_lb_legacy_owner_forwarding_input_shape is True


def test_public_v2_proof_does_not_authorize_injected_owner_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)

    # An ordinary predecessor proof remains a valid positive control when no
    # process epoch is claimed.
    forwarded, error = parse_forwarded_request(
        headers,
        payload=payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None

    # The public V2 codec intentionally does not authenticate owner epoch. An
    # injected epoch must therefore require the independent exact-shape proof,
    # even when its value happens to name the current process.
    monkeypatch.setattr(
        "app.modules.proxy.http_bridge_forwarding.http_bridge_owner_process_epoch",
        lambda: "unproven-process",
    )
    headers[HTTP_BRIDGE_OWNER_PROCESS_EPOCH_HEADER] = "unproven-process"
    forged_payload = _payload()
    forwarded, error = parse_forwarded_request(
        headers,
        payload=forged_payload,
        current_instance="instance-b",
    )
    assert forwarded is None
    assert error is not None
    assert error.payload["error"]["code"] == "bridge_forward_invalid"


@pytest.mark.parametrize("with_epoch", [False, True])
def test_deployed_shape_v2_origin_is_accepted_after_header_split(
    monkeypatch: pytest.MonkeyPatch,
    with_epoch: bool,
) -> None:
    payload = _payload_with_file()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=True,
        downstream_turn_state="http_turn_shape_v2",
        file_owner_account_id="acc-file-owner",
        expected_owner_process_epoch="owner-process" if with_epoch else None,
    )
    monkeypatch.setattr(
        "app.modules.proxy.http_bridge_forwarding.http_bridge_owner_process_epoch",
        lambda: "owner-process",
    )
    deployed_signature = _frozen_deployed_shape_v2_signature(payload=payload, context=context)
    candidate_headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    assert candidate_headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] == deployed_signature
    if with_epoch:
        assert HTTP_BRIDGE_SIGNATURE_V2_HEADER not in candidate_headers
    else:
        # A deployed 9ede3db owner reads only this old header and cannot verify
        # the split sender's file-bound proof. The cutover must update all
        # owners together; the inverse old-origin -> new-owner path is accepted
        # below.
        assert candidate_headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] != deployed_signature
    headers = {
        HTTP_BRIDGE_FORWARDED_HEADER: "1",
        HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER: context.origin_instance,
        HTTP_BRIDGE_TARGET_INSTANCE_HEADER: context.target_instance,
        HTTP_BRIDGE_CODEX_AFFINITY_HEADER: "1",
        HTTP_BRIDGE_FILE_OWNER_HEADER: "acc-file-owner",
        HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER: "2",
        HTTP_BRIDGE_SIGNATURE_V2_HEADER: deployed_signature,
        "x-codex-turn-state": "http_turn_shape_v2",
    }
    if with_epoch:
        headers[HTTP_BRIDGE_OWNER_PROCESS_EPOCH_HEADER] = "owner-process"

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert forwarded.context == context
    assert payload._codex_lb_input_shape_wire_version == "2"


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
        headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)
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
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)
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
    body = payload.model_dump_for_http_bridge_owner_forwarding()
    assert body["input"] == "hi"
    assert "tools" not in body

    # The tamper-proofing signature must be computed over the tools-less
    # forwarding dump that preserves the raw input shape: signing a body that
    # carries an explicit empty tools list must yield a different signature,
    # otherwise a body rewritten in transit to inject ``"tools": []`` would
    # still verify.
    tampered_body = dict(body)
    tampered_body["tools"] = []
    tampered_payload = ResponsesRequest.model_validate(tampered_body)
    assert "tools" in tampered_payload.model_fields_set
    assert headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] == _bridge_forward_input_shape_signature(
        payload=payload,
        context=context,
    )
    assert headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] != _bridge_forward_input_shape_signature(
        payload=tampered_payload,
        context=context,
    )

    # Isolate the exact-shape proof (excluding primary and public V2 headers) so
    # both the honest positive control and the injected-tools negative control
    # exercise exact-shape signature verification directly.
    exact_shape_only_headers = {
        key: value
        for key, value in headers.items()
        if key
        not in (
            HTTP_BRIDGE_SIGNATURE_HEADER,
            HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER,
            HTTP_BRIDGE_SIGNATURE_V2_HEADER,
        )
    }

    # Honest round-trip of the posted body still verifies (new -> new).
    honest_payload = ResponsesRequest.model_validate(body)
    forwarded, error = parse_forwarded_request(
        exact_shape_only_headers,
        payload=honest_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None
    assert forwarded.context == context

    # A tampered body with injected ``"tools": []`` fails exact-shape
    # verification, so the owner instance never re-marks ``tools`` as set.
    forwarded, error = parse_forwarded_request(
        exact_shape_only_headers,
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
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER)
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
        "x-codex-bridge-input-shape-signature-v2": "client-spoofed",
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
    assert headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] == _bridge_forward_input_shape_signature(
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
    del headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER]

    forwarded, error = parse_forwarded_request(
        headers,
        payload=old_origin_payload,
        current_instance="instance-b",
    )
    assert error is None
    assert forwarded is not None
    assert forwarded.context == context


def test_parse_forwarded_request_authenticated_input_shape_v2_selects_current_mode() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)

    assert headers[HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER] == "2"
    assert headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] == _bridge_forward_input_shape_signature(
        payload=payload,
        context=context,
        input_shape_version="2",
    )

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert payload._codex_lb_input_shape_wire_version == "2"
    assert payload._codex_lb_legacy_owner_forwarding_input_shape is False


def test_parse_forwarded_request_predecessor_v2_normalized_array_stays_legacy() -> None:
    raw_text = "x" * 4035
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": raw_text}]}],
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    # A predecessor knows the v2 body-bound signature but predates the
    # additive input-shape marker. Recompute that signature over the same
    # normalized array with no marker to model its wire format exactly.
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER)
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)
    headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] = _frozen_deployed_shape_v2_signature(
        payload=payload,
        context=context,
        input_shape_version=None,
    )

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert payload._codex_lb_input_shape_wire_version is None
    assert payload._codex_lb_legacy_owner_forwarding_input_shape is True
    # The normalized array is exactly the canonical raw-string shape; its
    # envelope must not count toward the full-resend boundary.
    assert http_bridge_helpers_module._http_bridge_payload_looks_like_full_resend(payload) is False


@pytest.mark.parametrize("tamper", ["missing", "mismatched"])
def test_parse_forwarded_request_untrusted_input_shape_marker_stays_legacy(tamper: str) -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    if tamper == "missing":
        headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)
    else:
        headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] = _bridge_forward_input_shape_signature(
            payload=payload,
            context=context,
            input_shape_version=None,
        )

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert payload._codex_lb_input_shape_wire_version is None
    assert payload._codex_lb_legacy_owner_forwarding_input_shape is True


@pytest.mark.parametrize("drop_signatures", [False, True])
def test_parse_forwarded_request_rejects_unsupported_input_shape_version(drop_signatures: bool) -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    headers[HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER] = "3"
    if drop_signatures:
        headers.pop(HTTP_BRIDGE_SIGNATURE_HEADER)
        headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER)
        headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER)

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400
    assert error.payload["error"].get("code") == "bridge_forward_invalid"


def test_legacy_owner_forwarding_omits_input_shape_version_marker() -> None:
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": "continue"}],
            "tools": [],
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    _use_legacy_forward_signature(headers, payload=payload, context=context)

    forwarded, error = parse_forwarded_request(headers, payload=payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert payload._codex_lb_legacy_owner_forwarding_input_shape is True

    legacy_headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    assert HTTP_BRIDGE_INPUT_SHAPE_VERSION_HEADER not in legacy_headers
    assert legacy_headers[HTTP_BRIDGE_SIGNATURE_V2_HEADER] == _bridge_forward_tools_bound_signature(
        payload=payload,
        context=context,
    )
    assert legacy_headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] == _bridge_forward_input_shape_signature(
        payload=payload,
        context=context,
        input_shape_version=None,
    )


def test_raw_string_and_canonical_array_collision_is_separated_by_shape_proof() -> None:
    raw_text = "x" * 4035
    canonical_input = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": raw_text}],
        }
    ]
    raw_payload = ResponsesRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": raw_text})
    canonical_payload = ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": canonical_input}
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )

    assert raw_payload.input == canonical_payload.input
    assert raw_payload.model_dump_for_forwarding() == canonical_payload.model_dump_for_forwarding()
    assert _bridge_forward_signature(payload=raw_payload, context=context) == _bridge_forward_signature(
        payload=canonical_payload,
        context=context,
    )

    raw_owner_wire = raw_payload.model_dump_for_http_bridge_owner_forwarding()
    canonical_owner_wire = canonical_payload.model_dump_for_http_bridge_owner_forwarding()
    assert raw_owner_wire["input"] == raw_text
    assert canonical_owner_wire["input"] == canonical_input
    assert raw_owner_wire != canonical_owner_wire
    assert _bridge_forward_input_shape_signature(
        payload=raw_payload,
        context=context,
        input_shape_version="2",
    ) != _bridge_forward_input_shape_signature(
        payload=canonical_payload,
        context=context,
        input_shape_version="2",
    )
    assert http_bridge_helpers_module._http_bridge_payload_looks_like_full_resend(raw_payload) is False
    assert http_bridge_helpers_module._http_bridge_payload_looks_like_full_resend(canonical_payload) is True


def test_owner_forward_request_builds_one_authenticated_body_header_pair() -> None:
    payload = _payload()
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )

    owner_request = build_owner_forward_request(
        body=payload.model_dump_for_http_bridge_owner_forwarding(),
        headers={},
        payload=payload,
        context=context,
    )

    assert owner_request.body == payload.model_dump_for_http_bridge_owner_forwarding()
    assert owner_request.headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] == _bridge_forward_input_shape_signature(
        payload=payload,
        context=context,
    )


@pytest.mark.parametrize("tamper", ["body", "shape-signature"])
def test_epoch_bound_shape_proof_rejects_transplant(
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    payload = ResponsesRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": "x" * 4095})
    other_payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "x" * 4095}]}],
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
        expected_owner_process_epoch="owner-process",
    )
    monkeypatch.setattr(
        "app.modules.proxy.http_bridge_forwarding.http_bridge_owner_process_epoch",
        lambda: "owner-process",
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    received_payload = other_payload if tamper == "body" else payload
    if tamper == "shape-signature":
        headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] = _bridge_forward_input_shape_signature(
            payload=other_payload,
            context=context,
        )

    forwarded, error = parse_forwarded_request(
        headers,
        payload=received_payload,
        current_instance="instance-b",
    )

    assert forwarded is None
    assert error is not None
    assert error.status_code == 400


@pytest.mark.parametrize(
    ("input_length", "expected"),
    [
        pytest.param(4035, False, id="canonical-array-envelope-reaches-boundary"),
        pytest.param(4095, False, id="canonical-text-below-boundary"),
        pytest.param(4096, True, id="canonical-text-at-boundary"),
    ],
)
def test_legacy_owner_forward_preserves_canonical_raw_string_boundary(input_length: int, expected: bool) -> None:
    """Legacy fallback uses contained text for the canonical normalized shape."""
    normalized_input = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "x" * input_length}],
        }
    ]
    old_origin_payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": normalized_input,
            "tools": [],
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=old_origin_payload, context=context)
    _use_legacy_forward_signature(headers, payload=old_origin_payload, context=context)

    owner_payload = ResponsesRequest.model_validate(old_origin_payload.model_dump_for_forwarding())
    forwarded, error = parse_forwarded_request(headers, payload=owner_payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    compact_input = json.dumps(normalized_input, ensure_ascii=True, separators=(",", ":"))
    assert len(compact_input) >= 4096
    assert http_bridge_helpers_module._http_bridge_payload_looks_like_full_resend(owner_payload) is expected


@pytest.mark.parametrize(
    ("input_length", "expected"),
    [
        pytest.param(4035, False, id="raw-string-below-boundary"),
        pytest.param(4095, False, id="raw-string-below-boundary-near"),
        pytest.param(4096, True, id="raw-string-at-boundary"),
    ],
)
def test_body_bound_owner_forward_preserves_raw_string_boundary(input_length: int, expected: bool) -> None:
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": "x" * input_length,
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = build_owner_forward_headers(headers={}, payload=payload, context=context)
    owner_payload = ResponsesRequest.model_validate(payload.model_dump_for_http_bridge_owner_forwarding())

    forwarded, error = parse_forwarded_request(headers, payload=owner_payload, current_instance="instance-b")

    assert error is None
    assert forwarded is not None
    assert owner_payload._codex_lb_input_shape_wire_version == "2"
    assert owner_payload._codex_lb_legacy_owner_forwarding_input_shape is False
    assert http_bridge_helpers_module._http_bridge_payload_looks_like_full_resend(owner_payload) is expected


def test_body_bound_owner_forward_keeps_one_item_array_classification() -> None:
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "x" * 4035}],
                }
            ],
        }
    )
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
        current_instance="instance-b",
    )

    assert error is None
    assert forwarded is not None
    assert http_bridge_helpers_module._http_bridge_payload_looks_like_full_resend(payload) is True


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
    headers.pop(HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER, None)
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
    headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] = "bad-signature"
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
@pytest.mark.parametrize(
    "input_value",
    [
        pytest.param("x" * 4095, id="raw-string-boundary"),
        pytest.param(
            [{"type": "function_call_output", "call_id": "call-1", "output": "x" * 4096}],
            id="large-single-tool-output-delta",
        ),
        pytest.param(["x" * 4092], id="array-full-legacy-delta"),
        pytest.param(["x" * 4093], id="array-full-legacy-delta-upper"),
        pytest.param(
            [
                {"type": "function_call_output", "call_id": "call-1", "output": "first"},
                {"type": "function_call_output", "call_id": "call-2", "output": "second"},
            ],
            id="parallel-tool-output-delta",
        ),
    ],
)
async def test_owner_forward_blocks_shapes_that_legacy_owners_reclassify(
    monkeypatch: pytest.MonkeyPatch,
    input_value: object,
) -> None:
    dispatched = False

    class UnexpectedSession:
        def __init__(self, **_kwargs: object) -> None:
            nonlocal dispatched
            dispatched = True

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", UnexpectedSession)
    payload = ResponsesRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": input_value})
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )

    with pytest.raises(ProxyResponseError) as exc_info:
        async for _event in HTTPBridgeOwnerClient().stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=payload,
            headers={},
            context=context,
            request_started_at=10.0,
        ):
            pass

    assert dispatched is False
    assert exc_info.value.status_code == 503
    error = exc_info.value.payload.get("error")
    assert isinstance(error, dict)
    assert error.get("code") == "bridge_owner_forward_failed"
    assert exc_info.value.failure_detail == "owner_input_shape_upgrade_required"


@pytest.mark.asyncio
async def test_owner_forward_dispatches_ambiguous_delta_after_owner_capability_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        @property
        def content(self) -> SimpleNamespace:
            async def _iter_chunked(_: int) -> AsyncIterator[bytes]:
                if False:
                    yield b""
                return

            return SimpleNamespace(iter_chunked=_iter_chunked)

    class FakeSession:
        def __init__(self, **_kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> FakeResponse:
            captured["url"] = url
            captured["json"] = kwargs["json"]
            return FakeResponse()

    monkeypatch.setattr("app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession", FakeSession)
    clock = VirtualClock(monotonic_value=10.0)
    payload = ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": "x" * 4095},
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance="instance-b",
        codex_session_affinity=False,
        downstream_turn_state=None,
        expected_owner_process_epoch="owner-process-b",
    )

    events = [
        event
        async for event in HTTPBridgeOwnerClient().stream_responses(
            owner_endpoint="http://instance-b:2455",
            payload=payload,
            headers={},
            context=context,
            request_started_at=10.0,
            owner_supports_input_shape_classifier=True,
            clock=clock,
        )
    ]

    assert captured["url"] == "http://instance-b:2455/internal/bridge/responses"
    assert captured["json"] == payload.model_dump_for_http_bridge_owner_forwarding()
    assert len(events) == 1
    assert '"code":"stream_incomplete"' in events[0]


@pytest.mark.asyncio
async def test_owner_forward_allows_json_content_type_for_internal_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200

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
    payload = ResponsesRequest.model_validate({"model": "gpt-5.4", "instructions": "hi", "input": "hi"})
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
    assert forwarded_json["input"] == "hi"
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
    normalized_body = ResponsesRequest.model_validate(payload.model_dump_for_forwarding())
    assert headers[HTTP_BRIDGE_INPUT_SHAPE_SIGNATURE_HEADER] != _bridge_forward_input_shape_signature(
        payload=normalized_body,
        context=context,
    )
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
@pytest.mark.asyncio
async def test_owner_forward_non_200_carries_local_refusal_provenance(
    monkeypatch: pytest.MonkeyPatch,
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
        status = 502
        headers = owner_headers

        async def __aenter__(self) -> "FakeResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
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

    assert exc_info.value.status_code == 502
    assert exc_info.value.payload["error"]["code"] == "stream_incomplete"
    assert exc_info.value.local_pre_dispatch_refusal is expected_local_refusal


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
