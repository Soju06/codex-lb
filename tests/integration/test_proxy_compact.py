from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Collection
from dataclasses import replace
from datetime import timedelta, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import aiohttp
import pytest
from sqlalchemy import select

import app.core.clients.proxy as proxy_client_module
import app.modules.proxy.service as proxy_module
from app.core.auth import generate_unique_account_id
from app.core.clients.proxy import ProxyResponseError
from app.core.errors import openai_error
from app.core.openai.model_registry import get_model_registry
from app.core.openai.models import CompactResponsePayload, OpenAIResponsePayload
from app.core.openai.requests import ResponsesCompactRequest
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, ApiKeyUsageReservation, StickySessionKind
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.rate_limit_cache import get_rate_limit_headers_cache
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from tests.integration.compact_test_helpers import _make_auth_json

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_proxy_compact_forwarded_bridge_settlement_failure_surfaces_code_and_releases_reservation(
    async_client,
    monkeypatch,
):
    """A forwarded owner must not report compact success when its sole API-key
    usage settlement fails. After cleanup-ready, the receiver keeps HTTP 200
    and surfaces `usage_settlement_failed` on the SSE body so origin cannot
    replay. A fresh repository still releases the held quota."""
    from app.core.config.settings import get_settings
    from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
    from app.db.models import ApiKeyUsageReservation
    from app.modules.api_keys.service import ApiKeyUsageReservationData
    from app.modules.proxy.api_key_usage import estimate_api_key_request_usage
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    email = "compact-forwarded-settlement-failure@example.com"
    raw_account_id = "acc_compact_forwarded_settlement_failure"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    settings_resp = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings_resp.status_code == 200

    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-forwarded-settlement-failure-key",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
        },
    )
    assert create.status_code == 200
    key_id = create.json()["id"]
    key = create.json()["key"]

    compact_model = ResponsesCompactRequest.model_validate({"model": "gpt-5.1", "instructions": "hi", "input": []})
    async with SessionLocal() as session:
        api_keys_service = ApiKeysService(ApiKeysRepository(session))
        reservation = await api_keys_service.enforce_limits_for_request(
            key_id,
            request_model=compact_model.model,
            request_service_tier=None,
            request_usage_budget=estimate_api_key_request_usage(compact_model),
        )
        assert reservation is not None
    async with SessionLocal() as session:
        row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
        assert row is not None
        assert row.status == "reserved"

    forwarded_payload = ResponsesRequest.model_validate(
        {
            "model": compact_model.model,
            "instructions": "hi",
            "input": [{"role": "user", "content": "hello"}, {"type": "compaction_trigger"}],
            "stream": True,
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="origin-instance",
        target_instance=get_settings().http_responses_session_bridge_instance_id,
        codex_session_affinity=True,
        downstream_turn_state=None,
        reservation=ApiKeyUsageReservationData(
            reservation_id=reservation.reservation_id,
            key_id=key_id,
            model=compact_model.model,
        ),
    )
    headers = build_owner_forward_headers(
        headers={"authorization": f"Bearer {key}"},
        payload=forwarded_payload,
        context=context,
    )

    compact_calls: list[str | None] = []

    async def fake_compact(payload, request_headers, access_token, account_id):
        del payload, request_headers, access_token
        compact_calls.append(account_id)
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "model": compact_model.model,
                "output": [
                    {
                        "id": "cmp_forwarded_settlement_failure",
                        "type": "compaction",
                        "encrypted_content": "enc_forwarded_settlement_failure",
                    }
                ],
                "usage": {
                    "input_tokens": 7,
                    "output_tokens": 3,
                    "total_tokens": 10,
                },
            }
        )

    finalize_attempts: list[str] = []

    async def fail_finalize(self, reservation_id: str, **kwargs: object) -> None:
        del self, kwargs
        finalize_attempts.append(reservation_id)
        raise RuntimeError("compact settlement persistence failed")

    handle_stream_error = AsyncMock(return_value={"failure_class": "upstream"})
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(ApiKeysService, "finalize_usage_reservation", fail_finalize)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", handle_stream_error)

    response = await async_client.post(
        "/internal/bridge/responses",
        json=forwarded_payload.model_dump_for_forwarding(),
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert "text/event-stream" in response.headers.get("content-type", "")
    assert "response.failed" in response.text
    assert "usage_settlement_failed" in response.text
    assert compact_calls == [raw_account_id]
    assert finalize_attempts == [reservation.reservation_id]
    handle_stream_error.assert_not_awaited()

    async with SessionLocal() as session:
        row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
        assert row is not None
        assert row.status == "released"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses/compact", "/v1/responses/compact"])
@pytest.mark.parametrize("release_failures", [0, 1, 2, 3])
async def test_proxy_compact_owner_miss_releases_api_key_reservation(
    async_client, app_instance, monkeypatch, path, release_failures
):
    """An external compact owner miss settles the real API-key reservation."""
    for raw_account_id, email in (
        ("acc_compact_owner_miss_a", "compact-owner-miss-a@example.com"),
        ("acc_compact_owner_miss_b", "compact-owner-miss-b@example.com"),
    ):
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")},
        )
        assert response.status_code == 200

    settings_response = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings_response.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-owner-miss-key",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
        },
    )
    assert created.status_code == 200
    key_id = created.json()["id"]
    key = created.json()["key"]

    owner_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", owner_lookup)

    async def fail_selection_candidates(
        self: proxy_module.LoadBalancer, *, account_ids: Collection[str] | None = None
    ) -> tuple[Account, ...]:
        del self, account_ids
        raise RuntimeError("selection database unavailable")

    monkeypatch.setattr(proxy_module.LoadBalancer, "list_continuity_owner_candidates", fail_selection_candidates)

    release = ApiKeysService.release_usage_reservation
    release_attempts = 0
    reservation_attempts: dict[str, int] = {}
    released = asyncio.Event()

    async def fail_then_release(self, reservation_id):
        nonlocal release_attempts
        release_attempts += 1
        reservation_attempts[reservation_id] = reservation_attempts.get(reservation_id, 0) + 1
        if reservation_attempts[reservation_id] <= release_failures:
            raise OSError("reservation database temporarily unavailable")
        await release(self, reservation_id)
        released.set()

    monkeypatch.setattr(ApiKeysService, "release_usage_reservation", fail_then_release)

    request_count = 8 if release_failures >= 2 else 1
    for _ in range(request_count):
        response = await async_client.post(
            path,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": "gpt-5.1",
                "instructions": "continue",
                "input": [],
                "previous_response_id": "resp_compact_owner_miss",
            },
        )

        assert response.status_code == 502, response.text
        error = response.json()["error"]
        if release_failures >= 2:
            assert error["code"] == "usage_settlement_failed"
            assert error["message"] == "Compact API key usage could not be settled"
        else:
            assert error["code"] == "previous_response_owner_unavailable"
            assert error["message"] == "Previous response owner account is unavailable; retry later."
    if release_failures < 2:
        await asyncio.wait_for(released.wait(), timeout=2)
    else:
        assert not released.is_set()
    assert release_attempts == request_count * min(release_failures + 1, 2)
    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=1)
    assert not any(
        task.get_name().startswith("proxy-release_compact_api_key_reservation")
        for task in service._background_cleanup_tasks
    )
    assert owner_lookup.await_count == request_count

    async with SessionLocal() as session:
        reservation_result = await session.execute(
            select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == key_id)
        )
        reservations = reservation_result.scalars().all()
        assert len(reservations) == request_count
        assert all(row.status == ("reserved" if release_failures >= 2 else "released") for row in reservations)

        limits = await ApiKeysRepository(session).get_limits_by_key(key_id)
        assert len(limits) == 1
        if release_failures >= 2:
            assert limits[0].current_value > 0
            repository = ApiKeysRepository(session)
            assert await repository.release_stale_usage_reservations(cutoff=utcnow() - timedelta(hours=6)) == 0
            for row in reservations:
                row.updated_at = utcnow() - timedelta(hours=7)
            await session.commit()
            assert (
                await repository.release_stale_usage_reservations(cutoff=utcnow() - timedelta(hours=6)) == request_count
            )
            assert await repository.release_stale_usage_reservations(cutoff=utcnow() - timedelta(hours=6)) == 0
            for row in reservations:
                await session.refresh(row)
            await session.refresh(limits[0])
            assert all(row.status == "released" for row in reservations)
        assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_proxy_compact_blank_turn_state_blocks_sole_candidate_fallback(async_client, monkeypatch):
    raw_account_id = "acc_compact_blank_turn_state"
    email = "compact-blank-turn-state@example.com"
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")},
    )
    assert response.status_code == 200

    compact_calls: list[str | None] = []

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token
        compact_calls.append(account_id)
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "model": "gpt-5.1",
                "output": [],
            }
        )

    previous_owner_lookup = AsyncMock(return_value=None)
    turn_state_owner_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        previous_owner_lookup,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_compact_turn_state_owner",
        turn_state_owner_lookup,
    )

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers={"x-codex-turn-state": ""},
        json={
            "model": "gpt-5.1",
            "instructions": "continue",
            "input": [],
            "previous_response_id": "resp_compact_blank_turn_state",
        },
    )

    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
    assert compact_calls == []
    previous_owner_lookup.assert_awaited_once()
    turn_state_owner_lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn_state",
    [
        "turn_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "http_turn_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    ],
    ids=["client-turn-shape", "client-http-turn-shape"],
)
async def test_proxy_compact_unregistered_synthetic_turn_state_without_previous_response_uses_sole_candidate(
    async_client,
    monkeypatch,
    turn_state: str,
):
    raw_account_id = "acc_compact_unregistered_turn_without_previous"
    email = "compact-unregistered-turn-without-previous@example.com"
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")},
    )
    assert response.status_code == 200

    compact_calls: list[str | None] = []

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token
        compact_calls.append(account_id)
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "model": "gpt-5.1",
                "output": [],
            }
        )

    turn_state_owner_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_compact_turn_state_owner",
        turn_state_owner_lookup,
    )

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers={"x-codex-turn-state": turn_state},
        json={
            "model": "gpt-5.1",
            "instructions": "continue",
            "input": [],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["object"] == "response.compaction"
    assert compact_calls == [raw_account_id]
    turn_state_owner_lookup.assert_awaited_once()
    assert turn_state_owner_lookup.await_args is not None
    assert turn_state_owner_lookup.await_args.kwargs["fail_on_missing"] is False


class _JsonResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self.status = 200
        self.reason = "OK"
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, *, content_type=None):
        return self._payload

    def __await__(self):
        async def _return_self():
            return self

        return _return_self().__await__()


