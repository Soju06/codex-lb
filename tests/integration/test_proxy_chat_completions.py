from __future__ import annotations

import base64
import json

import pytest
from sqlalchemy import select
from starlette.responses import JSONResponse

import app.modules.proxy.api as proxy_api
import app.modules.proxy.service as proxy_module
from app.db.models import ApiKeyUsageReservation
from app.db.session import SessionLocal

pytestmark = pytest.mark.integration


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _make_auth_json(account_id: str, email: str) -> dict:
    payload = {
        "email": email,
        "chatgpt_account_id": account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
    }
    return {
        "tokens": {
            "idToken": _encode_jwt(payload),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": account_id,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preference", "lite_capability", "parallel", "use_lite"),
    [
        ("preserve", True, False, True),
        (None, True, False, False),
        ("preserve", False, False, False),
        ("preserve", None, False, False),
        ("preserve", True, True, False),
        ("preserve", True, None, False),
        ("preserve", "old-account-only", False, False),
        ("preserve-serial", True, None, True),
        ("preserve-serial", True, True, False),
        ("preserve-serial", False, None, False),
        ("preserve-serial", "old-account-only", None, False),
        ("preserve-serial", "expired-uncovered", None, True),
        ("preserve-serial", "rate-limited-uncovered", None, True),
    ],
)
async def test_chat_instruction_preservation_requires_opt_in_and_capability(
    async_client,
    monkeypatch,
    preference,
    lite_capability,
    parallel,
    use_lite,
):
    from dataclasses import replace

    from app.core.openai.model_registry import ModelRegistry

    model = "gpt-5.2"
    auth = _make_auth_json("acc_chat_lite", "chat-lite@example.com")
    imported = await async_client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
    )
    assert imported.status_code == 200, imported.text
    registry = ModelRegistry()
    base = next(iter(registry.get_models_for_metadata().values()))
    if lite_capability is not None:
        entry = replace(base, slug=model, raw={"use_responses_lite": lite_capability is not False})
        async with SessionLocal() as session:
            accounts = await proxy_api.AccountsRepository(session).list_accounts()
        assert len(accounts) == 1
        account = accounts[0]
        account_id = "previous-account" if lite_capability == "old-account-only" else account.id
        catalogs = {account_id: (account.plan_type, [entry])}
        if lite_capability in ("expired-uncovered", "rate-limited-uncovered"):
            auth = _make_auth_json("acc_chat_reauth", "chat-lite-reauth@example.com")
            if lite_capability == "expired-uncovered":
                auth["tokens"]["accessToken"] = _encode_jwt({"exp": 1})
            response = await async_client.post(
                "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
            )
            assert response.status_code == 200, response.text
            async with SessionLocal() as session:
                for extra_account in await proxy_api.AccountsRepository(session).list_accounts():
                    if extra_account.id != account_id:
                        if lite_capability == "rate-limited-uncovered":
                            extra_account.status = proxy_api.AccountStatus.RATE_LIMITED
                            extra_account.reset_at = 4_102_444_800
                        else:
                            extra_account.status = proxy_api.AccountStatus.REAUTH_REQUIRED
                await session.commit()
        await registry.update(
            {account.plan_type: [entry]},
            per_account_results=catalogs,
            active_account_plans={key: plan for key, (plan, _) in catalogs.items()},
        )
    monkeypatch.setattr(proxy_api, "get_model_registry", lambda: registry)
    from app.modules.proxy._service.streaming import mixin as stream_mixin

    monkeypatch.setattr(stream_mixin, "get_model_registry", lambda: registry)

    sent = []

    async def upstream(payload, *args, **kwargs):
        sent.append(payload.to_payload())
        yield 'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_lite_chat"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", upstream)
    image_url = "data:image/png;base64,aGVsbG8="
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Always preserve the supplied record."},
            {"role": "developer", "content": "Use read_record for lookup."},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": image_url}}]},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_read",
                        "type": "function",
                        "function": {
                            "name": "read_record",
                            "arguments": "{}",
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_read", "content": "record found"},
            {"role": "user", "content": "Continue."},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_record",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        "stream": True,
    }
    if parallel is not None:
        payload["parallel_tool_calls"] = parallel
    headers = {"X-Codex-LB-Chat-Instructions": preference} if preference else {}
    response = await async_client.post("/v1/chat/completions", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert '"content":"ok"' in response.text and "data: [DONE]" in response.text
    assert len(sent) == 1
    body = sent[0]
    if use_lite:
        assert body["instructions"] == ""
        assert body["parallel_tool_calls"] is False
        bundle, developer, *history = body["input"]
        assert bundle["type"] == "additional_tools"
        assert bundle["role"] == "developer"
        assert developer == {
            "type": "message",
            "role": "developer",
            "content": "Always preserve the supplied record.\nUse read_record for lookup.",
        }
        assert "tools" not in body
        assert "read_record" in json.dumps(bundle["tools"])
    else:
        assert body["instructions"] == "Always preserve the supplied record.\nUse read_record for lookup."
        assert body["tools"][0]["name"] == "read_record"
        if parallel is None:
            assert "parallel_tool_calls" not in body
        else:
            assert body["parallel_tool_calls"] is parallel
        history = body["input"]
    assert history[0]["content"][0]["image_url"] == image_url
    assert history[1]["type"] == "function_call" and history[1]["call_id"] == "call_read"
    assert history[2] == {"type": "function_call_output", "call_id": "call_read", "output": "record found"}
    assert history[3]["role"] == "user"


@pytest.mark.asyncio
async def test_v1_chat_completions_stream(async_client, monkeypatch):
    email = "chatstream@example.com"
    raw_account_id = "acc_chatstream"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    assert any("chat.completion.chunk" in line for line in lines)


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_truncated_eof_emits_error_and_done(async_client, monkeypatch):
    # #given
    email = "chat-stream-truncated@example.com"
    raw_account_id = "acc_chat_stream_truncated"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    # #when
    payload = {"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    # #then
    assert json.loads(lines[-2][len("data: ") :])["error"]["code"] == "upstream_stream_truncated"
    assert lines[-1] == "data: [DONE]"


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_terminal_error_without_payload_uses_default_error(
    async_client,
    monkeypatch,
):
    email = "chat-stream-terminal-error@example.com"
    raw_account_id = "acc_chat_stream_terminal_error"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        yield 'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'
        yield 'data: {"type":"response.failed","response":{"id":"r1","status":"failed"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    assert json.loads(lines[-2][len("data: ") :])["error"]["code"] == "upstream_error"
    assert lines[-1] == "data: [DONE]"


@pytest.mark.asyncio
async def test_v1_chat_completions_omits_synthesized_tools(async_client, monkeypatch):
    email = "chatnotools@example.com"
    raw_account_id = "acc_chatnotools"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_chat_no_tools"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as resp:
        assert resp.status_code == 200
        _ = [line async for line in resp.aiter_lines() if line]

    assert "tools" not in seen_payload


@pytest.mark.asyncio
async def test_v1_chat_completions_opportunistic_denial_runs_before_api_key_reservation(async_client, monkeypatch):
    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "opportunistic chat key", "trafficClass": "opportunistic"},
    )
    assert created.status_code == 200
    key = created.json()["key"]
    observed: dict[str, str | None] = {}

    async def fake_admission_denial(request, context, api_key, *, model):
        observed["traffic_class"] = api_key.traffic_class if api_key is not None else None
        observed["model"] = model
        return JSONResponse(
            {"error": {"code": "rate_limit_exceeded", "message": "opportunistic burn window closed"}},
            status_code=429,
            headers={"Retry-After": "60"},
        )

    async def fail_reservation(*_args, **_kwargs):
        raise AssertionError("chat completions reserved API-key usage before opportunistic admission")

    monkeypatch.setattr(proxy_api, "_opportunistic_admission_denial", fake_admission_denial)
    monkeypatch.setattr(proxy_api, "_enforce_request_limits", fail_reservation)

    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert observed == {"traffic_class": "opportunistic", "model": "gpt-5.2"}


