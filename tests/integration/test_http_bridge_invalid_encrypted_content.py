"""HTTP bridge recovery from upstream ``invalid_encrypted_content`` rejections."""

from __future__ import annotations

import json

import pytest

import app.modules.proxy.service as proxy_module
from app.core.clients.proxy import ProxyResponseError
from app.core.clients.proxy_websocket import (
    UpstreamWebSocketMessage as _FakeUpstreamMessage,
)
from app.core.clients.proxy_websocket import (
    UpstreamWebSocketTransportError,
)
from app.core.errors import openai_error
from app.modules.proxy._service.http_bridge import rejected_encrypted_content as iec
from app.modules.proxy.load_balancer import AccountSelection
from tests.integration.test_http_responses_bridge import (
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
    _install_bridge_settings,
)

pytestmark = pytest.mark.integration

FOREIGN_CIPHER = "gAAAAA-foreign-account-ciphertext"
OWN_CIPHER = "gAAAAA-own-account-ciphertext"


def _error_event(*, failed: bool, response_id: str) -> list[dict]:
    error = {
        "type": "invalid_request_error",
        "code": "invalid_encrypted_content",
        "message": "The encrypted content for item rs_1 could not be verified.",
        "param": None,
    }
    if not failed:
        return [{"type": "error", "status": 400, "error": error}]
    return [
        {"type": "response.created", "response": {"id": response_id, "object": "response", "status": "in_progress"}},
        {
            "type": "response.failed",
            "response": {"id": response_id, "object": "response", "status": "failed", "error": error},
        },
    ]


class _RejectsForeignCipherUpstream(_FakeBridgeUpstreamWebSocket):
    """Rejects any request that still carries FOREIGN_CIPHER, like OpenAI does."""

    def __init__(self, *, failed_style: bool = False, always_reject: bool = False) -> None:
        super().__init__()
        self.failed_style = failed_style
        self.always_reject = always_reject

    async def send_text(self, text: str) -> None:
        if FOREIGN_CIPHER in text or self.always_reject:
            self.sent_text.append(text)
            for event in _error_event(failed=self.failed_style, response_id=f"resp_bad_{len(self.sent_text)}"):
                await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event, separators=(",", ":"))))
            return
        await super().send_text(text)


def _body(prompt_cache_key: str, *, with_cipher: bool = True) -> dict:
    def message(role: str, text: str) -> dict:
        kind = "input_text" if role == "user" else "output_text"
        return {"role": role, "content": [{"type": kind, "text": text}]}

    def reasoning(ciphertext: str) -> list[dict]:
        return [{"type": "reasoning", "summary": [], "encrypted_content": ciphertext}] if with_cipher else []

    return {
        "model": "gpt-5.5",
        "instructions": "Answer briefly.",
        "input": [
            message("user", "first question"),
            *reasoning(FOREIGN_CIPHER),
            message("assistant", "first answer"),
            *reasoning(OWN_CIPHER),
            message("user", "second question"),
        ],
        "prompt_cache_key": prompt_cache_key,
        "stream": True,
    }