class _SseContent:
    async def iter_chunked(self, size: int):
        del size
        yield (
            b'data: {"type":"response.output_item.done","output_index":0,'
            b'"item":{"id":"msg_compact_summary_1","type":"message","role":"assistant",'
            b'"status":"completed","content":[{"type":"output_text","text":"enc_compact_summary_1"}]}}\n\n'
            b'data: {"type":"response.completed","response":'
            b'{"object":"response","id":"resp_compact_summary_1","status":"completed","output":[]}}\n\n'
        )


class _SseResponse:
    status = 200
    reason = "OK"
    headers: dict[str, str] = {"content-type": "text/event-stream"}
    content = _SseContent()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def __await__(self):
        async def _return_self():
            return self

        return _return_self().__await__()


class _JsonSession:
    def __init__(self, response: object) -> None:
        self._response = response
        self.calls: list[dict[str, object]] = []

    def post(
        self,
        url: str,
        *,
        json=None,
        headers: dict[str, str] | None = None,
        timeout=None,
    ):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return self._response


def _session_call_url(session: _JsonSession) -> str:
    return cast(str, session.calls[0]["url"])


def _session_call_json(session: _JsonSession) -> dict[str, object]:
    return cast(dict[str, object], session.calls[0]["json"])


async def _create_api_key(
    *,
    name: str,
    assigned_account_ids: list[str] | None = None,
) -> tuple[str, str]:
    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        created = await service.create_key(
            ApiKeyCreateData(
                name=name,
                allowed_models=None,
                assigned_account_ids=assigned_account_ids,
            )
        )
    return created.id, created.key


@pytest.mark.asyncio
async def test_proxy_compact_no_accounts(async_client):
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "no_accounts"


@pytest.mark.asyncio
async def test_proxy_compact_rejects_untrimmable_lite_prelude_before_account_selection(async_client):
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {
                        "type": "custom",
                        "name": "exec",
                        "format": {
                            "type": "grammar",
                            "syntax": "lark",
                            "definition": "x" * 500_000,
                        },
                    }
                ],
            },
            {"type": "message", "role": "developer", "content": "instructions"},
        ],
    }

    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "responses_compact_input_too_large"
    assert error["param"] == "input"
    assert "computer_screenshot" not in error["message"]


@pytest.mark.asyncio
async def test_proxy_compact_names_untrimmable_hosted_screenshot_before_account_selection(async_client):
    """Compaction cannot slim a hosted computer screenshot, so its error names the item (#1950)."""
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"type": "computer_call", "call_id": "call-computer", "action": {"type": "screenshot"}},
            {
                "type": "computer_call_output",
                "call_id": "call-computer",
                "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64," + "A" * 500_000},
            },
        ],
    }

    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "responses_compact_input_too_large"
    assert error["param"] == "input"
    assert "computer_call_output with a computer_screenshot output" in error["message"]
    assert "that compaction cannot slim; remove the screenshot or start a new thread." in error["message"]


@pytest.mark.asyncio
async def test_proxy_compact_strips_tool_fields_before_upstream(async_client, monkeypatch):
    email = "compact-tools@example.com"
    raw_account_id = "acc_compact_tools"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_payloads: list[dict[str, object]] = []

    async def fake_compact(payload, headers, access_token, account_id):
        del headers, access_token, account_id
        seen_payloads.append(cast(dict[str, object], payload.to_payload()))
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "tools": [{"type": "image_generation"}],
        "tool_choice": {"type": "image_generation"},
        "parallel_tool_calls": True,
        "text": {"verbosity": "low"},
    }
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 200
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["model"] == "gpt-5.1"
    assert seen_payloads[0]["instructions"] == "hi"
    assert seen_payloads[0]["input"] == []
    assert "tools" not in seen_payloads[0]
    assert "tool_choice" not in seen_payloads[0]
    assert seen_payloads[0]["parallel_tool_calls"] is False
    assert "text" not in seen_payloads[0]


@pytest.mark.asyncio
async def test_proxy_compact_preserves_historical_code_mode_side_effect_pair_before_ordinary_tail(
    async_client, monkeypatch
):
    email = "compact-side-effect@example.com"
    raw_account_id = "acc_compact_side_effect"
    files = {"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_payloads: list[dict[str, object]] = []

    async def fake_compact(payload, headers, access_token, account_id):
        del headers, access_token, account_id
        seen_payloads.append(cast(dict[str, object], payload.to_payload()))
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    side_effect_call = {
        "type": "custom_tool_call",
        "name": "exec",
        "call_id": "call-code-mode-exec",
        "input": json.dumps({"command": "git status --short"}),
    }
    side_effect_output = {
        "type": "custom_tool_call_output",
        "call_id": "call-code-mode-exec",
        "output": "clean",
    }
    ordinary_tail = {"role": "assistant", "content": "ordinary tail " + "x" * 500_000}
    payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            {"role": "user", "content": "perform a code-mode action"},
            {"role": "assistant", "content": "prefix " + "y" * 260_000},
            side_effect_call,
            side_effect_output,
            ordinary_tail,
            {"role": "user", "content": "continue after compaction"},
        ],
    }

    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 200
    assert len(seen_payloads) == 1
    upstream_input = seen_payloads[0]["input"]
    assert isinstance(upstream_input, list)
    assert side_effect_call in upstream_input
    assert side_effect_output in upstream_input
    assert all(
        not (
            isinstance(item, dict)
            and item.get("role") == "assistant"
            and item.get("content") == [{"type": "output_text", "text": ordinary_tail["content"]}]
        )
        for item in upstream_input
    )


@pytest.mark.asyncio
async def test_proxy_compact_omits_oversized_optional_tool_tail_before_upstream(async_client, monkeypatch):
    email = "compact-optional-tail@example.com"
    raw_account_id = "acc_compact_optional_tail"
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")},
    )
    assert response.status_code == 200

    seen_payloads: list[dict[str, object]] = []

    async def fake_compact(payload, headers, access_token, account_id):
        del headers, access_token, account_id
        seen_payloads.append(cast(dict[str, object], payload.to_payload()))
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    call = {
        "type": "function_call",
        "name": "read_file",
        "call_id": "call-route-tail",
        "arguments": "x" * 450_000,
    }
    output = {
        "type": "function_call_output",
        "call_id": "call-route-tail",
        "output": "latest ordinary result",
    }
    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [call, {"role": "assistant", "content": "middle"}, output],
        },
    )

    assert response.status_code == 200
    assert len(seen_payloads) == 1
    compact_input = cast(list[object], seen_payloads[0]["input"])
    assert call not in compact_input
    assert output not in compact_input
    assert "[compact trim]" in json.dumps(compact_input)
    assert "most recent context" not in json.dumps(compact_input)


@pytest.mark.asyncio
async def test_proxy_compact_surfaces_additional_quota_exhausted(async_client):
    email = "compact-gated@example.com"
    raw_account_id = "acc_compact_gated"
    auth_json = _make_auth_json(raw_account_id, email, plan_type="pro")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        additional_repo = AdditionalUsageRepository(session)
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=25.0,
            window="primary",
            reset_at=now_epoch + 300,
            window_minutes=5,
            recorded_at=now,
        )
        await additional_repo.add_entry(
            account_id=expected_account_id,
            limit_name="codex_other",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=100.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
            recorded_at=now,
        )

    payload = {"model": "gpt-5.3-codex-spark", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "quota_exhausted"


@pytest.mark.asyncio
async def test_proxy_compact_success(async_client, monkeypatch):
    email = "compact@example.com"
    raw_account_id = "acc_compact"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    seen = {}

    async def fake_compact(payload, headers, access_token, account_id):
        seen["access_token"] = access_token
        seen["account_id"] = account_id
        return OpenAIResponsePayload.model_validate({"output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    primary_reset = int(utcnow().replace(tzinfo=timezone.utc).timestamp()) + 300
    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=25.0,
            window="primary",
            reset_at=primary_reset,
            recorded_at=utcnow(),
            credits_has=True,
            credits_unlimited=False,
            credits_balance=12.5,
        )

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.json()["output"] == []
    assert seen["access_token"] == "access-token"
    assert seen["account_id"] == raw_account_id
    assert response.headers.get("x-codex-primary-used-percent") == "25.0"
    assert response.headers.get("x-codex-primary-window-minutes") == "300"
    assert response.headers.get("x-codex-primary-reset-at") == str(primary_reset)
    assert response.headers.get("x-codex-credits-has-credits") == "true"
    assert response.headers.get("x-codex-credits-unlimited") == "false"
    assert response.headers.get("x-codex-credits-balance") == "12.50"


@pytest.mark.asyncio
async def test_proxy_compact_ignores_file_pin_from_trimmed_optional_history(async_client, monkeypatch):
    for raw_account_id, email in (
        ("acc_compact_trim_file_owner", "compact-trim-file-owner@example.com"),
        ("acc_compact_trim_selected", "compact-trim-selected@example.com"),
    ):
        auth_json = _make_auth_json(raw_account_id, email)
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
        )
        assert response.status_code == 200

    from app.dependencies import get_proxy_service_for_app

    service = get_proxy_service_for_app(async_client._transport.app)
    async with SessionLocal() as session:
        accounts = (await session.execute(select(Account).order_by(Account.id))).scalars().all()
    file_owner = next(account for account in accounts if account.chatgpt_account_id == "acc_compact_trim_file_owner")
    selected_account = next(
        account for account in accounts if account.chatgpt_account_id == "acc_compact_trim_selected"
    )
    await service._pin_file_account("file_compact_trimmed_optional", file_owner.id)

    seen: dict[str, object] = {}

    async def fake_select_account(self, deadline, **kwargs):
        del self, deadline
        seen["preferred_account_id"] = kwargs.get("preferred_account_id")
        return proxy_module.AccountSelection(account=selected_account, error_message=None)

    async def fake_compact(payload, headers, access_token, account_id):
        del headers, access_token
        seen["upstream_account_id"] = account_id
        seen["upstream_payload"] = payload
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", fake_select_account)
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [
                {"role": "user", "content": "stable prelude"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "x" * 500_000},
                        {"type": "input_file", "file_id": "file_compact_trimmed_optional"},
                    ],
                },
                {"role": "user", "content": "continue after compaction"},
            ],
        },
    )

    assert response.status_code == 200
    assert seen["preferred_account_id"] is None
    assert seen["upstream_account_id"] == "acc_compact_trim_selected"
    upstream_payload = cast(ResponsesCompactRequest, seen["upstream_payload"]).to_payload()
    assert "file_compact_trimmed_optional" not in json.dumps(upstream_payload)


