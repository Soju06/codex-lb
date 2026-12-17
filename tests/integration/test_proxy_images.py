"""Integration tests for the OpenAI Images API compatibility surface.

These exercise ``POST /v1/images/generations`` and ``POST /v1/images/edits``
end-to-end with a fake upstream Responses stream. They mirror the patterns
from ``test_proxy_responses.py`` (account import + ``core_stream_responses``
monkeypatch) so we cover the full request -> account selection -> SSE
translation -> public response shape pipeline.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from httpx import AsyncByteStream
from sqlalchemy import select
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse

import app.modules.proxy.api as proxy_api_module
import app.modules.proxy.load_balancer as load_balancer_module
import app.modules.proxy.service as proxy_module
from app.core.auth import generate_unique_account_id
from app.core.config.settings import Settings
from app.core.exceptions import ProxyModelNotAllowed, ProxyRateLimitError
from app.core.multipart import MultipartPolicy
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, ApiKeyUsageReservation, DashboardSettings
from app.db.session import SessionLocal
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.usage.repository import AdditionalUsageRepository

pytestmark = pytest.mark.integration


class _NeverReadStream(AsyncByteStream):
    def __init__(self) -> None:
        self.iterated = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.iterated = True
        raise AssertionError("request body must not be consumed")
        yield b""  # pragma: no cover


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _make_auth_json(account_id: str, email: str, *, plan_type: str = "plus") -> dict:
    payload = {
        "email": email,
        "chatgpt_account_id": account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type},
    }
    return {
        "tokens": {
            "idToken": _encode_jwt(payload),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": account_id,
        },
    }


async def _import_account(async_client, account_id: str, email: str, *, plan_type: str = "plus") -> str:
    auth_json = _make_auth_json(account_id, email, plan_type=plan_type)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200
    return generate_unique_account_id(account_id, email)


async def _enable_api_key_auth(async_client) -> None:
    response = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert response.status_code == 200


def _sse(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


@pytest.fixture(autouse=True)
def _disable_http_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="auto",
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)


# ---------------------------------------------------------------------------
# /v1/images/generations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_images_generations_unsupported_model_returns_400(async_client, caplog):
    with caplog.at_level(logging.INFO, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/generations",
            json={"model": "dall-e-3", "prompt": "a red circle"},
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert (
        "images_route_complete route=generations model=invalid stream=false status=400 outcome=invalid_request"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_generations_model_policy_rejection_records_route_observability(
    async_client,
    monkeypatch,
    caplog,
):
    def reject_model_access(*args, **kwargs):
        del args, kwargs
        raise ProxyModelNotAllowed("This API key does not have access to model 'gpt-image-2'")

    monkeypatch.setattr(proxy_api_module, "validate_model_access", reject_model_access)

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/generations",
            json={"model": "gpt-image-2", "prompt": "a red circle"},
        )
    assert response.status_code == 403
    body = response.json()
    assert body["error"]["type"] == "permission_error"
    assert (
        "images_route_complete route=generations model=gpt-image-2 stream=false status=403 outcome=model_not_allowed"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_generations_quota_rejection_records_route_observability(async_client, monkeypatch, caplog):
    async def reject_request_limits(*args, **kwargs):
        del args, kwargs
        raise ProxyRateLimitError("API key quota exceeded")

    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", reject_request_limits)

    with caplog.at_level(logging.INFO, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/generations",
            json={"model": "gpt-image-2", "prompt": "a red circle"},
        )

    assert response.status_code == 429
    assert (
        "images_route_complete route=generations model=gpt-image-2 stream=false status=429 outcome=rate_limited"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_generations_auth_rejection_records_route_observability(async_client, caplog):
    await _enable_api_key_auth(async_client)

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/generations",
            json={"model": "gpt-image-2", "prompt": "a red circle"},
        )

    assert response.status_code == 401
    message = "images_route_complete route=generations model=gpt-image-2 stream=false status=401 outcome=auth_error"
    assert message in caplog.text
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_backend_codex_images_generations_alias_uses_same_validation(async_client):
    response = await async_client.post(
        "/backend-api/codex/images/generations",
        json={"model": "dall-e-3", "prompt": "a red circle"},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["param"] == "model"


@pytest.mark.asyncio
async def test_backend_codex_images_generations_alias_auth_rejection_records_route_observability(async_client, caplog):
    await _enable_api_key_auth(async_client)

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/backend-api/codex/images/generations",
            json={"model": "gpt-image-2", "prompt": "a red circle"},
        )

    assert response.status_code == 401
    message = "images_route_complete route=generations model=gpt-image-2 stream=false status=401 outcome=auth_error"
    assert message in caplog.text
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_images_generations_trailing_slash_parity_between_v1_and_codex_alias(async_client):
    # Codex joins `base_url` + "images/generations" without a trailing slash,
    # so only the exact paths are handled. The trailing-slash variants fall
    # through to the SPA catch-all route and must fail identically (405 with
    # the OpenAI error envelope) on the canonical and alias surfaces.
    payload = {"model": "dall-e-3", "prompt": "a red circle"}
    v1_response = await async_client.post("/v1/images/generations/", json=payload)
    alias_response = await async_client.post("/backend-api/codex/images/generations/", json=payload)
    assert v1_response.status_code == 405
    assert alias_response.status_code == 405
    assert v1_response.json()["error"]["type"] == "invalid_request_error"
    assert alias_response.json() == v1_response.json()


@pytest.mark.asyncio
async def test_images_generations_rejects_transparent_jpeg(async_client):
    """Reject transparent JPEG requests with an output_format validation error."""
    response = await async_client.post(
        "/v1/images/generations",
        json={
            "model": "gpt-image-2",
            "prompt": "a red circle",
            "background": "transparent",
            "output_format": "jpeg",
        },
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["param"] == "output_format"


@pytest.mark.asyncio
async def test_images_generations_rejects_invalid_size_for_gpt_image_2(async_client):
    # 1023x1024 is rejected because 1023 is not a multiple of 16.
    response = await async_client.post(
        "/v1/images/generations",
        json={
            "model": "gpt-image-2",
            "prompt": "a red circle",
            "size": "1023x1024",
        },
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["param"] == "size"


@pytest.mark.asyncio
async def test_images_generations_legacy_size_rejected(async_client):
    response = await async_client.post(
        "/v1/images/generations",
        json={"model": "gpt-image-1", "prompt": "edit", "size": "2048x2048"},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["param"] == "size"


@pytest.mark.asyncio
async def test_images_generations_no_accounts_returns_5xx(async_client):
    response = await async_client.post(
        "/v1/images/generations",
        json={"model": "gpt-image-2", "prompt": "a red circle"},
    )
    assert response.status_code in (502, 503)
    body = response.json()
    assert body["error"]["type"] in {"server_error", "invalid_request_error"}


@pytest.mark.asyncio
async def test_images_generations_returns_envelope_on_success(async_client, monkeypatch, caplog):
    await _import_account(async_client, "acc_images_basic", "img-basic@example.com")

    captured: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, base_url, raise_for_status, kwargs
        captured["model"] = payload.model
        captured["tools"] = list(payload.tools)
        captured["instructions"] = payload.instructions
        captured["input"] = payload.input
        captured["account_id"] = account_id
        if payload.model in {"gpt-5.6-luna", "gpt-5.5"}:
            yield _sse(
                {
                    "type": "response.failed",
                    "response": {
                        "status": "failed",
                        "error": {
                            "type": "invalid_request_error",
                            "code": "model_not_found",
                            "message": "The model gpt-5.5 does not exist or you do not have access to it.",
                        },
                    },
                }
            )
            return
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_basic",
                    "status": "completed",
                    "result": "b64-image-bytes",
                    "revised_prompt": "a clean red circle",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_images_basic",
                    "object": "response",
                    "status": "completed",
                    "tool_usage": {"image_gen": {"input_tokens": 7, "output_tokens": 13}},
                },
            }
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    with caplog.at_level(logging.INFO, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/generations",
            json={
                "model": "gpt-image-2",
                "prompt": "tiny red circle on white",
                "n": 1,
                "size": "1024x1024",
                "quality": "low",
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert "created" in body
    assert body["data"] == [{"b64_json": "b64-image-bytes", "revised_prompt": "a clean red circle"}]
    assert body["usage"] == {"input_tokens": 7, "output_tokens": 13, "total_tokens": 20}

    # The host model is hidden from clients but appears in the upstream call.
    assert captured["model"] == "gpt-5.6-sol"
    tools = cast(list[Any], captured["tools"])
    image_tool = cast(dict[str, Any], tools[0])
    assert image_tool["type"] == "image_generation"
    assert image_tool["model"] == "gpt-image-2"
    assert image_tool["size"] == "1024x1024"
    assert image_tool["quality"] == "low"
    assert (
        "images_route_complete route=generations model=gpt-image-2 stream=false status=200 outcome=success"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_generations_streaming_emits_canonical_events(async_client, monkeypatch):
    await _import_account(async_client, "acc_images_stream", "img-stream@example.com")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        yield _sse({"type": "response.created", "response": {"id": "resp_x"}})
        yield _sse({"type": "response.in_progress"})
        yield _sse({"type": "response.image_generation_call.in_progress"})
        yield _sse(
            {
                "type": "response.image_generation_call.partial_image",
                "partial_image_b64": "PART_0",
                "partial_image_index": 0,
                "size": "1024x1024",
                "quality": "low",
                "background": "auto",
                "output_format": "png",
                "output_index": 1,
            }
        )
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_stream",
                    "status": "completed",
                    "result": "FINAL_B64",
                    "revised_prompt": "neat",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_x",
                    "tool_usage": {"image_gen": {"input_tokens": 1, "output_tokens": 2}},
                },
            }
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    async with async_client.stream(
        "POST",
        "/v1/images/generations",
        json={
            "model": "gpt-image-2",
            "prompt": "tiny red circle on white",
            "stream": True,
            "partial_images": 2,
            "size": "1024x1024",
            "quality": "low",
        },
    ) as resp:
        assert resp.status_code == 200
        body_lines = [line async for line in resp.aiter_lines()]

    payloads: list[dict[str, object]] = []
    last_done = False
    for line in body_lines:
        if not line:
            continue
        if line.strip() == "data: [DONE]":
            last_done = True
            continue
        if line.startswith("data: "):
            payloads.append(json.loads(line[len("data: ") :]))

    assert last_done is True
    types = [p["type"] for p in payloads]
    assert types == ["image_generation.partial_image", "image_generation.completed"]
    assert payloads[0]["b64_json"] == "PART_0"
    assert payloads[0]["partial_image_index"] == 0
    assert payloads[1]["b64_json"] == "FINAL_B64"
    assert payloads[1]["revised_prompt"] == "neat"


@pytest.mark.asyncio
async def test_images_generations_streaming_records_image_errors(async_client, monkeypatch, caplog):
    await _import_account(async_client, "acc_images_stream_error", "img-stream-error@example.com")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        yield _sse({"type": "response.created", "response": {"id": "resp_stream_error"}})
        yield _sse(
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {
                        "code": "content_policy_violation",
                        "message": "blocked",
                        "type": "invalid_request_error",
                    },
                },
            }
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    with caplog.at_level(logging.INFO, logger="app.modules.proxy.api"):
        async with async_client.stream(
            "POST",
            "/v1/images/generations",
            json={
                "model": "gpt-image-2",
                "prompt": "blocked",
                "stream": True,
                "size": "1024x1024",
                "quality": "low",
            },
        ) as resp:
            assert resp.status_code == 200
            body = await resp.aread()

    assert b"content_policy_violation" in body
    assert (
        "images_route_complete route=generations model=gpt-image-2 stream=true status=200 outcome=image_error"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_generations_streaming_records_post_prime_upstream_errors(async_client, monkeypatch, caplog):
    from app.core.clients.proxy import ProxyResponseError

    await _import_account(async_client, "acc_images_stream_late_error", "img-stream-late-error@example.com")

    async def fake_stream_responses(self, payload, headers, **kwargs):
        del self, payload, headers, kwargs
        yield _sse({"type": "response.created", "response": {"id": "resp_stream_late_error"}})
        raise ProxyResponseError(
            status_code=503,
            payload={"error": {"message": "late boom", "type": "server_error", "code": "upstream_error"}},
        )

    monkeypatch.setattr(proxy_module.ProxyService, "stream_responses", fake_stream_responses)

    with caplog.at_level(logging.INFO, logger="app.modules.proxy.api"):
        with pytest.raises(ProxyResponseError):
            async with async_client.stream(
                "POST",
                "/v1/images/generations",
                json={
                    "model": "gpt-image-2",
                    "prompt": "late failure",
                    "stream": True,
                    "size": "1024x1024",
                    "quality": "low",
                },
            ) as resp:
                assert resp.status_code == 200
                await resp.aread()

    assert (
        "images_route_complete route=generations model=gpt-image-2 stream=true status=200 outcome=upstream_error"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_generations_failed_image_returns_5xx(async_client, monkeypatch, caplog):
    await _import_account(async_client, "acc_images_failed", "img-failed@example.com")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        yield _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "image_generation_call",
                    "status": "failed",
                    "error": {
                        "code": "content_policy_violation",
                        "message": "blocked",
                        "type": "invalid_request_error",
                    },
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/generations",
            json={"model": "gpt-image-2", "prompt": "blocked"},
        )

    assert response.status_code in (400, 502)
    body = response.json()
    assert body["error"]["code"] in {"content_policy_violation", "image_generation_failed"}
    assert "images_route_complete route=generations model=gpt-image-2 stream=false" in caplog.text
    assert "outcome=image_error" in caplog.text


# ---------------------------------------------------------------------------
# /v1/images/edits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["multipart/form-data; boundary=never-read", "application/json"],
    ids=["multipart", "wrong-json-content-type"],
)
async def test_v1_images_edits_auth_rejection_does_not_read_body_and_records_once(
    async_client,
    caplog,
    content_type: str,
) -> None:
    await _enable_api_key_auth(async_client)
    stream = _NeverReadStream()

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            content=stream,
            headers={"content-type": content_type},
        )

    assert response.status_code == 401
    assert stream.iterated is False
    message = "images_route_complete route=edits model=unknown stream=false status=401 outcome=auth_error"
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_v1_images_edits_compressed_rejection_does_not_read_body_and_records_once(
    async_client,
    caplog,
) -> None:
    stream = _NeverReadStream()

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            content=stream,
            headers={
                "content-type": "multipart/form-data; boundary=never-read",
                "content-encoding": "gzip",
            },
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request_error"
    assert stream.iterated is False
    message = "images_route_complete route=edits model=unknown stream=false status=400 outcome=invalid_request"
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_v1_images_edits_missing_content_type_retains_openai_validation_and_records_once(
    async_client,
    caplog,
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post("/v1/images/edits", content=b"not multipart")

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request_error"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "prompt"
    message = "images_route_complete route=edits model=unknown stream=false status=400 outcome=invalid_request"
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_v1_images_edits_preserves_mixed_image_order_and_closes_spools_before_pipeline(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed_uploads: list[UploadFile] = []
    original_close = UploadFile.close
    captured: dict[str, object] = {}

    async def record_close(upload: UploadFile) -> None:
        await original_close(upload)
        closed_uploads.append(upload)

    async def fake_proxy_image_request(**kwargs: object) -> JSONResponse:
        assert len(closed_uploads) == 3
        assert all(upload.file.closed for upload in closed_uploads)
        captured.update(kwargs)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(UploadFile, "close", record_close)
    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fake_proxy_image_request)

    response = await async_client.post(
        "/v1/images/edits",
        files=[
            ("image[]", ("first.png", b"first", "image/png")),
            ("prompt", (None, "keep order")),
            ("image", ("second.webp", b"second", "image/webp")),
            ("mask", ("mask.png", b"mask", "image/png")),
        ],
    )

    assert response.status_code == 200
    assert captured["uploads"] == [(b"first", "image/png"), (b"second", "image/webp")]
    assert captured["mask"] == (b"mask", "image/png")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("files", "expected_param"),
    [
        (
            [("image", (f"{index}.png", b"x", "image/png")) for index in range(17)]
            + [("prompt", (None, "too many images"))],
            "image",
        ),
        (
            [
                ("image", ("image.png", b"x", "image/png")),
                ("mask", ("first-mask.png", b"x", "image/png")),
                ("mask", ("second-mask.png", b"x", "image/png")),
                ("prompt", (None, "too many masks")),
            ],
            "mask",
        ),
        (
            [
                ("image", ("image.png", b"x", "image/png")),
                ("attachment", ("unknown.bin", b"x", "application/octet-stream")),
                ("prompt", (None, "unknown file")),
            ],
            "attachment",
        ),
    ],
    ids=["combined-image-count", "mask-count", "unknown-file-field"],
)
async def test_v1_images_edits_rejects_invalid_file_shapes_before_pipeline(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
    files: list[tuple[str, tuple[str | None, bytes | str, str] | tuple[None, str]]],
    expected_param: str,
) -> None:
    async def fail_proxy_image_request(**_kwargs: object) -> JSONResponse:
        raise AssertionError("invalid file shape must not reach image pipeline")

    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fail_proxy_image_request)

    response = await async_client.post("/v1/images/edits", files=files)

    assert response.status_code == 400
    assert response.json()["error"]["param"] == expected_param


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image", "mask", "expected_param"),
    [
        (b"12345", None, "image"),
        (b"1234", b"123", "mask"),
    ],
    ids=["per-file", "aggregate"],
)
async def test_v1_images_edits_binary_limits_return_one_413_without_pipeline_work(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    image: bytes,
    mask: bytes | None,
    expected_param: str,
) -> None:
    monkeypatch.setattr(
        proxy_api_module,
        "IMAGE_EDITS_MULTIPART_POLICY",
        MultipartPolicy(
            max_body_bytes=4096,
            max_file_bytes=4,
            max_aggregate_file_bytes=6,
            max_files=17,
            max_fields=32,
            max_text_part_bytes=32,
        ),
    )

    async def fail_proxy_image_request(**_kwargs: object) -> JSONResponse:
        raise AssertionError("oversized upload must not reach image pipeline")

    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fail_proxy_image_request)
    files: list[tuple[str, tuple[str | None, bytes | str, str] | tuple[None, str]]] = [
        ("image", ("image.png", image, "image/png")),
        ("prompt", (None, "bounded")),
    ]
    if mask is not None:
        files.append(("mask", ("mask.png", mask, "image/png")))

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post("/v1/images/edits", files=files)

    assert response.status_code == 413
    body = response.json()
    assert body["error"]["code"] == "payload_too_large"
    assert body["error"]["param"] == expected_param
    message = "images_route_complete route=edits model=unknown stream=false status=413 outcome=invalid_request"
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_v1_images_edits_allows_exact_small_binary_policy_boundary(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        proxy_api_module,
        "IMAGE_EDITS_MULTIPART_POLICY",
        MultipartPolicy(
            max_body_bytes=4096,
            max_file_bytes=4,
            max_aggregate_file_bytes=6,
            max_files=17,
            max_fields=32,
            max_text_part_bytes=32,
        ),
    )
    captured: dict[str, object] = {}

    async def fake_proxy_image_request(**kwargs: object) -> JSONResponse:
        captured.update(kwargs)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fake_proxy_image_request)

    response = await async_client.post(
        "/v1/images/edits",
        files=[
            ("image", ("image.png", b"1234", "image/png")),
            ("mask", ("mask.png", b"12", "image/png")),
            ("prompt", (None, "bounded")),
        ],
    )

    assert response.status_code == 200
    assert captured["uploads"] == [(b"1234", "image/png")]
    assert captured["mask"] == (b"12", "image/png")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "prompt"),
    [
        (
            MultipartPolicy(
                max_body_bytes=64,
                max_file_bytes=16,
                max_aggregate_file_bytes=16,
                max_files=17,
                max_fields=32,
                max_text_part_bytes=32,
            ),
            "body",
        ),
        (
            MultipartPolicy(
                max_body_bytes=4096,
                max_file_bytes=16,
                max_aggregate_file_bytes=16,
                max_files=17,
                max_fields=32,
                max_text_part_bytes=4,
            ),
            "12345",
        ),
    ],
    ids=["body", "text-part"],
)
async def test_v1_images_edits_body_and_text_limits_reject_before_pipeline(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
    policy: MultipartPolicy,
    prompt: str,
) -> None:
    monkeypatch.setattr(proxy_api_module, "IMAGE_EDITS_MULTIPART_POLICY", policy)

    async def fail_proxy_image_request(**_kwargs: object) -> JSONResponse:
        raise AssertionError("oversized multipart input must not reach image pipeline")

    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fail_proxy_image_request)

    response = await async_client.post(
        "/v1/images/edits",
        files=[
            ("image", ("image.png", b"1234", "image/png")),
            ("prompt", (None, prompt)),
        ],
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image", "mask", "expected_param"),
    [(b"", None, "image"), (b"image", b"", "mask")],
    ids=["empty-image", "empty-mask"],
)
async def test_v1_images_edits_rejects_empty_binary_parts_before_pipeline(
    async_client,
    monkeypatch: pytest.MonkeyPatch,
    image: bytes,
    mask: bytes | None,
    expected_param: str,
) -> None:
    async def fail_proxy_image_request(**_kwargs: object) -> JSONResponse:
        raise AssertionError("empty multipart input must not reach image pipeline")

    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fail_proxy_image_request)
    files: list[tuple[str, tuple[str | None, bytes | str, str] | tuple[None, str]]] = [
        ("image", ("image.png", image, "image/png")),
        ("prompt", (None, "empty part")),
    ]
    if mask is not None:
        files.append(("mask", ("mask.png", mask, "image/png")))

    response = await async_client.post("/v1/images/edits", files=files)

    assert response.status_code == 400
    assert response.json()["error"]["param"] == expected_param


@pytest.mark.asyncio
async def test_v1_images_edits_malformed_multipart_records_one_invalid_request(
    async_client,
    caplog,
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            content=b"not multipart",
            headers={"content-type": "multipart/form-data; boundary=broken"},
        )

    assert response.status_code == 400
    message = "images_route_complete route=edits model=unknown stream=false status=400 outcome=invalid_request"
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_backend_codex_images_edits_requires_native_image_data_urls(async_client, caplog):
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/backend-api/codex/images/edits",
            json={"model": "gpt-image-2", "prompt": "make it green", "images": []},
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["param"] == "images"
    assert (
        "images_route_complete route=edits model=gpt-image-2 stream=false status=400 outcome=invalid_request"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_backend_codex_images_edits_alias_auth_rejection_records_route_observability(async_client, caplog):
    await _enable_api_key_auth(async_client)

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/backend-api/codex/images/edits",
            json={
                "model": "gpt-image-2",
                "prompt": "make it green",
                "images": [{"image_url": "data:image/png;base64,aGVsbG8="}],
            },
        )

    assert response.status_code == 401
    message = "images_route_complete route=edits model=gpt-image-2 stream=false status=401 outcome=auth_error"
    assert message in caplog.text
    assert caplog.text.count(message) == 1


@pytest.mark.asyncio
async def test_images_edits_trailing_slash_parity_between_v1_and_codex_alias(async_client):
    # Codex joins `base_url` + "images/edits" without a trailing slash, so
    # only the exact paths are handled. The trailing-slash variants fall
    # through to the SPA catch-all route and must fail identically (405 with
    # the OpenAI error envelope) on the canonical and alias surfaces.
    payload = {"model": "gpt-image-2", "prompt": "make it green", "images": []}
    v1_response = await async_client.post("/v1/images/edits/", json=payload)
    alias_response = await async_client.post("/backend-api/codex/images/edits/", json=payload)
    assert v1_response.status_code == 405
    assert alias_response.status_code == 405
    assert v1_response.json()["error"]["type"] == "invalid_request_error"
    assert alias_response.json() == v1_response.json()


@pytest.mark.asyncio
async def test_backend_codex_images_edits_invalid_utf8_returns_400(async_client, caplog):
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/backend-api/codex/images/edits",
            content=b"\xff",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["param"] == "prompt"
    assert (
        "images_route_complete route=edits model=unknown stream=false status=400 outcome=invalid_request" in caplog.text
    )


@pytest.mark.asyncio
async def test_images_edits_basic_round_trip(async_client, monkeypatch):
    await _import_account(async_client, "acc_images_edit", "img-edit@example.com")

    captured: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, base_url, raise_for_status, kwargs
        captured["model"] = payload.model
        captured["input"] = payload.input
        captured["tools"] = list(payload.tools)
        captured["account_id"] = account_id
        yield _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_edit",
                    "status": "completed",
                    "result": "EDITED_B64",
                    "revised_prompt": "edited",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "model": "gpt-image-1",
            "prompt": "make it green",
            "size": "1024x1024",
            "quality": "low",
        },
        files={
            "image": ("source.png", image_bytes, "image/png"),
        },
    )

    assert captured["model"] == "gpt-5.6-sol"
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"] == [{"b64_json": "EDITED_B64", "revised_prompt": "edited"}]

    # Verify the upstream payload contained the image as an input_image data
    # URL alongside the prompt text.
    input_value = cast(list[Any], captured["input"])
    assert input_value
    first_message = cast(dict[str, Any], input_value[0])
    content = cast(list[Any], first_message["content"])
    text_part = cast(dict[str, Any], content[0])
    assert text_part["type"] == "input_text"
    assert text_part["text"] == "make it green"
    image_parts: list[dict[str, Any]] = [
        cast(dict[str, Any], p) for p in content if isinstance(p, dict) and p.get("type") == "input_image"
    ]
    assert len(image_parts) == 1
    image_url_value = cast(str, image_parts[0]["image_url"])
    assert image_url_value.startswith("data:image/png;base64,")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["generations", "edits"])
@pytest.mark.parametrize("data", [[{"b64_json": "YWJj", "id": "img_1"}], [], [{"b64_json": ""}], [{}]])
async def test_native_codex_image_round_trip(async_client, monkeypatch, route, data):
    from functools import partial

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from app.core.clients.proxy import codex_control_request
    from app.db.models import RequestLog

    await _enable_api_key_auth(async_client)
    await _import_account(async_client, "acc_other", "other@example.com")
    owner = await _import_account(async_client, "acc_native", "native@example.com")
    key = (
        await async_client.post(
            "/api/api-keys/",
            json={
                "name": "native",
                "assignedAccountIds": [owner],
                "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1000000}],
            },
        )
    ).json()
    calls = []
    result = {
        "created": 123,
        "data": data,
        "usage": {"input_tokens": 9, "output_tokens": 22, "input_tokens_details": {"cached_tokens": 2}},
    }

    async def upstream(request):
        calls.append((request.path_qs, request.method, await request.json(), request.headers["ChatGPT-Account-Id"]))
        assert request.headers["Authorization"] == "Bearer access-token"
        return web.json_response(
            result,
            headers={"set-cookie": "private", "X-Codex-ImageGen-Request-Id": "req-image-42", "x-request-id": "other"},
        )

    health_updates = []
    original_error = proxy_module.ProxyService._handle_proxy_error

    async def check_settled(self, account, exc, **kwargs):
        async with SessionLocal() as db:
            limits = await ApiKeysRepository(db).get_limits_by_key(key["id"])
            health_updates.append(limits[0].current_value)
        await original_error(self, account, exc, **kwargs)

    monkeypatch.setattr(proxy_module.ProxyService, "_handle_proxy_error", check_settled)

    async def fresh(self, account, **kwargs):
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(
        proxy_api_module, "_resolve_image_host_model_for_api_key", lambda *args, **kw: pytest.fail("host lookup")
    )
    payload = {
        "prompt": "make it green",
        "model": "gpt-image-2",
        "quality": "auto",
        "size": "auto",
        "background": "opaque",
    }
    if route == "edits":
        payload["images"] = [{"image_url": "data:image/png;base64,YWJj"}]
    path = f"/backend-api/codex/images/{route}"
    app = web.Application()
    app.router.add_post(path, upstream)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            proxy_module,
            "core_codex_control_request",
            partial(codex_control_request, base_url=str(server.make_url("/backend-api"))),
        )
        response = await async_client.post(
            path, json={**payload, "user": "private-id"}, headers={"Authorization": f"Bearer {key['key']}"}
        )
    assert calls == [(path, "POST", payload, "acc_native")]
    if data and data[0].get("b64_json"):
        assert health_updates == []
        assert response.status_code == 200, response.text
        assert response.json() == result
    else:
        assert health_updates == [31]
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_response"
    assert response.headers["x-codex-imagegen-request-id"] == "req-image-42"
    assert response.headers["x-request-id"] != "other"
    assert "set-cookie" not in response.headers
    async with SessionLocal() as db:
        row = (await db.execute(select(RequestLog).where(RequestLog.model == "gpt-image-2"))).scalar_one()
        assert (row.input_tokens, row.output_tokens, row.cached_input_tokens) == (9, 22, 2)
        assert row.account_id == owner
        limits = await ApiKeysRepository(db).get_limits_by_key(key["id"])
        assert limits[0].current_value == 31


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502])
async def test_native_image_error_releases_once_without_responses(async_client, monkeypatch, status):
    from functools import partial
    from unittest.mock import AsyncMock

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from app.core.clients.proxy import codex_control_request

    await _import_account(async_client, "acc_error", "error@example.com")
    success = AsyncMock()
    monkeypatch.setattr(load_balancer_module.LoadBalancer, "record_success", success)
    calls = []
    reservation = object()

    async def reserve(*args, **kwargs):
        return reservation

    async def release(value):
        calls.append(value)

    async def upstream(request):
        calls.append(request.path)
        headers = {"X-Codex-Imagegen-Request-ID": "req-failed", "Set-Cookie": "private"}
        if status == 429:
            return web.json_response(
                {"error": {"code": "rate_limit_exceeded", "message": "busy", "type": "rate_limit_error"}},
                status=429,
                headers=headers,
            )
        return web.json_response({}, headers=headers)

    async def fresh(self, account, **kwargs):
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", reserve)
    monkeypatch.setattr(proxy_api_module, "_release_reservation", release)
    path = "/backend-api/codex/images/generations"
    app = web.Application()
    app.router.add_post(path, upstream)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            proxy_module,
            "core_codex_control_request",
            partial(codex_control_request, base_url=str(server.make_url("/backend-api"))),
        )
        response = await async_client.post(path, json={"prompt": "circle"})
    assert response.status_code == status
    assert response.headers["x-codex-imagegen-request-id"] == "req-failed"
    assert "set-cookie" not in response.headers
    success.assert_not_awaited()
    assert calls == [path, reservation]


@pytest.mark.asyncio
async def test_images_edits_passes_outer_started_at_after_file_reads(async_client, monkeypatch):
    captured: dict[str, Any] = {}

    async def fake_proxy_image_request(**kwargs):
        captured.update(kwargs)
        return JSONResponse({"ok": True})

    monkeypatch.setattr(proxy_api_module.time, "perf_counter", lambda: 123.456)
    monkeypatch.setattr(proxy_api_module, "_proxy_image_request", fake_proxy_image_request)

    image_bytes = b"\x89PNG\r\n\x1a\n"
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "model": "gpt-image-2",
            "prompt": "hi",
        },
        files={"image": ("source.png", image_bytes, "image/png")},
    )

    assert response.status_code == 200
    assert captured["started_at"] == 123.456
    assert captured["uploads"] == [(image_bytes, "image/png")]


@pytest.mark.asyncio
async def test_images_edits_input_fidelity_rejected_on_gpt_image_2(async_client):
    image_bytes = b"\x89PNG\r\n\x1a\n"
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "model": "gpt-image-2",
            "prompt": "hi",
            "input_fidelity": "high",
        },
        files={"image": ("source.png", image_bytes, "image/png")},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["param"] == "input_fidelity"


@pytest.mark.asyncio
async def test_images_edits_unsupported_model(async_client, caplog):
    image_bytes = b"\x89PNG\r\n\x1a\n"
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            data={
                "model": "bad-model-for-observability-cardinality",
                "prompt": "hi",
            },
            files={"image": ("source.png", image_bytes, "image/png")},
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert (
        "images_route_complete route=edits model=invalid stream=false status=400 outcome=invalid_request" in caplog.text
    )


@pytest.mark.asyncio
async def test_images_edits_missing_image_records_route_observability(async_client, caplog):
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            files=[
                ("model", (None, "gpt-image-2")),
                ("prompt", (None, "hi")),
            ],
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["param"] == "image"
    assert (
        "images_route_complete route=edits model=gpt-image-2 stream=false status=400 outcome=invalid_request"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_edits_validation_error_records_supplied_model(async_client, caplog):
    image_bytes = b"\x89PNG\r\n\x1a\n"
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            data={"model": "gpt-image-2"},
            files={"image": ("source.png", image_bytes, "image/png")},
        )

    assert response.status_code == 400
    assert (
        "images_route_complete route=edits model=gpt-image-2 stream=false status=400 outcome=invalid_request"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_images_edits_quota_rejection_records_route_observability(async_client, monkeypatch, caplog):
    def unexpected_encoding(*args, **kwargs):
        pytest.fail("quota rejection must precede base64 encoding")

    monkeypatch.setattr(proxy_api_module.images_service_module, "image_data_url", unexpected_encoding)

    async def reject_request_limits(*args, **kwargs):
        del args, kwargs
        raise ProxyRateLimitError("API key quota exceeded")

    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", reject_request_limits)

    image_bytes = b"\x89PNG\r\n\x1a\n"
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        response = await async_client.post(
            "/v1/images/edits",
            data={
                "model": "gpt-image-2",
                "prompt": "hi",
            },
            files={"image": ("source.png", image_bytes, "image/png")},
        )

    assert response.status_code == 429
    assert (
        "images_route_complete route=edits model=gpt-image-2 stream=false status=429 outcome=rate_limited"
        in caplog.text
    )


# ---------------------------------------------------------------------------
# /v1/images/variations is explicitly not supported.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_images_variations_returns_404(async_client):
    response = await async_client.post(
        "/v1/images/variations",
        json={"model": "gpt-image-2", "prompt": "no"},
    )
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found_error"


# ---------------------------------------------------------------------------
# Defaults, n>1 rejection, and stream priming.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_images_generations_falls_back_to_default_model_when_omitted(async_client, monkeypatch):
    """Omitting ``model`` should fall back to ``DEFAULT_PUBLIC_IMAGE_MODEL``."""
    await _import_account(async_client, "acc_images_default", "img-default@example.com")

    captured: dict[str, Any] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        captured["tools"] = list(payload.tools)
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_default",
                    "status": "completed",
                    "result": "AAAA",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_default"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    response = await async_client.post(
        "/v1/images/generations",
        json={"prompt": "no model given", "size": "1024x1024", "quality": "low"},
    )
    assert response.status_code == 200, response.text
    image_tool = cast(dict[str, Any], cast(list[Any], captured["tools"])[0])
    # Default falls back to DEFAULT_PUBLIC_IMAGE_MODEL = "gpt-image-2".
    assert image_tool["model"] == "gpt-image-2"


@pytest.mark.asyncio
async def test_images_generations_rejects_n_greater_than_one(async_client):
    response = await async_client.post(
        "/v1/images/generations",
        json={"model": "gpt-image-2", "prompt": "x", "n": 2},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["param"] == "n"
    assert body["error"]["code"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_images_generations_propagates_upstream_error_before_first_chunk(async_client, monkeypatch):
    """When the upstream stream raises before any chunk is emitted, we
    surface a structured OpenAI error envelope instead of a broken SSE
    body. This guards against the prime-before-StreamingResponse path in
    the route handler.
    """
    from app.core.clients.proxy import ProxyResponseError

    await _import_account(async_client, "acc_images_prime", "img-prime@example.com")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        if False:  # pragma: no cover - generator marker only
            yield ""
        raise ProxyResponseError(
            status_code=503,
            payload={"error": {"message": "boom", "type": "server_error", "code": "upstream_error"}},
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    response = await async_client.post(
        "/v1/images/generations",
        json={"model": "gpt-image-2", "prompt": "x", "size": "1024x1024", "quality": "low"},
    )
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "upstream_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["generations", "edits"])
async def test_image_routes_cancel_before_first_upstream_frame_release_reservation(
    async_client,
    monkeypatch,
    route,
):
    await _enable_api_key_auth(async_client)
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"images-{route}-cancel-before-first-frame",
            "limits": [
                {
                    "limitType": "total_tokens",
                    "limitWindow": "weekly",
                    "maxValue": 1_000_000,
                },
            ],
        },
    )
    assert created.status_code == 200, created.text
    key_payload = created.json()
    api_key = key_payload["key"]
    api_key_id = key_payload["id"]

    await _import_account(
        async_client,
        f"acc_images_{route}_cancel_prime",
        f"img-{route}-cancel-prime@example.com",
    )

    upstream_entered = asyncio.Event()
    upstream_closed = asyncio.Event()

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        upstream_entered.set()
        try:
            if False:  # pragma: no cover - generator marker only
                yield ""
            await asyncio.Event().wait()
        finally:
            upstream_closed.set()

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    from app.modules.api_keys.service import ApiKeysService

    release_calls: list[str] = []
    release_started = asyncio.Event()
    release_allowed = asyncio.Event()
    release_completed = asyncio.Event()
    original_release = ApiKeysService.release_usage_reservation

    async def tracked_release(self, reservation_id):
        release_calls.append(reservation_id)
        release_started.set()
        await release_allowed.wait()
        await original_release(self, reservation_id)
        release_completed.set()

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(ApiKeysService, "release_usage_reservation", tracked_release)

    headers = {"Authorization": f"Bearer {api_key}"}
    if route == "generations":
        request = async_client.post(
            "/v1/images/generations",
            headers=headers,
            json={
                "model": "gpt-image-2",
                "prompt": "cancel before first frame",
                "size": "1024x1024",
                "quality": "low",
            },
        )
    else:
        request = async_client.post(
            "/v1/images/edits",
            headers=headers,
            data={
                "model": "gpt-image-2",
                "prompt": "cancel before first frame",
                "size": "1024x1024",
                "quality": "low",
            },
            files={
                "image": (
                    "source.png",
                    b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
                    "image/png",
                ),
            },
        )

    request_task = asyncio.create_task(request)
    await asyncio.wait_for(upstream_entered.wait(), timeout=1.0)
    request_task.cancel()

    await asyncio.wait_for(release_started.wait(), timeout=1.0)
    assert upstream_closed.is_set()
    assert not request_task.done()

    request_task.cancel()
    await asyncio.sleep(0)
    assert not request_task.done()

    release_allowed.set()
    with pytest.raises(asyncio.CancelledError):
        await request_task
    assert release_completed.is_set()

    async with SessionLocal() as session:
        reservations = (
            (
                await session.execute(
                    select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == api_key_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(reservations) == 1
        reservation = reservations[0]
        assert release_calls == [reservation.id]
        assert reservation.status == "released"

        limits = await ApiKeysRepository(session).get_limits_by_key(api_key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_log"),
    [
        ("close", "Failed to close Images upstream stream after first-frame termination"),
        ("release", "Failed to run Images first-frame termination cleanup"),
    ],
)
async def test_prime_upstream_stream_cleanup_failure_preserves_original_cancellation(
    caplog,
    failure,
    expected_log,
):
    cancellation = asyncio.CancelledError("upstream cancelled")
    close_calls = 0
    release_calls = 0

    class _CancelledIterator:
        def __aiter__(self) -> _CancelledIterator:
            return self

        async def __anext__(self) -> str:
            raise cancellation

        async def aclose(self) -> None:
            nonlocal close_calls
            close_calls += 1
            if failure == "close":
                raise RuntimeError("simulated close failure")

    async def on_error() -> None:
        nonlocal release_calls
        release_calls += 1
        if failure == "release":
            raise RuntimeError("simulated release failure")

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/images/generations",
            "headers": [],
        }
    )
    iterator = _CancelledIterator()

    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.api"):
        with pytest.raises(asyncio.CancelledError) as exc_info:
            await proxy_api_module._prime_upstream_stream(
                request,
                iterator,
                {},
                on_error=on_error,
            )

    assert exc_info.value is cancellation
    assert close_calls == 1
    assert release_calls == 1
    assert expected_log in caplog.text


@pytest.mark.asyncio
async def test_images_edits_falls_back_to_default_model_when_omitted(async_client, monkeypatch):
    """Omitting ``model`` on multipart edits should fall back to
    ``DEFAULT_PUBLIC_IMAGE_MODEL`` instead of being rejected by the
    FastAPI form parser with a 422.
    """
    await _import_account(async_client, "acc_images_edit_default", "img-edit-default@example.com")

    captured: dict[str, Any] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        captured["tools"] = list(payload.tools)
        yield _sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_edit_default",
                    "status": "completed",
                    "result": "DEFAULT_EDITED_B64",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_edit_default"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "prompt": "no model on edits",
            "size": "1024x1024",
            "quality": "low",
        },
        files={"image": ("source.png", image_bytes, "image/png")},
    )
    assert response.status_code == 200, response.text
    image_tool = cast(dict[str, Any], cast(list[Any], captured["tools"])[0])
    assert image_tool["model"] == "gpt-image-2"


@pytest.mark.asyncio
async def test_images_edits_invalid_n_returns_openai_error(async_client):
    """A bad ``n`` form value must come back as an OpenAI-shaped 400, not
    a FastAPI 422 with the framework's default error envelope.
    """
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "model": "gpt-image-2",
            "prompt": "x",
            "n": "abc",  # not a valid integer
        },
        files={"image": ("source.png", image_bytes, "image/png")},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_images_edits_invalid_stream_returns_openai_error(async_client):
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "model": "gpt-image-2",
            "prompt": "x",
            "stream": "yesplz",  # not a valid bool
        },
        files={"image": ("source.png", image_bytes, "image/png")},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_images_generations_maps_content_policy_to_400(async_client, monkeypatch):
    """An upstream content policy violation must surface as HTTP 400, not
    the previous hard-coded 502, so clients get the canonical OpenAI
    status for client-originated failures.
    """
    await _import_account(async_client, "acc_images_cp", "img-cp@example.com")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_cp",
                    "status": "failed",
                    "error": {
                        "code": "content_policy_violation",
                        "message": "policy violation",
                        "type": "invalid_request_error",
                    },
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_cp"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    response = await async_client.post(
        "/v1/images/generations",
        json={"model": "gpt-image-2", "prompt": "x", "size": "1024x1024", "quality": "low"},
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "content_policy_violation"


@pytest.mark.asyncio
async def test_images_generations_rejects_input_fidelity(async_client):
    """``input_fidelity`` is an edit-only parameter; generations requests
    must reject it deterministically at the API boundary instead of
    silently dropping it via ``extra=ignore``.
    """
    response = await async_client.post(
        "/v1/images/generations",
        json={
            "model": "gpt-image-1.5",
            "prompt": "x",
            "size": "1024x1024",
            "input_fidelity": "high",
        },
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["param"] == "input_fidelity"
    assert body["error"]["type"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_images_edits_accepts_image_brackets_form_key(async_client, monkeypatch):
    """OpenAI SDKs/HTTP clients commonly send multiple files under
    ``image[]`` instead of ``image``. Both keys must work for drop-in
    compatibility.
    """
    await _import_account(async_client, "acc_images_brackets", "img-brackets@example.com")

    captured: dict[str, Any] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        captured["input"] = payload.input
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_brackets",
                    "status": "completed",
                    "result": "B64_BRACKETS",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_brackets"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    image_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    response = await async_client.post(
        "/v1/images/edits",
        data={
            "model": "gpt-image-2",
            "prompt": "image[] form key test",
        },
        files={
            "image[]": ("source.png", image_bytes, "image/png"),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # ``exclude_none=True`` drops missing revised_prompt from the public envelope.
    assert body["data"] == [{"b64_json": "B64_BRACKETS"}]
    # Confirm the file was actually picked up and forwarded to upstream.
    input_value = cast(list[Any], captured["input"])
    first_message = cast(dict[str, Any], input_value[0])
    content = cast(list[Any], first_message["content"])
    image_parts = [cast(dict[str, Any], p) for p in content if isinstance(p, dict) and p.get("type") == "input_image"]
    assert len(image_parts) == 1


@pytest.mark.asyncio
async def test_images_generations_finalize_failure_tracks_release_recovery(
    async_client,
    monkeypatch,
):
    """A successful image keeps tracked ownership after finalization fails."""
    await _enable_api_key_auth(async_client)
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "images-finalize-release-recovery",
            "limits": [
                {
                    "limitType": "total_tokens",
                    "limitWindow": "weekly",
                    "maxValue": 1_000_000,
                },
            ],
        },
    )
    assert created.status_code == 200, created.text
    key_payload = created.json()
    api_key = key_payload["key"]
    api_key_id = key_payload["id"]

    await _import_account(async_client, "acc_images_finalize_fail", "img-fin-fail@example.com")

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_finfail",
                    "status": "completed",
                    "result": "B64_FINFAIL",
                },
            }
        )
        yield _sse(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_finfail",
                    "tool_usage": {"image_gen": {"input_tokens": 4, "output_tokens": 5}},
                },
            }
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    # Patch finalize to blow up so we can confirm the route still 200s.
    from app.modules.api_keys.service import ApiKeysService

    release_completed = asyncio.Event()
    original_release = ApiKeysService.release_usage_reservation

    async def fake_finalize(self, *args, **kwargs):
        del self, args, kwargs
        raise RuntimeError("simulated DB failure during finalize")

    async def tracked_release(self, reservation_id):
        await original_release(self, reservation_id)
        release_completed.set()

    monkeypatch.setattr(ApiKeysService, "finalize_usage_reservation", fake_finalize)
    monkeypatch.setattr(ApiKeysService, "release_usage_reservation", tracked_release)

    response = await async_client.post(
        "/v1/images/generations",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gpt-image-2",
            "prompt": "x",
            "size": "1024x1024",
            "quality": "low",
        },
    )
    # Even though finalize raised, the client still sees a 200 with the image.
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"] == [{"b64_json": "B64_FINFAIL"}]
    await asyncio.wait_for(release_completed.wait(), timeout=1.0)

    async with SessionLocal() as session:
        reservations = (
            (
                await session.execute(
                    select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == api_key_id)
                )
            )
            .scalars()
            .all()
        )
        assert [reservation.status for reservation in reservations] == ["released"]

        limits = await ApiKeysRepository(session).get_limits_by_key(api_key_id)
        assert len(limits) == 1
        assert limits[0].current_value == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "stream"),
    [
        ("generations", False),
        ("generations", True),
        ("edits", False),
        ("edits", True),
    ],
)
async def test_image_routes_handoff_captured_usage_exactly_once(
    async_client,
    monkeypatch,
    route,
    stream,
):
    await _enable_api_key_auth(async_client)
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"images-{route}-{'stream' if stream else 'json'}-handoff",
            "limits": [
                {
                    "limitType": "total_tokens",
                    "limitWindow": "weekly",
                    "maxValue": 1_000_000,
                },
            ],
        },
    )
    assert created.status_code == 200, created.text
    api_key = created.json()["key"]

    await _import_account(
        async_client,
        f"acc_images_{route}_{stream}",
        f"img-{route}-{stream}@example.com",
    )

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": f"ig_{route}_{stream}",
                    "status": "completed",
                    "result": "B64_HANDOFF",
                },
            }
        )
        yield _sse(
            {
                "type": "response.completed",
                "response": {
                    "id": f"resp_{route}_{stream}",
                    "tool_usage": {
                        "image_gen": {
                            "input_tokens": 3,
                            "output_tokens": 4,
                        }
                    },
                },
            }
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    internal_reservations: list[object] = []
    original_stream_responses = proxy_module.ProxyService.stream_responses

    async def tracked_stream_responses(self, *args, **kwargs):
        internal_reservations.append(kwargs.get("api_key_reservation"))
        async for chunk in original_stream_responses(self, *args, **kwargs):
            yield chunk

    handoffs: list[dict[str, object]] = []
    original_settle_image = proxy_module.ProxyService.settle_image_api_key_usage

    async def tracked_settle_image(
        self,
        api_key_arg,
        reservation_arg,
        **kwargs,
    ):
        handoffs.append(
            {
                "api_key": api_key_arg,
                "reservation": reservation_arg,
                **kwargs,
            }
        )
        return await original_settle_image(
            self,
            api_key_arg,
            reservation_arg,
            **kwargs,
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "stream_responses", tracked_stream_responses)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "settle_image_api_key_usage",
        tracked_settle_image,
    )

    headers = {"Authorization": f"Bearer {api_key}"}
    if route == "generations":
        response = await async_client.post(
            "/v1/images/generations",
            headers=headers,
            json={
                "model": "gpt-image-2",
                "prompt": "handoff",
                "stream": stream,
                "size": "1024x1024",
                "quality": "low",
            },
        )
    else:
        response = await async_client.post(
            "/v1/images/edits",
            headers=headers,
            data={
                "model": "gpt-image-2",
                "prompt": "handoff",
                "stream": str(stream).lower(),
                "size": "1024x1024",
                "quality": "low",
            },
            files={
                "image": (
                    "source.png",
                    b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
                    "image/png",
                ),
            },
        )

    assert response.status_code == 200, response.text
    assert internal_reservations == [None]
    assert len(handoffs) == 1
    handoff = handoffs[0]
    assert handoff["api_key"] is not None
    assert handoff["reservation"] is not None
    assert handoff["model"] == "gpt-image-2"
    assert handoff["input_tokens"] == 3
    assert handoff["output_tokens"] == 4
    assert handoff["cached_input_tokens"] is None


@pytest.fixture
def transparent_upstream(monkeypatch):
    """Capture forwarded image requests and return deterministic upstream image bytes."""
    captured: list[Any] = []

    async def native(path, *, payload, **kwargs):
        captured.append(json.loads(payload))
        return proxy_api_module.CodexControlResponse(
            200,
            json.dumps(
                {"created": 1, "data": [{"b64_json": base64.b64encode(b"unaltered-upstream-image-bytes").decode()}]}
            ).encode(),
            {},
        )

    monkeypatch.setattr(proxy_module, "core_codex_control_request", native)

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        """Emit completed image events carrying the requested settings and fixed bytes."""
        del headers, access_token, account_id, kwargs
        captured.append(payload)
        tool = cast(dict[str, Any], payload.tools[0])
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_transparent",
                    "status": "completed",
                    "result": base64.b64encode(b"unaltered-upstream-image-bytes").decode(),
                    "size": tool["size"],
                    "quality": tool["quality"],
                    "background": tool["background"],
                    "output_format": tool["output_format"],
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_transparent"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        """Keep the fixture account usable without a network token refresh."""
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    return captured


def assert_transparency_forwarding(
    payload,
    *,
    route: str,
    stream: bool,
    output_format: str,
    background: str,
    is_edit: bool,
) -> None:
    """Verify image settings and edit input reach the expected upstream transport."""
    expect_native = route.startswith("/backend-api") and not stream
    assert isinstance(payload, dict) is expect_native
    tool = payload if expect_native else cast(dict[str, Any], payload.tools[0])
    assert tool["model"] == "gpt-image-2"
    assert tool["quality"] == "high"
    assert tool["size"] == "1536x1024"
    assert tool["background"] == background
    assert tool["output_format"] == output_format
    assert "input_fidelity" not in tool
    if is_edit and expect_native:
        assert payload["images"][0]["image_url"] == "data:image/png;base64,aW5wdXQtaW1hZ2U="
    elif is_edit:
        assert tool["action"] == "edit"
        content = cast(list[dict[str, Any]], payload.input[0]["content"])
        assert content[1]["image_url"] == "data:image/png;base64,aW5wdXQtaW1hZ2U="


def assert_unaltered_image_response(response, *, stream: bool, is_edit: bool, output_format: str, background: str):
    """Verify JSON and SSE responses preserve upstream image bytes and metadata."""
    assert response.status_code == 200, response.text
    if stream:
        event_type = "image_edit.completed" if is_edit else "image_generation.completed"
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        completed = [event for event in events if event.get("type") == event_type]
        assert len(completed) == 1
        assert completed[0]["background"] == background
        assert completed[0]["output_format"] == output_format
        assert completed[0]["quality"] == "high"
        assert completed[0]["size"] == "1536x1024"
        result = completed[0]["b64_json"]
    else:
        result = response.json()["data"][0]["b64_json"]
    assert base64.b64decode(result) == b"unaltered-upstream-image-bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/images/generations", "/backend-api/codex/images/generations"])
@pytest.mark.parametrize("output_format", ["png", "webp"])
@pytest.mark.parametrize("background", ["transparent", "opaque"])
@pytest.mark.parametrize("stream", [False, True])
async def test_images_background_settings_round_trip(
    async_client, transparent_upstream, route, output_format, background, stream
):
    """Preserve transparent and opaque generation settings across both route families."""
    await _import_account(async_client, "acc_transparency", "transparency@example.com")
    response = await async_client.post(
        route,
        json={
            "model": "gpt-image-2",
            "prompt": "silver ring",
            "background": background,
            "output_format": output_format,
            "quality": "high",
            "size": "1536x1024",
            "stream": stream,
        },
    )
    assert_unaltered_image_response(
        response, stream=stream, is_edit=False, output_format=output_format, background=background
    )
    assert len(transparent_upstream) == 1
    assert_transparency_forwarding(
        transparent_upstream[0],
        route=route,
        stream=stream,
        output_format=output_format,
        background=background,
        is_edit=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/images/edits", "/backend-api/codex/images/edits"])
@pytest.mark.parametrize("output_format", ["png", "webp"])
@pytest.mark.parametrize("stream", [False, True])
async def test_images_transparent_edits_round_trip(async_client, transparent_upstream, route, output_format, stream):
    """Preserve transparent PNG and WebP edits through multipart and native JSON routes."""
    await _import_account(async_client, "acc_transparency_edit", "transparency-edit@example.com")
    fields = {
        "model": "gpt-image-2",
        "prompt": "engrave the silver ring, preserve transparency",
        "background": "transparent",
        "output_format": output_format,
        "quality": "high",
        "size": "1536x1024",
        "stream": stream,
    }
    if route.startswith("/backend-api"):
        response = await async_client.post(
            route, json={**fields, "images": [{"image_url": "data:image/png;base64,aW5wdXQtaW1hZ2U="}]}
        )
    else:
        response = await async_client.post(
            route,
            data={**fields, "stream": str(stream).lower()},
            files={"image": ("source.png", b"input-image", "image/png")},
        )
    assert_unaltered_image_response(
        response, stream=stream, is_edit=True, output_format=output_format, background="transparent"
    )
    assert len(transparent_upstream) == 1
    assert_transparency_forwarding(
        transparent_upstream[0],
        route=route,
        stream=stream,
        output_format=output_format,
        background="transparent",
        is_edit=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route",
    [
        "/v1/images/generations",
        "/backend-api/codex/images/generations",
        "/v1/images/edits",
        "/backend-api/codex/images/edits",
    ],
)
async def test_transparent_jpeg_never_reaches_upstream(async_client, transparent_upstream, route):
    """Reject unsupported transparent JPEG output before any upstream image request."""
    await _import_account(async_client, "acc_jpeg", "jpeg@example.com")
    fields = {"model": "gpt-image-2", "prompt": "ring", "background": "transparent", "output_format": "jpeg"}
    if route == "/v1/images/edits":
        response = await async_client.post(route, data=fields, files={"image": ("ring.png", b"input", "image/png")})
    elif route.endswith("/edits"):
        response = await async_client.post(
            route, json={**fields, "images": [{"image_url": "data:image/png;base64,aW5wdXQ="}]}
        )
    else:
        response = await async_client.post(route, json=fields)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert response.json()["error"]["param"] == "output_format"
    assert transparent_upstream == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/images/generations", "/backend-api/codex/images/generations"])
@pytest.mark.parametrize("stream", [False, True])
async def test_transparent_images_propagate_upstream_rejection(async_client, monkeypatch, route, stream):
    """Preserve upstream transparency errors for JSON and streaming generation requests."""
    from app.core.clients.proxy import ProxyResponseError

    await _import_account(async_client, "acc_transparency_error", "transparency-error@example.com")
    calls = []

    async def native(path, *, payload, **kwargs):
        await anext(fake_stream(json.loads(payload), {}, None, None))

    monkeypatch.setattr(proxy_module, "core_codex_control_request", native)

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        """Raise a deterministic upstream error before returning any image events."""
        del headers, access_token, account_id, kwargs
        calls.append(payload)
        if False:  # pragma: no cover - generator marker
            yield ""
        raise ProxyResponseError(
            status_code=400,
            payload={
                "error": {
                    "message": "Transparent background unavailable on this upstream route",
                    "type": "invalid_request_error",
                    "code": "unsupported_background",
                    "param": "background",
                }
            },
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        """Isolate upstream error handling from account token refreshes."""
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    response = await async_client.post(
        route,
        json={
            "model": "gpt-image-2",
            "prompt": "ring",
            "background": "transparent",
            "output_format": "png",
            "stream": stream,
        },
    )
    assert response.status_code == 400
    assert response.json()["error"] == {
        "message": "Transparent background unavailable on this upstream route",
        "type": "invalid_request_error",
        "code": "unsupported_background",
        "param": "background",
    }
    assert len(calls) == 1
    expect_native = route.startswith("/backend-api") and not stream
    assert isinstance(calls[0], dict) is expect_native
    tool = calls[0] if expect_native else calls[0].tools[0]
    assert tool["model"] == "gpt-image-2"
    assert tool["background"] == "transparent"


@pytest.mark.asyncio
async def test_v1_images_edits_invalid_scalar_skips_base64_encoding(async_client, monkeypatch):
    """Invalid scalar fields reject cleanly before encoding multipart upload buffers."""
    from app.modules.proxy import images_service as images_service_module

    encode_calls: list[tuple[bytes, str | None]] = []

    def spy_image_data_url(data: bytes, content_type: str | None) -> str:
        encode_calls.append((data, content_type))
        return f"data:{content_type or 'image/png'};base64,{base64.b64encode(data).decode()}"

    monkeypatch.setattr(images_service_module, "image_data_url", spy_image_data_url)
    response = await async_client.post(
        "/v1/images/edits",
        data={"model": "gpt-image-2", "prompt": "ring", "quality": "invalid"},
        files={
            "image": ("source.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png"),
            "mask": ("mask.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png"),
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert encode_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/images/generations", "/v1/images/edits"])
async def test_images_routes_select_host_compatible_with_api_key_account_scope(
    async_client,
    monkeypatch,
    route,
):
    """Scoped keys must skip pro-only Sol and select 5.5 when scoped to a plus account."""
    from app.core.openai.model_registry import UpstreamModel, get_model_registry

    await _enable_api_key_auth(async_client)
    await _import_account(async_client, "acc_img_scope_pro", "img-scope-pro@example.com", plan_type="pro")
    plus_db_id = await _import_account(
        async_client, "acc_img_scope_plus", "img-scope-plus@example.com", plan_type="plus"
    )

    scoped_key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"scoped-plus-{route}",
            "assignedAccountIds": [plus_db_id],
        },
    )
    assert scoped_key_resp.status_code == 200, scoped_key_resp.text
    scoped_key = scoped_key_resp.json()["key"]

    unrestricted_key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"unrestricted-{route}",
        },
    )
    assert unrestricted_key_resp.status_code == 200, unrestricted_key_resp.text
    unrestricted_key = unrestricted_key_resp.json()["key"]

    def _host_model(slug: str, plans: frozenset[str]) -> UpstreamModel:
        return UpstreamModel(
            slug=slug,
            display_name=slug,
            description=slug,
            context_window=272_000,
            input_modalities=("text", "image"),
            supported_reasoning_levels=(),
            default_reasoning_level=None,
            supports_reasoning_summaries=False,
            support_verbosity=False,
            default_verbosity=None,
            prefer_websockets=False,
            supports_parallel_tool_calls=True,
            supported_in_api=True,
            minimal_client_version=None,
            priority=0,
            available_in_plans=plans,
        )

    captured: list[tuple[str, str]] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        captured.append((payload.model, account_id))
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_scoped",
                    "status": "completed",
                    "result": "SCOPED_B64",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_scoped"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    registry = get_model_registry()
    sol_model = _host_model("gpt-5.6-sol", frozenset({"pro"}))
    m55_model = _host_model("gpt-5.5", frozenset({"plus", "pro"}))
    await registry.update(
        {
            "pro": [sol_model, m55_model],
            "plus": [m55_model],
        }
    )
    try:

        async def _post(api_key: str):
            headers = {"Authorization": f"Bearer {api_key}"}
            if route == "/v1/images/generations":
                return await async_client.post(
                    route,
                    headers=headers,
                    json={"model": "gpt-image-2", "prompt": "circle", "size": "1024x1024", "quality": "low"},
                )
            return await async_client.post(
                route,
                headers=headers,
                data={"model": "gpt-image-2", "prompt": "circle", "size": "1024x1024", "quality": "low"},
                files={"image": ("source.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png")},
            )

        scoped_resp = await _post(scoped_key)
        assert scoped_resp.status_code == 200, scoped_resp.text
        unrestricted_resp = await _post(unrestricted_key)
        assert unrestricted_resp.status_code == 200, unrestricted_resp.text
    finally:
        await registry.clear()

    assert captured == [
        ("gpt-5.5", "acc_img_scope_plus"),
        ("gpt-5.6-sol", "acc_img_scope_pro"),
    ]


@pytest.mark.asyncio
async def test_images_scoped_key_ignores_paused_pro_account_when_selecting_host(async_client, monkeypatch):
    """A paused pro account in scope must not force Sol over an active plus account on 5.5."""
    from app.core.openai.model_registry import UpstreamModel, get_model_registry

    await _enable_api_key_auth(async_client)
    paused_pro_db_id = await _import_account(
        async_client, "acc_img_paused_pro", "img-paused-pro@example.com", plan_type="pro"
    )
    active_plus_db_id = await _import_account(
        async_client, "acc_img_active_plus", "img-active-plus@example.com", plan_type="plus"
    )

    pause_resp = await async_client.post(f"/api/accounts/{paused_pro_db_id}/pause")
    assert pause_resp.status_code == 200, pause_resp.text

    scoped_key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "scoped-paused-pro-plus",
            "assignedAccountIds": [paused_pro_db_id, active_plus_db_id],
        },
    )
    assert scoped_key_resp.status_code == 200, scoped_key_resp.text
    scoped_key = scoped_key_resp.json()["key"]

    captured: list[tuple[str, str]] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        captured.append((payload.model, account_id))
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_paused_scope",
                    "status": "completed",
                    "result": "PAUSED_SCOPE_B64",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_paused_scope"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    registry = get_model_registry()
    sol_model = UpstreamModel(
        slug="gpt-5.6-sol",
        display_name="gpt-5.6-sol",
        description="gpt-5.6-sol",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"pro"}),
    )
    m55_model = UpstreamModel(
        slug="gpt-5.5",
        display_name="gpt-5.5",
        description="gpt-5.5",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
    )
    await registry.update({"pro": [sol_model, m55_model], "plus": [m55_model]})
    try:
        resp = await async_client.post(
            "/v1/images/generations",
            headers={"Authorization": f"Bearer {scoped_key}"},
            json={"model": "gpt-image-2", "prompt": "circle", "size": "1024x1024", "quality": "low"},
        )
        assert resp.status_code == 200, resp.text
    finally:
        await registry.clear()

    assert captured == [("gpt-5.5", "acc_img_active_plus")]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_status", [AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED])
async def test_images_scoped_key_falls_back_to_5_5_when_pro_is_unrecoverably_blocked(
    async_client,
    monkeypatch,
    blocked_status: AccountStatus,
):
    """Scoped key with active plus + unrecoverable blocked pro must select gpt-5.5."""
    from app.core.openai.model_registry import UpstreamModel, get_model_registry

    await _enable_api_key_auth(async_client)
    blocked_pro_db_id = await _import_account(
        async_client,
        f"acc_img_blocked_pro_{blocked_status.value}",
        f"img-blocked-pro-{blocked_status.value}@example.com",
        plan_type="pro",
    )
    active_plus_db_id = await _import_account(
        async_client,
        f"acc_img_active_plus_{blocked_status.value}",
        f"img-active-plus-{blocked_status.value}@example.com",
        plan_type="plus",
    )

    future_reset = int(time.time()) + 3600
    async with SessionLocal() as session:
        pro_account = await session.get(Account, blocked_pro_db_id)
        assert pro_account is not None
        pro_account.status = blocked_status
        pro_account.reset_at = future_reset
        await session.commit()

    scoped_key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"scoped-blocked-pro-{blocked_status.value}",
            "assignedAccountIds": [blocked_pro_db_id, active_plus_db_id],
        },
    )
    assert scoped_key_resp.status_code == 200, scoped_key_resp.text
    scoped_key = scoped_key_resp.json()["key"]

    captured: list[tuple[str, str]] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        captured.append((payload.model, account_id))
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_blocked_scope",
                    "status": "completed",
                    "result": "BLOCKED_SCOPE_B64",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_blocked_scope"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    registry = get_model_registry()
    sol_model = UpstreamModel(
        slug="gpt-5.6-sol",
        display_name="gpt-5.6-sol",
        description="gpt-5.6-sol",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"pro"}),
    )
    m55_model = UpstreamModel(
        slug="gpt-5.5",
        display_name="gpt-5.5",
        description="gpt-5.5",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
    )
    await registry.update({"pro": [sol_model, m55_model], "plus": [m55_model]})
    try:
        resp = await async_client.post(
            "/v1/images/generations",
            headers={"Authorization": f"Bearer {scoped_key}"},
            json={"model": "gpt-image-2", "prompt": "circle", "size": "1024x1024", "quality": "low"},
        )
        assert resp.status_code == 200, resp.text
    finally:
        await registry.clear()

    assert captured == [("gpt-5.5", f"acc_img_active_plus_{blocked_status.value}")]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_status", [AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED])
async def test_images_scoped_key_retains_pro_account_when_reset_at_passed(
    async_client,
    monkeypatch,
    blocked_status: AccountStatus,
):
    """RATE_LIMITED/QUOTA_EXCEEDED account whose reset_at has passed stays eligible for Sol."""
    from app.core.openai.model_registry import UpstreamModel, get_model_registry

    await _enable_api_key_auth(async_client)
    recovered_pro_db_id = await _import_account(
        async_client,
        f"acc_img_reset_pro_{blocked_status.value}",
        f"img-reset-pro-{blocked_status.value}@example.com",
        plan_type="pro",
    )
    active_plus_db_id = await _import_account(
        async_client,
        f"acc_img_reset_plus_{blocked_status.value}",
        f"img-reset-plus-{blocked_status.value}@example.com",
        plan_type="plus",
    )

    past_reset = int(time.time()) - 60
    async with SessionLocal() as session:
        pro_account = await session.get(Account, recovered_pro_db_id)
        assert pro_account is not None
        pro_account.status = blocked_status
        pro_account.reset_at = past_reset
        await session.commit()

    scoped_key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": f"scoped-reset-pro-{blocked_status.value}",
            "assignedAccountIds": [recovered_pro_db_id, active_plus_db_id],
        },
    )
    assert scoped_key_resp.status_code == 200, scoped_key_resp.text
    scoped_key = scoped_key_resp.json()["key"]

    captured: list[tuple[str, str]] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        captured.append((payload.model, account_id))
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_reset_scope",
                    "status": "completed",
                    "result": "RESET_SCOPE_B64",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_reset_scope"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)

    registry = get_model_registry()
    sol_model = UpstreamModel(
        slug="gpt-5.6-sol",
        display_name="gpt-5.6-sol",
        description="gpt-5.6-sol",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"pro"}),
    )
    m55_model = UpstreamModel(
        slug="gpt-5.5",
        display_name="gpt-5.5",
        description="gpt-5.5",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
    )
    await registry.update({"pro": [sol_model, m55_model], "plus": [m55_model]})
    try:
        resp = await async_client.post(
            "/v1/images/generations",
            headers={"Authorization": f"Bearer {scoped_key}"},
            json={"model": "gpt-image-2", "prompt": "circle", "size": "1024x1024", "quality": "low"},
        )
        assert resp.status_code == 200, resp.text
    finally:
        await registry.clear()

    assert captured == [("gpt-5.6-sol", f"acc_img_reset_pro_{blocked_status.value}")]


@pytest.mark.asyncio
async def test_images_scoped_key_retains_quota_exceeded_pro_when_admitted_by_additional_quota_bypass(
    async_client,
    monkeypatch,
):
    """A QUOTA_EXCEEDED pro account admitted by request-scoped additional-quota bypass keeps Sol eligible."""
    from app.core.openai.model_registry import UpstreamModel, get_model_registry

    await _enable_api_key_auth(async_client)
    bypass_pro_db_id = await _import_account(
        async_client,
        "acc_img_bypass_pro",
        "img-bypass-pro@example.com",
        plan_type="pro",
    )
    active_plus_db_id = await _import_account(
        async_client,
        "acc_img_bypass_plus",
        "img-bypass-plus@example.com",
        plan_type="plus",
    )

    now = utcnow()
    future_reset = int(time.time()) + 3600
    async with SessionLocal() as session:
        pro_account = await session.get(Account, bypass_pro_db_id)
        assert pro_account is not None
        pro_account.status = AccountStatus.QUOTA_EXCEEDED
        pro_account.reset_at = future_reset
        await AdditionalUsageRepository(session).add_entry(
            account_id=bypass_pro_db_id,
            limit_name="codex_other",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=10.0,
            reset_at=future_reset,
            window_minutes=5,
            recorded_at=now,
        )
        await session.commit()

    scoped_key_resp = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "scoped-bypass-pro",
            "assignedAccountIds": [bypass_pro_db_id, active_plus_db_id],
        },
    )
    assert scoped_key_resp.status_code == 200, scoped_key_resp.text
    scoped_key = scoped_key_resp.json()["key"]

    captured: list[tuple[str, str]] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        captured.append((payload.model, account_id))
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_bypass_scope",
                    "status": "completed",
                    "result": "BYPASS_SCOPE_B64",
                    "size": "1024x1024",
                    "quality": "low",
                    "background": "auto",
                    "output_format": "png",
                },
            }
        )
        yield _sse({"type": "response.completed", "response": {"id": "resp_bypass_scope"}})

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(
        load_balancer_module,
        "_gated_limit_name_for_model",
        lambda model: "codex_spark" if model == "gpt-5.6-sol" else None,
    )

    registry = get_model_registry()
    sol_model = UpstreamModel(
        slug="gpt-5.6-sol",
        display_name="gpt-5.6-sol",
        description="gpt-5.6-sol",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"pro"}),
    )
    m55_model = UpstreamModel(
        slug="gpt-5.5",
        display_name="gpt-5.5",
        description="gpt-5.5",
        context_window=272_000,
        input_modalities=("text", "image"),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
    )
    await registry.update({"pro": [sol_model, m55_model], "plus": [m55_model]})
    try:
        resp = await async_client.post(
            "/v1/images/generations",
            headers={"Authorization": f"Bearer {scoped_key}"},
            json={"model": "gpt-image-2", "prompt": "circle", "size": "1024x1024", "quality": "low"},
        )
        assert resp.status_code == 200, resp.text
    finally:
        await registry.clear()

    assert captured == [("gpt-5.6-sol", "acc_img_bypass_pro")]