async def _install(async_client, monkeypatch, upstreams: list[_FakeBridgeUpstreamWebSocket], name: str):
    """Two accounts; selection only moves to the spare one when the owner is excluded."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner = await _get_account(await _import_account(async_client, f"acc_{name}", f"{name}@example.com"))
    spare = await _get_account(await _import_account(async_client, f"acc_{name}_spare", f"{name}-spare@example.com"))
    connects: list[str | None] = []

    async def fake_select(self, deadline, **kwargs):
        del self, deadline
        excluded = set(kwargs.get("exclude_account_ids") or ())
        account = spare if owner.id in excluded else owner
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_fresh(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect(headers, access_token, account_id_header, **kwargs):
        del headers, access_token, kwargs
        connects.append(account_id_header)
        return upstreams[min(len(connects), len(upstreams)) - 1]

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect)
    return owner, spare, connects


async def _stream(
    async_client,
    body: dict,
    *,
    path: str = "/v1/responses",
    headers: dict[str, str] | None = None,
) -> tuple[int, list[dict], str]:
    async with async_client.stream("POST", path, json=body, headers=headers) as response:
        raw = (await response.aread()).decode()
        status = response.status_code
    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ") and line[6:] != "[DONE]"]
    return status, [e for e in events if e.get("type") != "codex.keepalive"], raw


def _input_ciphers(sent_text: str) -> list[str | None]:
    return [item.get("encrypted_content") for item in json.loads(sent_text)["input"] if item.get("type") == "reasoning"]


@pytest.fixture(autouse=True)
def _reset_store():
    iec.reset()
    yield
    iec.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_style", [False, True], ids=["error_event", "created_then_failed"])
async def test_rejected_ciphertext_is_stripped_and_replayed_once_on_same_account(
    async_client, monkeypatch, failed_style
):
    first = _RejectsForeignCipherUpstream(failed_style=failed_style)
    second = _RejectsForeignCipherUpstream(failed_style=failed_style)
    owner, spare, connects = await _install(async_client, monkeypatch, [first, second], f"iec_retry_{failed_style}")

    status, events, raw = await _stream(async_client, _body(f"iec-retry-{failed_style}"))

    assert status == 200, raw
    assert events[-1]["type"] == "response.completed", raw
    assert "invalid_encrypted_content" not in raw
    if failed_style:
        created_events = [event for event in events if event.get("type") == "response.created"]
        assert len(created_events) == 1, raw
        assert created_events[0]["response"]["id"] == "resp_bad_1", raw
        assert events[-1]["response"]["id"] == "resp_bad_1", raw
    sent = first.sent_text + second.sent_text
    assert len(sent) == 2
    assert _input_ciphers(sent[0]) == [FOREIGN_CIPHER, OWN_CIPHER]
    # Every reasoning ciphertext of the rejected request is dropped; messages stay.
    assert _input_ciphers(sent[1]) == []
    texts = [item["content"][0]["text"] for item in json.loads(sent[1])["input"] if "role" in item]
    assert texts == ["first question", "first answer", "second question"]
    assert len(connects) == 2
    assert connects[0] == connects[1] == owner.chatgpt_account_id
    assert spare.chatgpt_account_id not in connects


@pytest.mark.asyncio
async def test_known_rejected_ciphertext_is_stripped_before_first_send(async_client, monkeypatch):
    iec.record_rejected(json.dumps({"input": [{"type": "reasoning", "encrypted_content": FOREIGN_CIPHER}]}))
    upstream = _RejectsForeignCipherUpstream()
    _, _, connects = await _install(async_client, monkeypatch, [upstream], "iec_prestrip")

    status, events, raw = await _stream(async_client, _body("iec-prestrip"))

    assert status == 200, raw
    assert events[-1]["type"] == "response.completed", raw
    assert len(upstream.sent_text) == 1
    # Only the known-bad ciphertext is dropped; the other one is kept.
    assert _input_ciphers(upstream.sent_text[0]) == [OWN_CIPHER]
    assert len(connects) == 1


@pytest.mark.asyncio
async def test_error_without_ciphertext_is_forwarded_without_retry(async_client, monkeypatch):
    upstream = _RejectsForeignCipherUpstream(always_reject=True)
    _, _, connects = await _install(async_client, monkeypatch, [upstream], "iec_nocipher")

    status, _events, raw = await _stream(async_client, _body("iec-nocipher", with_cipher=False))

    assert status == 400 or "invalid_encrypted_content" in raw, raw
    assert "invalid_encrypted_content" in raw
    assert len(upstream.sent_text) == 1
    assert len(connects) == 1


@pytest.mark.asyncio
async def test_second_rejection_is_forwarded_after_single_replay(async_client, monkeypatch):
    first = _RejectsForeignCipherUpstream(always_reject=True)
    second = _RejectsForeignCipherUpstream(always_reject=True)
    third = _RejectsForeignCipherUpstream(always_reject=True)
    _, _, connects = await _install(async_client, monkeypatch, [first, second, third], "iec_twice")

    status, _events, raw = await _stream(async_client, _body("iec-twice"))

    assert status == 400 or "invalid_encrypted_content" in raw, raw
    assert "invalid_encrypted_content" in raw
    assert len(first.sent_text) + len(second.sent_text) + len(third.sent_text) == 2
    assert len(connects) == 2


@pytest.mark.asyncio
async def test_other_errors_are_untouched(async_client, monkeypatch):
    class _OtherError(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            event = {
                "type": "error",
                "status": 400,
                "error": {"type": "invalid_request_error", "code": "invalid_value", "message": "bad"},
            }
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event)))

    upstream = _OtherError()
    _, _, connects = await _install(async_client, monkeypatch, [upstream], "iec_other")

    status, events, raw = await _stream(async_client, _body("iec-other"))

    assert status == 400, raw
    error = events[-1]["response"]["error"] if events else json.loads(raw)["error"]
    assert error["code"] == "invalid_value", raw
    assert error["type"] == "invalid_request_error", raw
    assert error["message"] == "bad", raw
    assert len(upstream.sent_text) == 1
    assert len(connects) == 1
    assert iec.strip_rejected(json.dumps(_body("x")))[1] == 0


@pytest.mark.asyncio
async def test_prefix_trimmed_rejection_does_not_blacklist_retained_history_ciphertext(async_client, monkeypatch):
    upstream_session = _RejectsForeignCipherUpstream()
    replay_session = _RejectsForeignCipherUpstream()
    await _install(async_client, monkeypatch, [upstream_session, replay_session], "iec_prefix_trim")

    def message(role: str, text: str) -> dict:
        kind = "input_text" if role == "user" else "output_text"
        return {"role": role, "content": [{"type": kind, "text": text}]}

    def reasoning(ciphertext: str) -> dict:
        return {"type": "reasoning", "summary": [], "encrypted_content": ciphertext}

    body1 = {
        "model": "gpt-5.5",
        "instructions": "Answer briefly.",
        "input": [message("user", "q1"), reasoning(OWN_CIPHER), message("user", "q1b")],
        "prompt_cache_key": "iec-prefix-trim",
        "stream": True,
    }
    headers = {"session_id": "sess-prefix-trim"}
    path = "/backend-api/codex/responses"
    status1, events1, raw1 = await _stream(async_client, body1, path=path, headers=headers)
    assert status1 == 200, raw1
    assert events1[-1]["type"] == "response.completed", raw1

    body2 = {
        "model": "gpt-5.5",
        "instructions": "Answer briefly.",
        "input": [
            message("user", "q1"),
            reasoning(OWN_CIPHER),
            message("user", "q1b"),
            message("assistant", "OK"),
            reasoning(FOREIGN_CIPHER),
            message("user", "q2"),
        ],
        "prompt_cache_key": "iec-prefix-trim",
        "stream": True,
    }
    status2, events2, raw2 = await _stream(async_client, body2, path=path, headers=headers)
    assert status2 == 200, raw2
    assert events2[-1]["type"] == "response.completed", raw2

    # Prefix trimming dispatched only FOREIGN_CIPHER on the rejected turn;
    # OWN_CIPHER in retained fresh_upstream_request_text must NOT be blacklisted.
    assert len(upstream_session.sent_text) == 2
    assert _input_ciphers(upstream_session.sent_text[1]) == [FOREIGN_CIPHER]
    assert iec.strip_rejected(json.dumps({"input": [reasoning(OWN_CIPHER)]}))[1] == 0
    assert iec.strip_rejected(json.dumps({"input": [reasoning(FOREIGN_CIPHER)]}))[1] == 1


@pytest.mark.asyncio
async def test_transport_error_during_replay_publishes_terminal_failure(async_client, monkeypatch):
    class _TransportErrorOnSend(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            raise UpstreamWebSocketTransportError("replay send failed", error_code="upstream_websocket_transport_error")

    first = _RejectsForeignCipherUpstream(failed_style=True)
    second = _TransportErrorOnSend()
    await _install(async_client, monkeypatch, [first, second], "iec_transport_err")

    status, events, raw = await _stream(async_client, _body("iec-transport-err"))

    assert status == 200, raw
    assert events[-1]["type"] == "response.failed", raw
    assert events[-1]["response"]["id"] == "resp_bad_1", raw
    assert len(second.sent_text) == 1


@pytest.mark.asyncio
async def test_failed_reconnect_during_retry_preserves_original_rejection(async_client, monkeypatch):
    upstream = _RejectsForeignCipherUpstream(failed_style=False)
    _install_bridge_settings(monkeypatch, enabled=True)
    owner = await _get_account(await _import_account(async_client, "acc_iec_reconn", "iec-reconn@example.com"))

    async def fake_select(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=owner, error_message=None, error_code=None)

    async def fake_fresh(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    connect_calls = 0

    async def fake_connect(headers, access_token, account_id_header, **kwargs):
        del headers, access_token, account_id_header, kwargs
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            return upstream
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", "reconnect failed", error_type="server_error"),
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect)

    status, events, raw = await _stream(async_client, _body("iec-reconn-fail"))

    assert status == 400, raw
    error = events[-1]["response"]["error"] if events else json.loads(raw)["error"]
    assert error["code"] == "invalid_encrypted_content", raw
    assert error["type"] == "invalid_request_error", raw
    assert "could not be verified" in error["message"], raw
    assert connect_calls == 2