@pytest.mark.asyncio
async def test_proxy_compact_route_rejects_live_durable_turn_state_session_drift(async_client, monkeypatch):
    from app.dependencies import get_proxy_service_for_app

    email = "compact-turn-state-drift-route@example.com"
    raw_account_id = "acc_compact_turn_state_drift_route"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200
    account_id = generate_unique_account_id(raw_account_id, email)

    service = get_proxy_service_for_app(async_client._transport.app)
    turn_state = "turn-compact-route-session-drift"
    bridge_key = proxy_module._HTTPBridgeSessionKey("session_header", "compact-route-live-session", None)
    service._http_bridge_turn_state_index[(turn_state, None)] = bridge_key
    service._http_bridge_sessions[bridge_key] = SimpleNamespace(
        key=bridge_key,
        account=SimpleNamespace(id=account_id),
        durable_session_id="durable-live-session",
    )
    monkeypatch.setattr(
        service._durable_bridge,
        "lookup_turn_state_target",
        AsyncMock(return_value=SimpleNamespace(account_id=account_id, session_id="durable-other-session")),
    )
    compact = AsyncMock(
        return_value=CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})
    )
    monkeypatch.setattr(proxy_module, "core_compact_responses", compact)

    try:
        response = await async_client.post(
            "/backend-api/codex/responses/compact",
            headers={"x-codex-turn-state": turn_state},
            json={"model": "gpt-5.1", "instructions": "hi", "input": []},
        )
    finally:
        service._http_bridge_turn_state_index.pop((turn_state, None), None)
        service._http_bridge_sessions.pop(bridge_key, None)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "continuity_owner_conflict"
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_proxy_compact_route_preserves_legacy_raw_owner_conflict(async_client, monkeypatch):
    from app.modules.proxy.sticky_repository import StickySessionsRepository

    raw_owner_id = "acc_compact_raw_owner_route"
    raw_owner_email = "compact-raw-owner-route@example.com"
    previous_owner_id = "acc_compact_previous_owner_route"
    previous_owner_email = "compact-previous-owner-route@example.com"
    for account_id, email in (
        (raw_owner_id, raw_owner_email),
        (previous_owner_id, previous_owner_email),
    ):
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(_make_auth_json(account_id, email)), "application/json")},
        )
        assert response.status_code == 200
    raw_owner_account_id = generate_unique_account_id(raw_owner_id, raw_owner_email)
    previous_owner_account_id = generate_unique_account_id(previous_owner_id, previous_owner_email)
    raw_session = "compact-legacy-raw-conflict"

    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(
            raw_session,
            raw_owner_account_id,
            kind=StickySessionKind.CODEX_SESSION,
        )

    async def fake_previous_owner(self, *, previous_response_id, api_key, session_id=None, surface):
        del self, previous_response_id, api_key, session_id, surface
        return previous_owner_account_id

    compact = AsyncMock(
        return_value=CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_previous_owner)
    monkeypatch.setattr(proxy_module, "core_compact_responses", compact)

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers={"session_id": raw_session},
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [],
            "previous_response_id": "resp_compact_previous_owner_route",
        },
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "continuity_owner_conflict"
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_proxy_compact_normalizes_summary_output_for_codex_remote_v2(async_client, monkeypatch):
    email = "compact-v2-summary@example.com"
    raw_account_id = "acc_compact_v2_summary"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token, account_id
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "output": [
                    {
                        "id": "msg_compact_v2",
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "historical user text"}],
                    },
                    {
                        "id": "cmp_compact_v2",
                        "type": "compaction_summary",
                        "encrypted_content": "enc_compact_v2",
                    },
                ],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {
        "model": "gpt-5.5",
        "instructions": "Compact the conversation.",
        "input": [{"type": "message", "role": "user", "content": "hello"}],
    }
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 200
    compact_json = response.json()
    assert compact_json["object"] == "response.compaction"
    assert compact_json["output"] == [
        {
            "id": "cmp_compact_v2",
            "type": "compaction",
            "encrypted_content": "enc_compact_v2",
        }
    ]


@pytest.mark.asyncio
async def test_proxy_compact_headers_include_monthly_only_credits(async_client, monkeypatch):
    email = "compact-monthly@example.com"
    raw_account_id = "acc_compact_monthly"
    auth_json = _make_auth_json(raw_account_id, email, plan_type="free")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)

    async def fake_compact(payload, headers, access_token, account_id):
        return OpenAIResponsePayload.model_validate({"output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    monthly_reset = int(utcnow().replace(tzinfo=timezone.utc).timestamp()) + 30 * 24 * 3600
    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=40.0,
            window="monthly",
            reset_at=monthly_reset,
            window_minutes=43200,
            recorded_at=utcnow(),
            credits_has=True,
            credits_unlimited=False,
            credits_balance=8.75,
        )

    await get_rate_limit_headers_cache().invalidate()

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.headers.get("x-codex-monthly-used-percent") == "40.0"
    assert response.headers.get("x-codex-monthly-window-minutes") == "43200"
    assert response.headers.get("x-codex-monthly-reset-at") == str(monthly_reset)
    assert response.headers.get("x-codex-credits-has-credits") == "true"
    assert response.headers.get("x-codex-credits-unlimited") == "false"
    assert response.headers.get("x-codex-credits-balance") == "8.75"


@pytest.mark.asyncio
async def test_proxy_compact_hides_upstream_quota_for_api_key_clients_when_setting_enabled(async_client, monkeypatch):
    email = "compact-hidden@example.com"
    raw_account_id = "acc_compact_hidden"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=25.0,
            window="primary",
            reset_at=now_epoch + 300,
            window_minutes=5,
            recorded_at=now,
            credits_has=True,
            credits_unlimited=False,
            credits_balance=12.5,
        )

    _, key = await _create_api_key(name="compact-hidden", assigned_account_ids=[expected_account_id])

    async def fake_compact(payload, headers, access_token, account_id):
        return OpenAIResponsePayload.model_validate({"output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    settings = await async_client.put(
        "/api/settings",
        json={
            "apiKeyAuthEnabled": True,
            "hideUpstreamQuotaFromApiKeys": True,
        },
    )
    assert settings.status_code == 200

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json=payload,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 200
    assert response.json()["output"] == []
    assert response.headers.get("x-codex-primary-used-percent") is None
    assert response.headers.get("x-codex-primary-window-minutes") is None
    assert response.headers.get("x-codex-primary-reset-at") is None
    assert response.headers.get("x-codex-credits-has-credits") is None
    assert response.headers.get("x-codex-credits-unlimited") is None
    assert response.headers.get("x-codex-credits-balance") is None


@pytest.mark.asyncio
async def test_proxy_compact_success_preserves_compaction_payload(async_client, monkeypatch):
    email = "compact-pass-through@example.com"
    raw_account_id = "acc_compact_pass_through"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    session = _JsonSession(_SseResponse())

    @contextlib.asynccontextmanager
    async def lease_session(session_override=None):
        assert session_override is None
        yield session

    monkeypatch.setattr(proxy_client_module, "lease_http_session", lease_session)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "response.compaction"
    assert body["id"] == "resp_compact_summary_1"
    assert body["output"] == [
        {
            "type": "compaction",
            "status": "completed",
            "encrypted_content": "enc_compact_summary_1",
        }
    ]
    assert _session_call_url(session).endswith("/codex/responses")
    call_json = _session_call_json(session)
    assert call_json["stream"] is True
    assert call_json["store"] is False
    call_headers = cast(dict[str, str], session.calls[0]["headers"])
    assert call_headers["Accept"] == "text/event-stream"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/backend-api/codex/responses/compact",
        "/v1/responses/compact",
    ],
)
@pytest.mark.parametrize(
    ("tier", "prohibit_fast", "omit_account_header", "expected_tier"),
    [
        (None, False, False, None),
        ("priority", False, False, "priority"),
        ("fast", False, False, "priority"),
        ("ultrafast", False, False, "ultrafast"),
        ("priority", True, False, None),
        ("priority", False, True, "priority"),
    ],
)
async def test_proxy_compact_synthesizes_final_subscription_routing_hint(
    async_client,
    monkeypatch,
    path: str,
    tier: str | None,
    prohibit_fast: bool,
    omit_account_header: bool,
    expected_tier: str | None,
):
    imported = await async_client.post(
        "/api/accounts/import",
        files={
            "auth_json": (
                "auth.json",
                json.dumps(_make_auth_json("acc_compact_hint", "compact-hint@example.com")),
                "application/json",
            )
        },
    )
    assert imported.status_code == 200
    account_id = generate_unique_account_id("acc_compact_hint", "compact-hint@example.com")
    model = "gpt-5.6-sol"
    registry = get_model_registry()
    catalog_model = replace(
        registry.get_models_with_fallback()[model],
        raw={"service_tiers": [{"id": "priority"}, {"id": "ultrafast"}]},
    )
    await registry.update(
        {"plus": [catalog_model]},
        per_account_results={account_id: ("plus", [catalog_model])},
        active_account_plans={account_id: "plus"},
    )
    if omit_account_header:

        async def fresh_without_account_header(self, account: Account, **kwargs: object) -> Account:
            account.chatgpt_account_id = None
            return account

        monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh_without_account_header)
    settings = await async_client.put(
        "/api/settings", json={"prohibitFastMode": prohibit_fast, "apiKeyAuthEnabled": True}
    )
    assert settings.status_code == 200
    _, key = await _create_api_key(name="compact-hint")
    session = _JsonSession(_SseResponse())

    @contextlib.asynccontextmanager
    async def lease_session(session_override=None):
        assert session_override is None
        yield session

    monkeypatch.setattr(proxy_client_module, "lease_http_session", lease_session)
    payload: dict[str, object] = {"model": model, "instructions": "hi", "input": []}
    if tier is not None:
        payload["service_tier"] = tier
    response = await async_client.post(
        path,
        json=payload,
        headers={
            "authorization": f"Bearer {key}",
            "X-Codex-Routing-Hint": "model=untrusted;tier=ultrafast",
        },
    )
    assert response.status_code == 200, response.text
    assert len(session.calls) == 1
    outbound = _session_call_json(session)
    assert outbound.get("service_tier") == expected_tier
    assert outbound["input"] == [{"type": "compaction_trigger"}]
    assert outbound["instructions"] == "hi"
    headers = cast(dict[str, str], session.calls[0]["headers"])
    expected_hint = f"model={model}" + (f";tier={expected_tier}" if expected_tier else "")
    assert headers.get("x-codex-routing-hint") == expected_hint
    if omit_account_header:
        assert not any(name.lower() == "chatgpt-account-id" for name in headers)
    assert response.json()["output"][0]["encrypted_content"] == "enc_compact_summary_1"
    assert response.json().get("service_tier") is None