@pytest.mark.asyncio
async def test_responses_compact_opportunistic_denial_runs_before_api_key_reservation(async_client, monkeypatch):
    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={"name": "opportunistic compact key", "trafficClass": "opportunistic"},
    )
    assert created.status_code == 200
    key = created.json()["key"]
    observed: dict[str, str | None] = {}

    async def fake_admission_denial(request, context, api_key, *, model, lease_kind="stream"):
        observed["traffic_class"] = api_key.traffic_class if api_key is not None else None
        observed["model"] = model
        observed["lease_kind"] = lease_kind
        return JSONResponse(
            {"error": {"code": "rate_limit_exceeded", "message": "opportunistic burn window closed"}},
            status_code=429,
            headers={"Retry-After": "60"},
        )

    async def fail_reservation(*_args, **_kwargs):
        raise AssertionError("compact reserved API-key usage before opportunistic admission")

    monkeypatch.setattr(proxy_api, "_opportunistic_admission_denial", fake_admission_denial)
    monkeypatch.setattr(proxy_api, "_enforce_request_limits", fail_reservation)

    response = await async_client.post(
        "/v1/responses/compact",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-5.2", "input": []},
    )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert observed == {
        "traffic_class": "opportunistic",
        "model": "gpt-5.2",
        "lease_kind": "response_create",
    }