@pytest.mark.asyncio
async def test_compact_transport_without_subscription_provenance_omits_routing_hint():
    session = _JsonSession(_SseResponse())
    payload = ResponsesCompactRequest(model="gpt-5.6-sol", instructions="hi", input=[], service_tier="priority")
    await proxy_client_module.compact_responses(
        payload,
        {"X-Codex-Routing-Hint": "model=untrusted;tier=priority"},
        "test-token",
        "account-header-is-not-provenance",
        session=cast(aiohttp.ClientSession, session),
    )
    assert len(session.calls) == 1
    headers = cast(dict[str, str], session.calls[0]["headers"])
    assert not any(name.lower() == "x-codex-routing-hint" for name in headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses/compact/", "/v1/responses/compact/"])
async def test_compact_trailing_slash_rejection_does_not_dispatch(async_client, monkeypatch, path: str):
    compact = AsyncMock()
    monkeypatch.setattr(proxy_module, "core_compact_responses", compact)
    response = await async_client.post(path, json={"model": "gpt-5.6-sol", "instructions": "hi", "input": []})
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "invalid_request_error"
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_proxy_compact_masks_previous_response_not_found(async_client, monkeypatch):
    email = "compact-prev-missing@example.com"
    raw_account_id = "acc_compact_prev_missing"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token, account_id
        error_payload = openai_error(
            "invalid_request_error",
            "Previous response with id 'resp_compact_missing' not found.",
            error_type="invalid_request_error",
        )
        error_payload["error"]["param"] = "previous_response_id"
        raise ProxyResponseError(400, error_payload)

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 502
    body = response.json()
    assert body["error"]["code"] == "stream_incomplete"
    assert body["error"]["message"] == "Upstream websocket closed before response.completed"
    assert "resp_compact_missing" not in response.text


@pytest.mark.asyncio
async def test_proxy_compact_headers_normalize_weekly_only_with_stale_secondary(async_client, monkeypatch):
    email = "compact-weekly@example.com"
    raw_account_id = "acc_compact_weekly"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    now = utcnow()

    async def fake_compact(payload, headers, access_token, account_id):
        return OpenAIResponsePayload.model_validate({"output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    weekly_reset = now_epoch + 6 * 24 * 3600
    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=15.0,
            window="secondary",
            reset_at=now_epoch + 5 * 24 * 3600,
            window_minutes=10080,
            recorded_at=now - timedelta(days=2),
        )
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=80.0,
            window="primary",
            reset_at=weekly_reset,
            window_minutes=10080,
            recorded_at=now,
        )

    await get_rate_limit_headers_cache().invalidate()

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.headers.get("x-codex-primary-used-percent") is None
    assert response.headers.get("x-codex-secondary-used-percent") == "80.0"
    assert response.headers.get("x-codex-secondary-window-minutes") == "10080"
    assert response.headers.get("x-codex-secondary-reset-at") == str(weekly_reset)


@pytest.mark.asyncio
async def test_proxy_compact_headers_expire_elapsed_primary_rows(async_client, monkeypatch):
    email = "compact-expired@example.com"
    raw_account_id = "acc_compact_expired"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    weekly_reset = now_epoch + 5 * 24 * 3600

    async def fake_compact(payload, headers, access_token, account_id):
        return OpenAIResponsePayload.model_validate({"output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        # Upstream stopped reporting the primary window: the frozen 87%
        # sample with an elapsed reset must not be served downstream.
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=87.0,
            window="primary",
            reset_at=now_epoch - 7200,
            window_minutes=300,
            recorded_at=now - timedelta(hours=3),
        )
        await usage_repo.add_entry(
            account_id=expected_account_id,
            used_percent=40.0,
            window="secondary",
            reset_at=weekly_reset,
            window_minutes=10080,
            recorded_at=now,
        )

    await get_rate_limit_headers_cache().invalidate()

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.headers.get("x-codex-primary-used-percent") == "0.0"
    assert response.headers.get("x-codex-primary-reset-at") is None
    assert response.headers.get("x-codex-secondary-used-percent") == "40.0"
    assert response.headers.get("x-codex-secondary-reset-at") == str(weekly_reset)


@pytest.mark.asyncio
async def test_proxy_compact_usage_limit_marks_account(async_client, monkeypatch):
    email = "limit@example.com"
    raw_account_id = "acc_limit"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)

    async def fake_compact(payload, headers, access_token, account_id):
        raise ProxyResponseError(
            429,
            {
                "error": {
                    "type": "usage_limit_reached",
                    "message": "limit reached",
                    "plan_type": "plus",
                    "resets_at": 1767612327,
                }
            },
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 429
    error = response.json()["error"]
    assert error["type"] == "usage_limit_reached"

    async with SessionLocal() as session:
        account = await session.get(Account, expected_account_id)
        assert account is not None
        assert account.status == AccountStatus.RATE_LIMITED


@pytest.mark.asyncio
async def test_proxy_compact_retry_uses_refreshed_account_id(async_client, monkeypatch):
    email = "compact-retry@example.com"
    raw_account_id = "acc_compact_retry_old"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    captured_account_ids: list[str | None] = []

    async def fake_compact(payload, headers, access_token, account_id):
        captured_account_ids.append(account_id)
        if len(captured_account_ids) == 1:
            raise ProxyResponseError(
                401,
                openai_error("invalid_api_key", "token expired"),
            )
        return OpenAIResponsePayload.model_validate({"output": []})

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        if force:
            account.chatgpt_account_id = "acc_compact_retry_new"
        return account

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fake_ensure_fresh)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.json()["output"] == []
    assert captured_account_ids == ["acc_compact_retry_old", "acc_compact_retry_new"]


@pytest.mark.asyncio
async def test_proxy_compact_repeated_401_after_refresh_fails_over(async_client, monkeypatch):
    first_email = "compact-invalidated-a@example.com"
    first_raw_account_id = "acc_compact_invalidated_a"
    first_auth_json = _make_auth_json(first_raw_account_id, first_email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth-a.json", json.dumps(first_auth_json), "application/json")},
    )
    assert response.status_code == 200

    second_email = "compact-invalidated-b@example.com"
    second_raw_account_id = "acc_compact_invalidated_b"
    second_auth_json = _make_auth_json(second_raw_account_id, second_email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth-b.json", json.dumps(second_auth_json), "application/json")},
    )
    assert response.status_code == 200

    first_account_id = generate_unique_account_id(first_raw_account_id, first_email)
    second_account_id = generate_unique_account_id(second_raw_account_id, second_email)
    first_upstream_account_id = "chatgpt_compact_invalidated_a"
    second_upstream_account_id = "chatgpt_compact_invalidated_b"

    async with SessionLocal() as session:
        first_account = await session.get(Account, first_account_id)
        assert first_account is not None
        first_account.chatgpt_account_id = first_upstream_account_id
        second_account = await session.get(Account, second_account_id)
        assert second_account is not None
        second_account.chatgpt_account_id = second_upstream_account_id
        await session.commit()

    captured_account_ids: list[str | None] = []
    invalidated_account_id: str | None = None

    async def fake_compact(payload, headers, access_token, account_id):
        nonlocal invalidated_account_id
        if invalidated_account_id is None:
            invalidated_account_id = account_id
        captured_account_ids.append(account_id)
        if account_id == invalidated_account_id:
            raise ProxyResponseError(
                401,
                openai_error(
                    "invalid_api_key",
                    "Your authentication token has been invalidated. Please try signing in again.",
                    error_type="authentication_error",
                ),
            )
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        return account

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fake_ensure_fresh)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.json()["object"] == "response.compaction"
    assert captured_account_ids[:2] == [invalidated_account_id, invalidated_account_id]
    assert captured_account_ids[2] in {first_upstream_account_id, second_upstream_account_id}
    assert captured_account_ids[2] != invalidated_account_id


@pytest.mark.asyncio
async def test_proxy_compact_token_invalidated_marks_reauth_and_fails_over(async_client, monkeypatch):
    first_email = "compact-token-invalidated-a@example.com"
    first_raw_account_id = "acc_compact_token_invalidated_a"
    first_auth_json = _make_auth_json(first_raw_account_id, first_email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth-a.json", json.dumps(first_auth_json), "application/json")},
    )
    assert response.status_code == 200

    second_email = "compact-token-invalidated-b@example.com"
    second_raw_account_id = "acc_compact_token_invalidated_b"
    second_auth_json = _make_auth_json(second_raw_account_id, second_email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth-b.json", json.dumps(second_auth_json), "application/json")},
    )
    assert response.status_code == 200

    first_account_id = generate_unique_account_id(first_raw_account_id, first_email)
    second_account_id = generate_unique_account_id(second_raw_account_id, second_email)
    first_upstream_account_id = "chatgpt_compact_token_invalidated_a"
    second_upstream_account_id = "chatgpt_compact_token_invalidated_b"

    async with SessionLocal() as session:
        first_account = await session.get(Account, first_account_id)
        assert first_account is not None
        first_account.chatgpt_account_id = first_upstream_account_id
        second_account = await session.get(Account, second_account_id)
        assert second_account is not None
        second_account.chatgpt_account_id = second_upstream_account_id
        await session.commit()

    captured_account_ids: list[str | None] = []
    invalidated_upstream_account_id: str | None = None

    async def fake_compact(payload, headers, access_token, account_id):
        nonlocal invalidated_upstream_account_id
        if invalidated_upstream_account_id is None:
            invalidated_upstream_account_id = account_id
        captured_account_ids.append(account_id)
        if account_id == invalidated_upstream_account_id:
            raise ProxyResponseError(
                401,
                openai_error(
                    "token_invalidated",
                    "Your authentication token has been invalidated. Please try signing in again.",
                    error_type="authentication_error",
                ),
            )
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        return account

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fake_ensure_fresh)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert response.status_code == 200
    assert response.json()["object"] == "response.compaction"
    assert captured_account_ids[:2] == [invalidated_upstream_account_id, invalidated_upstream_account_id]
    assert captured_account_ids[2] in {first_upstream_account_id, second_upstream_account_id}
    assert captured_account_ids[2] != invalidated_upstream_account_id

    invalidated_account_id = (
        first_account_id if invalidated_upstream_account_id == first_upstream_account_id else second_account_id
    )

    async with SessionLocal() as session:
        invalidated_account = await session.get(Account, invalidated_account_id)
        assert invalidated_account is not None
        assert invalidated_account.status == AccountStatus.REAUTH_REQUIRED
        assert invalidated_account.deactivation_reason is not None
        assert "re-login required" in invalidated_account.deactivation_reason

    accounts_response = await async_client.get("/api/accounts")
    assert accounts_response.status_code == 200
    accounts = {account["accountId"]: account for account in accounts_response.json()["accounts"]}
    assert accounts[invalidated_account_id]["status"] == "reauth_required"

    from app.modules.read_snapshots.scheduler import ReadSnapshotScheduler

    worker = ReadSnapshotScheduler()
    assert await worker.leader.try_acquire()
    try:
        await worker.refresh_due()
    finally:
        assert await worker.stop()

    overview_response = await async_client.get("/api/dashboard/overview")
    assert overview_response.status_code == 200
    overview_accounts = {account["accountId"]: account for account in overview_response.json()["accounts"]}
    assert overview_accounts[invalidated_account_id]["status"] == "reauth_required"


@pytest.mark.asyncio
async def test_backend_compact_permanent_forced_refresh_failure_fails_over(async_client, monkeypatch):
    from app.core.auth.refresh import RefreshError

    account_ids: list[str] = []
    upstream_account_ids: list[str | None] = []
    for suffix in ("a", "b"):
        email = f"compact-revoked-refresh-{suffix}@example.com"
        raw_account_id = f"acc_compact_revoked_refresh_{suffix}"
        response = await async_client.post(
            "/api/accounts/import",
            files={
                "auth_json": (
                    f"auth-{suffix}.json",
                    json.dumps(_make_auth_json(raw_account_id, email)),
                    "application/json",
                )
            },
        )
        assert response.status_code == 200
        account_ids.append(generate_unique_account_id(raw_account_id, email))

    async with SessionLocal() as session:
        for suffix, account_id in zip(("a", "b"), account_ids, strict=True):
            account = await session.get(Account, account_id)
            assert account is not None
            account.chatgpt_account_id = f"chatgpt_compact_revoked_refresh_{suffix}"
        await session.commit()

    failed_account_id: str | None = None
    failed_upstream_account_id: str | None = None

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        del self, timeout_seconds
        nonlocal failed_account_id
        if failed_account_id is None:
            failed_account_id = account.id
        if force and account.id == failed_account_id:
            raise RefreshError(
                "refresh_token_invalidated",
                "Refresh token was revoked",
                True,
            )
        return account

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token
        nonlocal failed_upstream_account_id
        if failed_upstream_account_id is None:
            failed_upstream_account_id = account_id
        upstream_account_ids.append(account_id)
        if account_id == failed_upstream_account_id:
            raise ProxyResponseError(
                401,
                openai_error(
                    "token_revoked",
                    "Encountered invalidated oauth token for user, failing request",
                    error_type="authentication_error",
                ),
            )
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {"model": "gpt-5.6-sol", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 200
    assert len(upstream_account_ids) == 2
    assert upstream_account_ids[0] == failed_upstream_account_id
    assert upstream_account_ids[1] != failed_upstream_account_id
    assert failed_account_id is not None
    async with SessionLocal() as session:
        failed_account = await session.get(Account, failed_account_id)
        assert failed_account is not None
        assert failed_account.status == AccountStatus.REAUTH_REQUIRED


@pytest.mark.asyncio
async def test_proxy_compact_repeated_401_settles_reservation_if_error_recording_fails(async_client, monkeypatch):
    email = "compact-invalidated-settle@example.com"
    raw_account_id = "acc_compact_invalidated_settle"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    compact_calls = 0

    async def fake_compact(payload, headers, access_token, account_id):
        nonlocal compact_calls
        compact_calls += 1
        raise ProxyResponseError(
            401,
            openai_error(
                "invalid_api_key",
                "Your authentication token has been invalidated. Please try signing in again.",
                error_type="authentication_error",
            ),
        )

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        return account

    async def fake_handle_proxy_error(self, account, exc):
        raise RuntimeError("account health store unavailable")

    settle_compact_usage = AsyncMock()

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fake_ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_proxy_error", fake_handle_proxy_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_settle_compact_api_key_usage", settle_compact_usage)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    with pytest.raises(RuntimeError, match="account health store unavailable"):
        await async_client.post("/backend-api/codex/responses/compact", json=payload)
    assert compact_calls == 2
    settle_compact_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_compact_pinned_preflight_claim_timeout_settles_reservation(async_client, monkeypatch):
    """Regression: a file/previous-response-pinned compact whose freshness-check
    preflight hits a transient refresh-claim timeout MUST settle the API-key
    reservation before surfacing the retryable ``upstream_unavailable``.

    On the HTTP bridge / forwarded path ``_stream_responses`` passes an
    ``api_key_reservation_override`` with ``owns_reservation`` false, making
    ``compact_responses`` responsible for settling the reservation. A pinned
    request cannot fail over, so the pinned preflight branch surfaces the
    retryable ``upstream_unavailable`` instead of continuing. Before the fix that
    branch raised via ``_raise_proxy_unavailable`` BEFORE calling
    ``_settle_compact_api_key_usage`` (unlike the sibling post-401 forced-refresh
    pinned branch), leaving the reservation unfinished and holding API-key quota.
    """
    from app.core.auth.refresh import RefreshError

    email = "compact-pinned-preflight-settle@example.com"
    raw_account_id = "acc_compact_pinned_preflight_settle"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    async with SessionLocal() as session:
        owner_account_id = (await session.execute(select(Account.id))).scalars().one()

    # Pin the turn to the owner account so ``preferred_account_id`` is set and the
    # request cannot cross accounts on the transient claim timeout.
    async def fake_owner(self, *, previous_response_id, api_key, session_id=None, surface):
        del self, previous_response_id, api_key, session_id, surface
        return owner_account_id

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_owner)

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        del self, account, force, timeout_seconds
        raise RefreshError(
            "refresh_claim_timeout",
            "refresh claim held by another replica",
            False,
            transport_error=True,
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    settle_compact_usage = AsyncMock()
    monkeypatch.setattr(proxy_module.ProxyService, "_settle_compact_api_key_usage", settle_compact_usage)

    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "previous_response_id": "resp_pinned_owner",
    }
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    # Pinned transient contention surfaces as retryable upstream_unavailable (502).
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    # The reservation was settled before the branch raised (the fix): had the
    # branch raised first, the reservation would leak API-key quota.
    settle_compact_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_compact_pinned_preflight_transport_error_settles_reservation(async_client, monkeypatch):
    """Regression (finding #5): a file/previous-response-pinned compact whose
    freshness-check preflight fails with a GENUINE OAuth ``transport_error``
    (NOT claim contention) MUST settle the API-key reservation before raising the
    retryable ``upstream_unavailable``. On the HTTP bridge / forwarded path
    (``owns_reservation`` false) ``compact_responses`` is the sole settler; the
    pinned transport-error preflight branch previously raised via
    ``_raise_proxy_unavailable`` WITHOUT settling, leaking API-key quota (the
    claim-contention sibling settled, but the transport-error/permanent siblings
    did not)."""
    from app.core.auth.refresh import RefreshError

    email = "compact-pinned-preflight-transport@example.com"
    raw_account_id = "acc_compact_pinned_preflight_transport"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    async with SessionLocal() as session:
        owner_account_id = (await session.execute(select(Account.id))).scalars().one()

    async def fake_owner(self, *, previous_response_id, api_key, session_id=None, surface):
        del self, previous_response_id, api_key, session_id, surface
        return owner_account_id

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_owner)

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        del self, account, force, timeout_seconds
        raise RefreshError(
            "transport_error",
            "oauth refresh upstream timed out",
            False,
            transport_error=True,
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    settle_compact_usage = AsyncMock()
    monkeypatch.setattr(proxy_module.ProxyService, "_settle_compact_api_key_usage", settle_compact_usage)

    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "previous_response_id": "resp_pinned_owner_transport",
    }
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    # The reservation is settled before the pinned transport-error branch raises.
    settle_compact_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_compact_preflight_permanent_refresh_settles_reservation(async_client, monkeypatch):
    """Regression (finding #5): a permanent ``RefreshError`` on the compact
    freshness-check preflight MUST settle the API-key reservation before
    propagating (bridge/forwarded path: ``owns_reservation`` false, so
    ``compact_responses`` is the sole settler). The permanent preflight branch
    previously re-raised WITHOUT settling, leaking API-key quota."""
    from app.core.auth.refresh import RefreshError

    email = "compact-preflight-permanent-settle@example.com"
    raw_account_id = "acc_compact_preflight_permanent_settle"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None):
        del self, account, force, timeout_seconds
        raise RefreshError(
            "invalid_grant",
            "refresh token permanently rejected",
            True,
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    settle_compact_usage = AsyncMock()
    monkeypatch.setattr(proxy_module.ProxyService, "_settle_compact_api_key_usage", settle_compact_usage)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    # The permanent preflight failure keeps its prior escalation (it propagates
    # to the caller). Crucially the reservation is settled BEFORE that raise (the
    # fix): pre-fix the permanent preflight branch re-raised without settling,
    # leaking API-key quota on the bridge/forwarded path.
    with pytest.raises(RefreshError):
        await async_client.post("/backend-api/codex/responses/compact", json=payload)

    settle_compact_usage.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_compact_forwarded_bridge_preflight_budget_preserves_origin_reservation(
    async_client,
    monkeypatch,
):
    """A rejected forwarded compact leaves reservation cleanup with the origin.

    This drives the REAL external surface, not a handcrafted service call: it
    POSTs a signed forwarded request to the internal bridge endpoint
    (``/internal/bridge/responses``) carrying a real ``ApiKeyUsageReservation``
    (the reservation the ORIGIN instance created via ``_enforce_request_limits``,
    reproduced here through the api-keys service). ``internal_bridge_responses``
    parses the forward, sets ``skip_limit_enforcement`` + the
    ``api_key_reservation_override``, and ``_stream_responses`` extracts the
    terminal ``compaction_trigger`` and calls ``compact_responses`` with
    ``owns_reservation`` false — so ``_compact_or_stream_responses``'s ``finally``
    does NOT release the reservation. A receiver error is deliberately not a
    cleanup handoff: the origin sees the rejected forward and releases its own
    reservation. The receiver therefore returns its normal startup-error JSON
    and leaves the row reserved in this direct receiver-only test, proving that
    it did not steal cleanup ownership. The origin-owned release path is covered
    by the bridge's ``owner_forward_rejected`` handling in the surrounding
    response flow.
    """
    import app.modules.proxy._service.compact as compact_module
    from app.core.config.settings import get_settings
    from app.core.openai.requests import ResponsesCompactRequest, ResponsesRequest
    from app.db.models import ApiKeyUsageReservation
    from app.modules.api_keys.service import ApiKeysService, ApiKeyUsageReservationData
    from app.modules.proxy.api_key_usage import estimate_api_key_request_usage
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    # Import an account so the compact selection loop has a healthy candidate.
    email = "compact-forwarded-budget@example.com"
    raw_account_id = "acc_compact_forwarded_budget"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    # Enable API-key auth so the owner instance validates the forwarded key and
    # compact_responses receives a non-None api_key (otherwise the settle no-ops
    # and there is no reservation to leak).
    settings_resp = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings_resp.status_code == 200

    create = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "compact-forwarded-budget-key",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
        },
    )
    assert create.status_code == 200
    key_id = create.json()["id"]
    key = create.json()["key"]

    # Reproduce the origin instance's reservation: _enforce_request_limits creates
    # a real "reserved" ApiKeyUsageReservation row that the forward carries by id.
    compact_model = ResponsesCompactRequest.model_validate({"model": "gpt-5.1", "instructions": "hi", "input": []})
    async with SessionLocal() as session:
        api_keys_service = ApiKeysService(ApiKeysRepository(session))
        reservation = await api_keys_service.enforce_limits_for_request(
            key_id,
            request_model=compact_model.model,
            request_service_tier=None,
            request_usage_budget=estimate_api_key_request_usage(compact_model),
        )
        assert reservation is not None
    async with SessionLocal() as session:
        row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
        assert row is not None
        assert row.status == "reserved"

    # Build the signed forward the origin would send to this (owner) instance: a
    # ResponsesRequest whose input ends with a compaction_trigger (so the owner
    # extracts the compact payload), targeting this instance, carrying the
    # reservation override (owns_reservation=false on the owner).
    forwarded_payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [{"role": "user", "content": "hello"}, {"type": "compaction_trigger"}],
            "stream": True,
        }
    )
    context = HTTPBridgeForwardContext(
        origin_instance="origin-instance",
        target_instance=get_settings().http_responses_session_bridge_instance_id,
        codex_session_affinity=True,
        downstream_turn_state=None,
        reservation=ApiKeyUsageReservationData(
            reservation_id=reservation.reservation_id,
            key_id=key_id,
            model=compact_model.model,
        ),
    )
    headers = build_owner_forward_headers(
        headers={"authorization": f"Bearer {key}"},
        payload=forwarded_payload,
        context=context,
    )

    # Keep selection healthy; trip the first compact-local budget check.
    monkeypatch.setattr(compact_module, "_remaining_budget_seconds", lambda proxy, deadline: 0.0)

    response = await async_client.post(
        "/internal/bridge/responses",
        json=forwarded_payload.model_dump_for_forwarding(),
        headers=headers,
    )

    # The receiver rejects before acknowledging ownership, so the origin keeps
    # cleanup responsibility and the receiver returns a direct 502.
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "upstream_request_timeout"

    async with SessionLocal() as session:
        row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
        assert row is not None
        assert row.status == "reserved", f"forwarded receiver took origin cleanup ownership; status={row.status!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_count", [0, 2])