@pytest.mark.asyncio
async def test_v1_chat_completions_non_stream_forces_stream(async_client, monkeypatch):
    email = "chatnonstr@example.com"
    raw_account_id = "acc_chatnonstr"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    observed_stream: dict[str, bool | None] = {"value": None}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        observed_stream["value"] = payload.stream
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}]}
    resp = await async_client.post("/v1/chat/completions", json=payload)
    assert resp.status_code == 200
    body = resp.json()

    assert observed_stream["value"] is True
    assert body["object"] == "chat.completion"


@pytest.mark.asyncio
async def test_v1_chat_completions_non_stream_truncated_eof_returns_502(async_client, monkeypatch):
    # #given
    email = "chat-nonstr-truncated@example.com"
    raw_account_id = "acc_chat_nonstr_truncated"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    async def passthrough_probe(stream, **_kwargs):
        return stream, None

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'

    monkeypatch.setattr(proxy_api, "_probe_chat_stream_startup_error", passthrough_probe)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    # #when
    response = await async_client.post(
        "/v1/chat/completions",
        json={"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}]},
    )

    # #then
    assert response.status_code == 502
    body = response.json()
    assert body["error"]["code"] == "upstream_stream_truncated"
    assert body["error"]["type"] == "server_error"


@pytest.mark.asyncio
async def test_v1_chat_completions_non_stream_rate_limit_closes_stream_and_returns_429(async_client, monkeypatch):
    # #given
    email = "chat-nonstr-429@example.com"
    raw_account_id = "acc_chat_nonstr_429"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    settings = await async_client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings.status_code == 200
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "chat-nonstr-429",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100_000}],
        },
    )
    assert created.status_code == 200
    key = created.json()["key"]
    key_id = created.json()["id"]

    async def passthrough_probe(stream, **_kwargs):
        return stream, None

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        yield (
            'data: {"type":"response.failed","response":{"error":'
            '{"message":"limit","type":"rate_limit_error","code":"rate_limit_exceeded"}}}\n\n'
        )

    monkeypatch.setattr(proxy_api, "_probe_chat_stream_startup_error", passthrough_probe)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    # #when
    response = await async_client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "gpt-5.2", "messages": [{"role": "user", "content": "hi"}]},
    )

    # #then
    assert response.status_code == 429
    body = response.json()
    assert body["error"]["code"] == "rate_limit_exceeded"
    async with SessionLocal() as session:
        reservations = (
            (await session.execute(select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == key_id)))
            .scalars()
            .all()
        )
        assert len(reservations) == 1
        assert reservations[0].status == "released"