async def test_forwarded_compact_owner_miss_preserves_origin_reservation(async_client, monkeypatch, candidate_count):
    from app.core.config.settings import get_settings
    from app.core.openai.requests import ResponsesRequest
    from app.db.models import ApiKeyUsageReservation
    from app.modules.proxy.api_key_usage import estimate_api_key_request_usage
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    account_ids = []
    for index in range(candidate_count):
        account_ids.append(
            await _import_account(
                async_client, email=f"compact-miss-{index}@example.com", raw_account_id=f"acc_compact_miss_{index}"
            )
        )
    if account_ids:
        await _mark_account_status(account_ids[-1], AccountStatus.PAUSED)

    settings = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert settings.status_code == 200, settings.text
    key_data = {
        "name": "forwarded-compact-miss",
        "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
    }
    if account_ids:
        key_data["assignedAccountIds"] = account_ids
    key = await async_client.post("/api/api-keys/", json=key_data)
    assert key.status_code == 200, key.text
    assert key.json()["assignedAccountIds"] == account_ids
    payload = ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "compact",
            "input": [{"role": "user", "content": "hello"}, {"type": "compaction_trigger"}],
            "previous_response_id": "resp_unknown_compact_owner",
            "stream": True,
        }
    )
    async with SessionLocal() as session:
        reservation = await ApiKeysService(ApiKeysRepository(session)).enforce_limits_for_request(
            key.json()["id"],
            request_model=payload.model,
            request_service_tier=None,
            request_usage_budget=estimate_api_key_request_usage(payload),
        )
        assert reservation is not None
        row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
        assert row is not None and row.status == "reserved"

    context = HTTPBridgeForwardContext(
        origin_instance="origin-instance",
        target_instance=get_settings().http_responses_session_bridge_instance_id,
        codex_session_affinity=True,
        downstream_turn_state=None,
        reservation=reservation,
    )
    headers = build_owner_forward_headers(
        headers={"authorization": f"Bearer {key.json()['key']}"}, payload=payload, context=context
    )
    upstream = AsyncMock(side_effect=AssertionError("owner lookup miss must not dispatch compact"))
    monkeypatch.setattr(proxy_module, "core_compact_responses", upstream)
    response = await async_client.post(
        "/internal/bridge/responses", json=payload.model_dump_for_forwarding(), headers=headers
    )
    upstream.assert_not_awaited()
    # The receiver rejects before acknowledging ownership, so the origin keeps
    # cleanup responsibility and the receiver returns a direct 502.
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
    async with SessionLocal() as session:
        row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
        assert row is not None and row.status == "reserved"
        limits = await ApiKeysRepository(session).get_limits_by_key(key.json()["id"])
        assert limits[0].current_value > 0


@pytest.mark.asyncio
async def test_proxy_compact_retryable_transport_failure_retries_same_contract_only(async_client, monkeypatch):
    email = "compact-safe-retry@example.com"
    raw_account_id = "acc_compact_safe_retry"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    compact_calls: list[str | None] = []
    stream_calls: list[str] = []

    async def fake_compact(payload, headers, access_token, account_id):
        compact_calls.append(account_id)
        if len(compact_calls) == 1:
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "temporary compact failure"),
                failure_phase="status",
                retryable_same_contract=True,
            )
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "output": [{"type": "reasoning", "encrypted_content": "enc_retry_success"}],
            }
        )

    async def fake_stream(*args, **kwargs):
        stream_calls.append("called")
        if False:
            yield ""

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": []}
    response = await async_client.post("/backend-api/codex/responses/compact", json=payload)

    assert response.status_code == 200
    assert response.json()["object"] == "response.compaction"
    assert compact_calls == [raw_account_id, raw_account_id]
    assert stream_calls == []


@pytest.mark.asyncio
async def test_proxy_compact_ambiguous_process_network_failure_is_neutral_and_not_replayed(
    async_client,
    monkeypatch,
):
    email = "compact-network-neutral@example.com"
    raw_account_id = "acc_compact_network_neutral"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200
    compact_calls = 0

    async def fake_compact(payload, headers, access_token, account_id):
        nonlocal compact_calls
        del payload, headers, access_token, account_id
        compact_calls += 1
        raise ProxyResponseError(
            502,
            openai_error("proxy_network_unavailable", "Temporary local network failure"),
            failure_phase="request",
            retryable_same_contract=False,
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={"model": "gpt-5.1", "instructions": "hi", "input": []},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "proxy_network_unavailable"
    assert compact_calls == 1
    async with SessionLocal() as session:
        account = await session.get(Account, generate_unique_account_id(raw_account_id, email))
        assert account is not None
        assert account.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_proxy_compact_output_round_trips_into_followup_responses_without_pruning(async_client, monkeypatch):
    email = "compact-round-trip@example.com"
    raw_account_id = "acc_compact_round_trip"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    compact_window = {
        "object": "response.compaction",
        "output": [
            {
                "type": "compaction",
                "id": "msg_compact_round_trip",
                "encrypted_content": "preserve me exactly",
            },
            {"type": "reasoning", "encrypted_content": "enc_round_trip_state"},
        ],
        "retained_items": [{"type": "item_reference", "id": "msg_original_round_trip"}],
    }
    expected_compact_window = {
        **compact_window,
        "output": [{"type": "compaction", "encrypted_content": "preserve me exactly"}],
    }
    seen_inputs: list[object] = []

    async def fake_compact(payload, headers, access_token, account_id):
        return CompactResponsePayload.model_validate(compact_window)

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        seen_inputs.append(payload.input)
        yield 'data: {"type":"response.completed","response":{"id":"resp_round_trip"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    compact_payload = {"model": "gpt-5.1", "instructions": "compact", "input": []}
    compact_response = await async_client.post("/backend-api/codex/responses/compact", json=compact_payload)
    assert compact_response.status_code == 200
    assert compact_response.json() == expected_compact_window

    stream_payload = {
        "model": "gpt-5.1",
        "instructions": "continue",
        "input": compact_response.json()["output"],
        "stream": True,
    }
    response = await async_client.post("/backend-api/codex/responses", json=stream_payload)

    assert response.status_code == 200
    assert seen_inputs == [expected_compact_window["output"]]


_NEUTRAL_FULL_RESEND_INPUT: list[dict[str, object]] = [
    {"role": "user", "content": "hello"},
    {"role": "assistant", "content": [{"type": "output_text", "text": "hi there"}]},
    {"role": "user", "content": "please compact"},
]


async def _import_account(async_client, *, email: str, raw_account_id: str) -> str:
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200
    return generate_unique_account_id(raw_account_id, email)


async def _mark_account_status(account_id: str, status: AccountStatus) -> None:
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        account.status = status
        if status in (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED):
            account.reset_at = int(utcnow().replace(tzinfo=timezone.utc).timestamp()) + 3600
        await session.commit()
    get_account_selection_cache().invalidate()


def _pin_previous_response_owner(monkeypatch, owner_account_id: str) -> None:
    async def fake_owner(self, *, previous_response_id, api_key, session_id=None, surface, **kwargs):
        del self, previous_response_id, api_key, session_id, surface, kwargs
        return owner_account_id

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_owner)


def _recording_compact(
    calls: list[tuple[str | None, dict[str, object], dict[str, str]]],
    *,
    fail_accounts_with: dict[str, ProxyResponseError] | None = None,
):
    async def fake_compact(payload, headers, access_token, account_id):
        del access_token
        calls.append((account_id, cast(dict[str, object], payload.to_payload()), dict(headers)))
        if fail_accounts_with and account_id in fail_accounts_with:
            raise fail_accounts_with[account_id]
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    return fake_compact


def _usage_limit_429() -> ProxyResponseError:
    return ProxyResponseError(
        429,
        {
            "error": {
                "type": "usage_limit_reached",
                "message": "limit reached",
                "plan_type": "plus",
                "resets_at": int(utcnow().replace(tzinfo=timezone.utc).timestamp()) + 3600,
            }
        },
    )


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_selection_time_quota_loss_replays_account_neutral_full_resend(
    async_client, monkeypatch
):
    """A previous-response-pinned compact whose owner is quota-excluded at
    selection time recovers by dropping the anchor and replaying the verified
    account-neutral full resend on a healthy account instead of wedging."""
    owner_account_id = await _import_account(
        async_client, email="compact-quota-owner@example.com", raw_account_id="acc_quota_owner"
    )
    await _import_account(async_client, email="compact-quota-alt@example.com", raw_account_id="acc_quota_alt")
    await _mark_account_status(owner_account_id, AccountStatus.RATE_LIMITED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": _NEUTRAL_FULL_RESEND_INPUT,
            "previous_response_id": "resp_quota_anchor",
        },
    )

    assert response.status_code == 200, response.text
    assert [account_id for account_id, _payload, _headers in calls] == ["acc_quota_alt"]
    replay_payload = calls[0][1]
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == _NEUTRAL_FULL_RESEND_INPUT


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_in_request_quota_429_replays_account_neutral_full_resend(
    async_client, monkeypatch
):
    """An owner that 429s mid-request (pre-visible quota failover) is excluded
    and the verified account-neutral full resend recovers on the other account
    instead of re-raising the owner's 429 forever."""
    owner_account_id = await _import_account(
        async_client, email="compact-429-owner@example.com", raw_account_id="acc_429_owner"
    )
    await _import_account(async_client, email="compact-429-alt@example.com", raw_account_id="acc_429_alt")
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(
        proxy_module,
        "core_compact_responses",
        _recording_compact(calls, fail_accounts_with={"acc_429_owner": _usage_limit_429()}),
    )

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": _NEUTRAL_FULL_RESEND_INPUT,
            "previous_response_id": "resp_429_anchor",
        },
    )

    assert response.status_code == 200, response.text
    assert [account_id for account_id, _payload, _headers in calls] == ["acc_429_owner", "acc_429_alt"]
    owner_payload, replay_payload = calls[0][1], calls[1][1]
    assert owner_payload["previous_response_id"] == "resp_429_anchor"
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == owner_payload["input"]


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_post_selection_401_stays_owner_bound(async_client, monkeypatch):
    """A repeated 401 after the forced refresh excludes the owner for a
    non-quota reason, so account-neutral replay must not activate and the
    owner's authentication failure surfaces unchanged."""
    owner_account_id = await _import_account(
        async_client, email="compact-401-owner@example.com", raw_account_id="acc_401_owner"
    )
    await _import_account(async_client, email="compact-401-alt@example.com", raw_account_id="acc_401_alt")
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    async def fake_ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        del self, force, timeout_seconds
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    unauthorized = ProxyResponseError(401, openai_error("unauthorized", "token rejected"))
    monkeypatch.setattr(
        proxy_module,
        "core_compact_responses",
        _recording_compact(calls, fail_accounts_with={"acc_401_owner": unauthorized}),
    )

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": _NEUTRAL_FULL_RESEND_INPUT,
            "previous_response_id": "resp_401_anchor",
        },
    )

    assert response.status_code == 401
    assert [account_id for account_id, _payload, _headers in calls] == ["acc_401_owner", "acc_401_owner"]


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_quota_loss_stays_owner_bound_without_retained_prior_output(
    async_client, monkeypatch
):
    """A multi-item history without retained assistant output cannot be proven
    a full resend (it may be a delta the owner account resolves through the
    anchor), so nothing is sent to another account."""
    owner_account_id = await _import_account(
        async_client, email="compact-delta-owner@example.com", raw_account_id="acc_delta_owner"
    )
    await _import_account(async_client, email="compact-delta-alt@example.com", raw_account_id="acc_delta_alt")
    await _mark_account_status(owner_account_id, AccountStatus.RATE_LIMITED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [
                {"role": "user", "content": "first delta turn"},
                {"role": "user", "content": "second delta turn"},
            ],
            "previous_response_id": "resp_delta_anchor",
        },
    )

    assert response.status_code >= 400
    assert calls == []


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_quota_loss_stays_owner_bound_with_account_scoped_history(
    async_client, monkeypatch
):
    """A history carrying account-scoped state (an encrypted compaction item)
    fails the shared account-neutral fresh-replay gate and never crosses
    accounts."""
    owner_account_id = await _import_account(
        async_client, email="compact-scoped-owner@example.com", raw_account_id="acc_scoped_owner"
    )
    await _import_account(async_client, email="compact-scoped-alt@example.com", raw_account_id="acc_scoped_alt")
    await _mark_account_status(owner_account_id, AccountStatus.RATE_LIMITED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": [
                {"type": "compaction", "encrypted_content": "enc_owner_scoped_state"},
                *_NEUTRAL_FULL_RESEND_INPUT,
            ],
            "previous_response_id": "resp_scoped_anchor",
        },
    )

    assert response.status_code >= 400
    assert calls == []


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_quota_loss_stays_owner_bound_with_session_identity(async_client, monkeypatch):
    """A session identity on the request can bind live or durable HTTP-bridge
    continuity that still names the lost owner; without rebinding machinery the
    request stays owner-bound."""
    owner_account_id = await _import_account(
        async_client, email="compact-session-owner@example.com", raw_account_id="acc_session_owner"
    )
    await _import_account(async_client, email="compact-session-alt@example.com", raw_account_id="acc_session_alt")
    await _mark_account_status(owner_account_id, AccountStatus.RATE_LIMITED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": _NEUTRAL_FULL_RESEND_INPUT,
            "previous_response_id": "resp_session_anchor",
        },
        headers={"session_id": "sid-compact-session-bound"},
    )

    assert response.status_code >= 400
    assert calls == []


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_non_quota_loss_stays_owner_bound(async_client, monkeypatch):
    """An owner unselectable for a non-quota reason (operator pause) keeps
    today's fail-closed surface; recovery requires quota-caused owner loss."""
    owner_account_id = await _import_account(
        async_client, email="compact-paused-owner@example.com", raw_account_id="acc_paused_owner"
    )
    await _import_account(async_client, email="compact-paused-alt@example.com", raw_account_id="acc_paused_alt")
    await _mark_account_status(owner_account_id, AccountStatus.PAUSED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": _NEUTRAL_FULL_RESEND_INPUT,
            "previous_response_id": "resp_paused_anchor",
        },
    )

    assert response.status_code >= 400
    assert calls == []


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_policy_skip_stays_owner_bound_despite_quota_status(async_client, monkeypatch):
    """An owner the selector skips for routing policy (API-key assignment
    scope) must stay owner-bound even when its persisted status happens to be
    quota-exhausted: policy, not quota, caused the selection loss."""
    owner_account_id = await _import_account(
        async_client, email="compact-policy-owner@example.com", raw_account_id="acc_policy_owner"
    )
    alt_account_id = await _import_account(
        async_client, email="compact-policy-alt@example.com", raw_account_id="acc_policy_alt"
    )
    await _mark_account_status(owner_account_id, AccountStatus.RATE_LIMITED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    settings_resp = await async_client.put(
        "/api/settings",
        json={"totpRequiredOnLogin": False, "apiKeyAuthEnabled": True},
    )
    assert settings_resp.status_code == 200
    _key_id, key = await _create_api_key(
        name="compact-policy-scope-key",
        assigned_account_ids=[alt_account_id],
    )

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        json={
            "model": "gpt-5.1",
            "instructions": "hi",
            "input": _NEUTRAL_FULL_RESEND_INPUT,
            "previous_response_id": "resp_policy_anchor",
        },
        headers={"authorization": f"Bearer {key}"},
    )

    assert response.status_code >= 400
    assert calls == []