@pytest.mark.asyncio
async def test_v1_chat_completions_non_stream_deduplicates_tool_call_snapshots(async_client, monkeypatch):
    email = "chat-tool-snapshot@example.com"
    raw_account_id = "acc_chat_tool_snapshot"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield (
            'data: {"type":"response.output_tool_call.delta","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\":\\"Zur"}\n\n'
        )
        yield (
            'data: {"type":"response.function_call_arguments.done","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\":\\"Zurich\\",\\"unit\\":\\"C\\"}"}\n\n'
        )
        yield (
            'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"call_1",'
            '"type":"function_call","name":"get_weather","arguments":"{\\"city\\":\\"Zurich\\",\\"unit\\":\\"C\\"}"}}\n\n'
        )
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "Weather in Zurich?"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ],
    }
    resp = await async_client.post("/v1/chat/completions", json=payload)
    assert resp.status_code == 200
    body = resp.json()

    tool_call = body["choices"][0]["message"]["tool_calls"][0]
    assert tool_call["function"]["arguments"] == '{"city":"Zurich","unit":"C"}'


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_deduplicates_tool_call_snapshots(async_client, monkeypatch):
    email = "chat-tool-stream@example.com"
    raw_account_id = "acc_chat_tool_stream"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield (
            'data: {"type":"response.output_tool_call.delta","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\":\\"Zur"}\n\n'
        )
        yield (
            'data: {"type":"response.function_call_arguments.done","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\":\\"Zurich\\",\\"unit\\":\\"C\\"}"}\n\n'
        )
        yield (
            'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"call_1",'
            '"type":"function_call","name":"get_weather","arguments":"{\\"city\\":\\"Zurich\\",\\"unit\\":\\"C\\"}"}}\n\n'
        )
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "Weather in Zurich?"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    collected_arguments = ""
    for line in lines:
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        payload = json.loads(line[6:])
        choices = payload.get("choices") or []
        if not choices:
            continue
        tool_calls = (choices[0].get("delta") or {}).get("tool_calls") or []
        if not tool_calls:
            continue
        arguments = (tool_calls[0].get("function") or {}).get("arguments")
        if arguments:
            collected_arguments += arguments

    assert collected_arguments == '{"city":"Zurich","unit":"C"}'


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_skips_incompatible_snapshot_rewrites(
    async_client,
    monkeypatch,
):
    email = "chat-tool-stream-rewrite@example.com"
    raw_account_id = "acc_chat_tool_stream_rewrite"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield (
            'data: {"type":"response.output_tool_call.delta","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\":\\"Zur"}\n\n'
        )
        yield (
            'data: {"type":"response.function_call_arguments.done","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\": \\"Zurich\\", \\"unit\\": \\"C\\"}"}\n\n'
        )
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "Weather in Zurich?"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    collected_arguments = ""
    for line in lines:
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        payload = json.loads(line[6:])
        choices = payload.get("choices") or []
        if not choices:
            continue
        tool_calls = (choices[0].get("delta") or {}).get("tool_calls") or []
        if not tool_calls:
            continue
        arguments = (tool_calls[0].get("function") or {}).get("arguments")
        if arguments:
            collected_arguments += arguments

    assert collected_arguments == '{"city":"Zur'


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_preserves_tool_call_delta_before_failure(async_client, monkeypatch):
    email = "chat-tool-stream-failed@example.com"
    raw_account_id = "acc_chat_tool_stream_failed"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield (
            'data: {"type":"response.output_tool_call.delta","call_id":"call_1",'
            '"name":"get_weather","arguments":"{\\"city\\":\\"Zur"}\n\n'
        )
        yield (
            'data: {"type":"response.failed","response":{"id":"resp_1","status":"failed","error":'
            '{"message":"bad","type":"server_error","code":"no_accounts"}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "Weather in Zurich?"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    tool_argument_deltas = ""
    for line in lines:
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        payload = json.loads(line[6:])
        choices = payload.get("choices") or []
        if not choices:
            continue
        tool_calls = (choices[0].get("delta") or {}).get("tool_calls") or []
        if not tool_calls:
            continue
        arguments = (tool_calls[0].get("function") or {}).get("arguments")
        if arguments:
            tool_argument_deltas += arguments

    assert tool_argument_deltas == '{"city":"Zur'
    assert any('"error"' in line for line in lines)


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_returns_json_for_startup_failure(async_client, monkeypatch):
    email = "chat-startup-failed@example.com"
    raw_account_id = "acc_chat_startup_failed"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield 'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
        yield 'event: response.in_progress\ndata: {"type":"response.in_progress","response":{"id":"resp_1"}}\n\n'
        yield (
            'event: error\ndata: {"type":"error","error":'
            '{"message":"Your input exceeds the context window of this model.",'
            '"type":"invalid_request_error","code":"context_length_exceeded","param":"input"}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_api, "_STREAM_STARTUP_ERROR_PROBE_SECONDS", 5.0)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "too much context"}],
        "stream": True,
    }
    resp = await async_client.post("/v1/chat/completions", json=payload)

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["code"] == "context_length_exceeded"
    assert body["error"]["param"] == "input"


@pytest.mark.asyncio
async def test_v1_chat_completions_cursor_context_limit_returns_usage_stream(async_client, monkeypatch):
    email = "chat-startup-cursor-context@example.com"
    raw_account_id = "acc_chat_startup_cursor_context"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield 'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
        yield 'event: response.in_progress\ndata: {"type":"response.in_progress","response":{"id":"resp_1"}}\n\n'
        yield (
            'event: error\ndata: {"type":"error","error":'
            '{"message":"Input token limit exceeded",'
            '"type":"invalid_request_error","code":"context_length_exceeded","param":"input"}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "too much context"}],
        "stream": True,
    }
    resp = await async_client.post(
        "/v1/chat/completions",
        json=payload,
        headers={"User-Agent": "Cursor/1.0"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    lines = [line for line in resp.text.splitlines() if line]
    chunks = [json.loads(line[6:]) for line in lines if line.startswith("data: ") and line != "data: [DONE]"]

    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert "usage" not in chunks[-2]
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"] == {
        "prompt_tokens": 1000000,
        "completion_tokens": 0,
        "total_tokens": 1000000,
    }
    assert lines[-1] == "data: [DONE]"


@pytest.mark.asyncio
async def test_v1_chat_completions_cursor_context_limit_non_stream_returns_json(async_client, monkeypatch):
    email = "chat-startup-cursor-context-json@example.com"
    raw_account_id = "acc_chat_startup_cursor_context_json"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield 'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
        yield 'event: response.in_progress\ndata: {"type":"response.in_progress","response":{"id":"resp_1"}}\n\n'
        yield (
            'event: error\ndata: {"type":"error","error":'
            '{"message":"Input token limit exceeded",'
            '"type":"invalid_request_error","code":"context_length_exceeded","param":"input"}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "too much context"}],
    }
    resp = await async_client.post(
        "/v1/chat/completions",
        json=payload,
        headers={"User-Agent": "Cursor/1.0"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": ""}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {
        "prompt_tokens": 1000000,
        "completion_tokens": 0,
        "total_tokens": 1000000,
    }


@pytest.mark.asyncio
async def test_v1_chat_completions_stream_include_usage(async_client, monkeypatch):
    email = "chatusage@example.com"
    raw_account_id = "acc_chatusage"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_1","usage":'
            '{"input_tokens":2,"output_tokens":3,"total_tokens":5}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.2",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    async with async_client.stream("POST", "/v1/chat/completions", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    chunks = [json.loads(line[6:]) for line in lines if line.startswith("data: ") and line != "data: [DONE]"]
    assert chunks
    assert all("usage" in chunk for chunk in chunks)
    assert chunks[0]["usage"] is None
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-2]["usage"] is None
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"]["total_tokens"] == 5