@pytest.mark.asyncio
async def test_proxy_compact_pinned_owner_with_additional_turn_state_pin_records_fail_closed(
    async_client, monkeypatch, caplog
):
    """A previous-response pin accompanied by a turn-state pin on the same
    owner stays owner-bound (recovery never activates for additional owner
    pins), but the unavailable owner must still record the compact
    continuity_fail_closed outcome on the common pinned-selection failure
    path instead of skipping the recording branch entirely."""
    owner_account_id = await _import_account(
        async_client, email="compact-multipin-owner@example.com", raw_account_id="acc_multipin_owner"
    )
    await _import_account(async_client, email="compact-multipin-alt@example.com", raw_account_id="acc_multipin_alt")
    await _mark_account_status(owner_account_id, AccountStatus.RATE_LIMITED)
    _pin_previous_response_owner(monkeypatch, owner_account_id)

    async def fake_turn_state_owner(self, *, turn_state, api_key, fail_on_missing=True):
        del self, turn_state, api_key, fail_on_missing
        return owner_account_id

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_compact_turn_state_owner", fake_turn_state_owner)

    calls: list[tuple[str | None, dict[str, object], dict[str, str]]] = []
    monkeypatch.setattr(proxy_module, "core_compact_responses", _recording_compact(calls))

    with caplog.at_level(logging.INFO):
        response = await async_client.post(
            "/backend-api/codex/responses/compact",
            json={
                "model": "gpt-5.1",
                "instructions": "hi",
                "input": _NEUTRAL_FULL_RESEND_INPUT,
                "previous_response_id": "resp_multipin_anchor",
            },
            headers={"x-codex-turn-state": "ts-multipin-owner-bound"},
        )

    assert response.status_code >= 400
    assert calls == []
    assert "blocked_reason=additional_owner_pins" in caplog.text
    assert "continuity_fail_closed surface=compact reason=owner_account_unavailable" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("abandon_lease", [False, True], ids=["complete", "abandoned"])
async def test_proxy_compact_lease_keeps_its_ttl_when_dashboard_lowers_lease_ttl(
    async_client, monkeypatch, abandon_lease
):
    """Lowering the TTL must not reclaim a compact slot before its 900 s deadline."""
    import asyncio
    import time

    from app.core.config.settings_cache import get_settings_cache
    from app.dependencies import get_proxy_service_for_app
    from app.modules.proxy._load_balancer.types import AccountConcurrencyCaps
    from app.modules.proxy.load_balancer import effective_routing_tunables
    from tests.simulation.virtual_time import VirtualClock, VirtualScheduler

    email = "compact-lease-ttl-change@example.com"
    raw_account_id = "acc_compact_lease_ttl_change"
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")},
    )
    assert response.status_code == 200
    account_id = generate_unique_account_id(raw_account_id, email)

    service = get_proxy_service_for_app(async_client._transport.app)
    clock = VirtualClock(epoch_value=time.time())
    scheduler = VirtualScheduler(clock)
    balancer = service._load_balancer
    monkeypatch.setattr(service, "_clock", clock)
    monkeypatch.setattr(service, "_scheduler", scheduler)
    monkeypatch.setattr(balancer, "_clock", clock)

    release_lease = balancer.release_account_lease
    abandoned_lease = None

    async def abandon_on_cleanup(lease):
        nonlocal abandoned_lease
        if lease is not None:
            abandoned_lease = lease

    if abandon_lease:
        monkeypatch.setattr(balancer, "release_account_lease", abandon_on_cleanup)

    started = asyncio.Event()
    release_upstream = asyncio.Event()

    async def paused_compact(payload, headers, access_token, upstream_account_id):
        del payload, headers, access_token, upstream_account_id
        started.set()
        await release_upstream.wait()
        return CompactResponsePayload.model_validate({"object": "response.compaction", "output": []})

    monkeypatch.setattr(proxy_module, "core_compact_responses", paused_compact)

    compact_task = asyncio.create_task(
        async_client.post(
            "/backend-api/codex/responses/compact",
            json={"model": "gpt-5.1", "instructions": "hi", "input": []},
        )
    )
    extra_lease = None
    try:
        # Real timeouts only catch a hung test; scheduler.advance drives product time.
        await asyncio.wait_for(started.wait(), timeout=10)
        assert (await service._load_balancer.account_pressure_snapshot(account_id))[0] == 1

        lowered = await async_client.put("/api/settings", json={"proxyAccountLeaseTtlSeconds": 600})
        assert lowered.status_code == 200, lowered.text

        snapshot = effective_routing_tunables(await get_settings_cache().get())
        assert snapshot.lease_ttl_seconds == 600.0

        await scheduler.advance(700.0)
        assert not compact_task.done()
        caps = AccountConcurrencyCaps(response_create_limit=1, stream_limit=0)
        extra_lease = await balancer.acquire_account_lease(
            account_id, kind="response_create", concurrency_caps=caps, routing_tunables=snapshot
        )
        assert extra_lease is None, "in-flight compact lease was stale-reclaimed under the lowered TTL"

        if abandon_lease:
            await scheduler.advance(199.0)
            timed_out = await asyncio.wait_for(asyncio.shield(compact_task), timeout=10)
            assert timed_out.status_code == 502
            assert timed_out.json()["error"]["code"] == "upstream_request_timeout"
            assert abandoned_lease is not None
            extra_lease = await balancer.acquire_account_lease(
                account_id, kind="response_create", concurrency_caps=caps, routing_tunables=snapshot
            )
            assert extra_lease is None, "abandoned lease lost protection before the request deadline"

            await scheduler.advance(1.0)
            extra_lease = await balancer.acquire_account_lease(
                account_id, kind="response_create", concurrency_caps=caps, routing_tunables=snapshot
            )
            assert extra_lease is not None, "abandoned lease was not reclaimed at the request deadline"
    finally:
        await release_lease(extra_lease)
        release_upstream.set()
        completed = await asyncio.wait_for(compact_task, timeout=10)
        await release_lease(abandoned_lease)

    assert completed.status_code == (502 if abandon_lease else 200)
    assert (await service._load_balancer.account_pressure_snapshot(account_id))[0] == 0


@pytest.mark.asyncio
async def test_proxy_compact_handed_off_lease_released_when_token_decrypt_fails(async_client, monkeypatch):
    """A decrypt failure before the upstream call must still release the compact lease."""
    from app.dependencies import get_proxy_service_for_app

    email = "compact-decrypt-fail@example.com"
    raw_account_id = "acc_compact_decrypt_fail"
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_account_id, email)), "application/json")},
    )
    assert response.status_code == 200
    account_id = generate_unique_account_id(raw_account_id, email)

    service = get_proxy_service_for_app(async_client._transport.app)
    compact = AsyncMock()
    monkeypatch.setattr(proxy_module, "core_compact_responses", compact)

    def fail_decrypt(_encrypted: bytes) -> str:
        raise RuntimeError("decrypt failed")

    monkeypatch.setattr(service._encryptor, "decrypt", fail_decrypt)

    with pytest.raises(RuntimeError, match="decrypt failed"):
        await async_client.post(
            "/backend-api/codex/responses/compact",
            json={"model": "gpt-5.1", "instructions": "hi", "input": []},
        )

    compact.assert_not_awaited()
    assert (await service._load_balancer.account_pressure_snapshot(account_id))[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("source_present", [False, True], ids=["no-source", "with-source"])
@pytest.mark.parametrize(
    "token_kind",
    ["opaque_retired", "registered_synthetic_retired", "unregistered_synthetic"],
)
async def test_proxy_compact_retired_turn_state_fails_closed_and_preserves_unregistered_fallback(
    async_client,
    monkeypatch,
    source_present: bool,
    token_kind: str,
):
    from sqlalchemy import update

    from app.core.utils.time import to_utc_naive
    from app.db.models import HttpBridgeSessionRecord
    from app.modules.proxy.durable_bridge_runtime import http_bridge_owner_process_epoch
    from tests.integration.test_model_source_routing import _create_model_source

    model = f"compact-retired-turn-state-{source_present}-{token_kind}"
    if source_present:
        await _create_model_source(
            async_client,
            name=f"compact-retired-source-{token_kind}",
            model=model,
            base_url="http://127.0.0.1:1/v1",
            supports_responses=True,
        )

    owner_raw = "acc_compact_retired_owner"
    other_raw = "acc_compact_retired_other"
    owner_email = "compact-retired-owner@example.com"
    other_email = "compact-retired-other@example.com"
    owner_resp = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(owner_raw, owner_email)), "application/json")},
    )
    assert owner_resp.status_code == 200
    owner_account_id = generate_unique_account_id(owner_raw, owner_email)
    if token_kind != "unregistered_synthetic":
        other_resp = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(_make_auth_json(other_raw, other_email)), "application/json")},
        )
        assert other_resp.status_code == 200

    service = get_proxy_service_for_app(async_client._transport.app)
    turn_state = (
        "opaque-compact-retired-token"
        if token_kind == "opaque_retired"
        else "http_turn_compact_registered_retired"
        if token_kind == "registered_synthetic_retired"
        else "http_turn_compact_unregistered_placeholder"
    )

    if token_kind != "unregistered_synthetic":
        claim = await service._durable_bridge.claim_live_session(
            session_key_kind="prompt_cache",
            session_key_value=f"compact-retired-session-{source_present}-{token_kind}",
            api_key_id=None,
            instance_id="instance-a",
            owner_process_epoch=http_bridge_owner_process_epoch(),
            lease_ttl_seconds=60.0,
            account_id=owner_account_id,
            model=model,
            service_tier=None,
            latest_turn_state=turn_state,
            latest_response_id=None,
            allow_takeover=True,
        )
        await service._durable_bridge.register_turn_state(
            session_id=claim.session_id,
            api_key_id=None,
            instance_id="instance-a",
            owner_epoch=claim.owner_epoch,
            turn_state=turn_state,
            lease_ttl_seconds=60.0,
        )
        async with SessionLocal() as session:
            await session.execute(
                update(HttpBridgeSessionRecord)
                .where(HttpBridgeSessionRecord.id == claim.session_id)
                .values(continuity_abandoned_at=to_utc_naive(utcnow()))
            )
            await session.commit()

    compact_calls: list[str | None] = []

    async def fake_compact(payload, headers, access_token, account_id):
        del payload, headers, access_token
        compact_calls.append(account_id)
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "model": model,
                "output": [],
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        "/backend-api/codex/responses/compact",
        headers={"x-codex-turn-state": turn_state},
        json={
            "model": model,
            "instructions": "continue",
            "input": [],
        },
    )

    if token_kind == "unregistered_synthetic":
        if source_present:
            # Unregistered placeholder is not continuity-owned; source routing
            # rejects remote compaction cleanly without falling back to accounts.
            assert response.status_code == 400, response.text
            assert compact_calls == []
        else:
            assert response.status_code == 200, response.text
            assert compact_calls == [owner_raw]
    else:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "turn_state_owner_unavailable"
        assert compact_calls == []
