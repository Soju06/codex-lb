from __future__ import annotations

import asyncio
import json
import time
from typing import Any, cast

import pytest
from sqlalchemy import select, update

from app.db.models import HttpBridgeRetryCircuit, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.http_bridge import quarantine, upstream_events
from app.modules.proxy.durable_bridge_repository import durable_bridge_api_key_scope, durable_bridge_hash
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions as cleanup_http_bridge_sessions,  # noqa: F401
)
from tests.integration.test_http_responses_bridge import (
    _collect_sse_events,
    _promotion_history,
)
from tests.integration.test_http_responses_bridge import (
    promotion_transport as promotion_transport,
)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["weaker", "poison", "first-strike"])
@pytest.mark.parametrize("during_completion", [False, True], ids=["after-completion", "during-completion"])
async def test_promoted_history_quarantine_opens_fresh_without_injecting_an_anchor(
    async_client, app_instance, promotion_transport, evidence, during_completion, monkeypatch
):
    upstreams, raw_calls, _ = promotion_transport
    history = _promotion_history()
    body = {"model": "gpt-5.4", "instructions": "test", "stream": True, "input": history}
    service = get_proxy_service_for_app(app_instance)
    reason = (
        quarantine._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
        if evidence == "poison"
        else quarantine._HTTP_BRIDGE_QUARANTINE_WEDGED_REATTACH_REASON
    )
    register = service._register_http_bridge_previous_response_id
    armed = False

    async def register_and_arm(session, *args, **kwargs):
        nonlocal armed
        result = await register(session, *args, **kwargs)
        if not armed:
            armed = True
            if evidence == "first-strike":
                quarantine._record_http_bridge_quarantine_eventless_timeout(service, session)
            else:
                quarantine._quarantine_http_bridge_session(service, session, reason=reason)
        return result

    if during_completion:
        monkeypatch.setattr(service, "_register_http_bridge_previous_response_id", register_and_arm)
    first = await _collect_sse_events(async_client, "/v1/responses", json_body=body)
    assert first[-1]["type"] == "response.completed"
    assert len(service._http_bridge_sessions) == 1
    original = next(iter(service._http_bridge_sessions.values()))
    assert original.key.strength == "soft"
    assert original.key.affinity_key.startswith("http-history:")
    if not during_completion:
        if evidence == "first-strike":
            quarantine._record_http_bridge_quarantine_eventless_timeout(service, original)
        else:
            quarantine._quarantine_http_bridge_session(service, original, reason=reason)
    if evidence == "first-strike":
        entry = quarantine._http_bridge_quarantine_registry(service).get(original.key)
        assert entry is not None, "completion must preserve a first strike recorded during alias persistence"
        assert entry.consecutive_eventless_timeouts == 1
        quarantine._record_http_bridge_quarantine_eventless_timeout(service, original)
    assert quarantine._http_bridge_session_key_quarantined(service, original.key)

    followup = [*history, {"role": "assistant", "content": "OK"}, {"role": "user", "content": "next"}]
    second = await _collect_sse_events(async_client, "/v1/responses", json_body={**body, "input": followup})
    assert second[-1]["type"] == "response.completed"
    assert not raw_calls
    assert len(upstreams) == 2
    assert service._http_bridge_sessions[original.key] is not original
    assert len(upstreams[0].sent_text) == 1
    frame = json.loads(upstreams[1].sent_text[0])
    assert frame["input"] == [
        history[0],
        {"role": "assistant", "content": [{"type": "output_text", "text": "first answer"}]},
        history[2],
        {"role": "assistant", "content": [{"type": "output_text", "text": "OK"}]},
        followup[-1],
    ]
    assert "previous_response_id" not in frame


@pytest.mark.asyncio
async def test_detached_predecessor_completion_preserves_replacement_quarantine(
    async_client, app_instance, promotion_transport, monkeypatch
):
    from app.modules.proxy import service as proxy_module

    upstreams, _, _ = promotion_transport
    history = _promotion_history()
    body = {"model": "gpt-5.4", "instructions": "test", "stream": True, "input": history}
    service = get_proxy_service_for_app(app_instance)
    register = service._register_http_bridge_previous_response_id
    close_bounded = service._close_http_bridge_session_bounded
    first_completed_ready = asyncio.Event()
    release_first_completed = asyncio.Event()
    allow_detached_close = asyncio.Event()
    connect = proxy_module.connect_responses_websocket
    wrapped_first_upstream = False
    session_a_ref: list[Any] = []

    async def register_allowing_detached_a(session, *args, **kwargs):
        if session_a_ref and session is session_a_ref[0]:
            return True
        return await register(session, *args, **kwargs)

    async def connect_holding_first_completed(*args, **kwargs):
        nonlocal wrapped_first_upstream
        upstream = await connect(*args, **kwargs)
        if not wrapped_first_upstream:
            wrapped_first_upstream = True
            real_receive = upstream.receive

            async def receive_holding_completed():
                msg = await real_receive()
                if msg.kind == "text" and msg.text and '"response.completed"' in msg.text:
                    first_completed_ready.set()
                    await release_first_completed.wait()
                return msg

            monkeypatch.setattr(upstream, "receive", receive_holding_completed)
        return upstream

    async def defer_detached_close(session, *, reason: str):
        await allow_detached_close.wait()
        await close_bounded(session, reason=reason)

    real_clear = upstream_events._clear_http_bridge_quarantine
    clear_calls: list[tuple[Any, Any]] = []

    def spy_clear(svc, completing_session, *args, **kwargs):
        clear_calls.append((completing_session, kwargs.get("key_generation")))
        return real_clear(svc, completing_session, *args, **kwargs)

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect_holding_first_completed)
    monkeypatch.setattr(service, "_register_http_bridge_previous_response_id", register_allowing_detached_a)
    monkeypatch.setattr(service, "_close_http_bridge_session_bounded", defer_detached_close)
    monkeypatch.setattr(upstream_events, "_clear_http_bridge_quarantine", spy_clear)

    first_task = asyncio.create_task(_collect_sse_events(async_client, "/v1/responses", json_body=body))
    try:
        await asyncio.wait_for(first_completed_ready.wait(), timeout=5.0)
        assert len(service._http_bridge_sessions) == 1
        session_a = next(iter(service._http_bridge_sessions.values()))
        session_a_ref.append(session_a)
        quarantine._quarantine_http_bridge_session(
            service,
            session_a,
            reason=quarantine._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
        )

        followup = [*history, {"role": "assistant", "content": "OK"}, {"role": "user", "content": "next"}]
        second = await _collect_sse_events(async_client, "/v1/responses", json_body={**body, "input": followup})
        assert second[-1]["type"] == "response.completed"
        assert len(upstreams) == 2
        session_b = service._http_bridge_sessions[session_a.key]
        assert session_b is not session_a
        quarantine._quarantine_http_bridge_session(
            service,
            session_b,
            reason=quarantine._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
        )
        b_entry = quarantine._http_bridge_quarantine_registry(service)[session_b.key]
        b_generation = b_entry.poison_generation
        assert b_generation == b_entry.generation
        assert quarantine._http_bridge_session_key_quarantined(service, session_b.key)

        release_first_completed.set()
        first = await asyncio.wait_for(first_task, timeout=5.0)
        assert first[-1]["type"] == "response.completed"
        assert (session_a, b_generation) in clear_calls, (
            "detached predecessor A must reach cleanup with a generation matching B's active quarantine"
        )
        assert quarantine._http_bridge_session_key_quarantined(service, session_b.key)
        assert service._http_bridge_sessions[session_b.key] is session_b
        assert session_b.quarantined

        third_followup = [*followup, {"role": "assistant", "content": "OK"}, {"role": "user", "content": "third"}]
        third = await _collect_sse_events(async_client, "/v1/responses", json_body={**body, "input": third_followup})
        assert third[-1]["type"] == "response.completed"
        assert len(upstreams) == 3
        third_frame = json.loads(upstreams[2].sent_text[0])
        assert "previous_response_id" not in third_frame
    finally:
        release_first_completed.set()
        allow_detached_close.set()
        if not first_task.done():
            first_task.cancel()
            await asyncio.gather(first_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_overflow_poison_suppresses_proxy_anchor_injection_at_planning(
    async_client, app_instance, promotion_transport, monkeypatch
):
    upstreams, _, _ = promotion_transport
    monkeypatch.setattr(quarantine, "_HTTP_BRIDGE_QUARANTINE_MAX_ENTRIES", 1)
    service = get_proxy_service_for_app(app_instance)

    # First turn on hard session key persists durable anchor and 1-item prefix.
    hard_headers = {"x-codex-session-id": "overflow-planning-target"}
    first_input = [{"role": "user", "content": [{"type": "input_text", "text": "initial"}]}]
    first = await _collect_sse_events(
        async_client,
        "/v1/responses",
        headers=hard_headers,
        json_body={"model": "gpt-5.4", "instructions": "test", "stream": True, "input": first_input},
    )
    assert first[-1]["type"] == "response.completed"
    target_session = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(target_session)

    # Occupy the sole primary quarantine slot with another key's active poison.
    primary = proxy_service._HTTPBridgeSession(
        key=proxy_service._HTTPBridgeSessionKey("session_header", "overflow-planning-primary", None),
        headers={},
        affinity=target_session.affinity,
        request_model="gpt-5.4",
        account=target_session.account,
        upstream=target_session.upstream,
        upstream_control=target_session.upstream_control,
        pending_requests=target_session.pending_requests,
        pending_lock=target_session.pending_lock,
        response_create_gate=target_session.response_create_gate,
        queued_request_count=0,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
    )
    assert quarantine._quarantine_http_bridge_session(
        service,
        primary,
        reason=quarantine._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
    )
    # Record poison on target key -> lands in overflow (not primary registry).
    assert not quarantine._quarantine_http_bridge_session(
        service,
        target_session,
        reason=quarantine._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
    )
    assert target_session.key not in quarantine._http_bridge_quarantine_registry(service)
    assert quarantine._http_bridge_session_key_poison_quarantined(service, target_session.key)

    # Two user messages match stored 1-item prefix and full-resend shape, but lack
    # retained prior assistant output. With overflow poison suppressing planning
    # anchor injection, dispatch goes unanchored on the fresh path.
    two_user_messages = [
        *first_input,
        {"role": "user", "content": [{"type": "input_text", "text": "follow up without output"}]},
    ]
    second = await _collect_sse_events(
        async_client,
        "/v1/responses",
        headers=hard_headers,
        json_body={"model": "gpt-5.4", "instructions": "test", "stream": True, "input": two_user_messages},
    )
    assert second[-1]["type"] == "response.completed"
    assert len(upstreams) == 2
    second_frame = json.loads(upstreams[1].sent_text[0])
    assert "previous_response_id" not in second_frame


@pytest.mark.asyncio
async def test_hard_key_completion_reconciles_tombstone_so_followup_uses_fresh_anchor(
    async_client, app_instance, promotion_transport
):
    upstreams, _, _ = promotion_transport
    service = get_proxy_service_for_app(app_instance)
    session_key_value = "hard-key-tombstone-reconcile"
    hard_headers = {"x-codex-session-id": session_key_value}
    first_input = [{"role": "user", "content": [{"type": "input_text", "text": "first turn"}]}]
    first = await _collect_sse_events(
        async_client,
        "/v1/responses",
        headers=hard_headers,
        json_body={"model": "gpt-5.4", "instructions": "test", "stream": True, "input": first_input},
    )
    assert first[-1]["type"] == "response.completed"
    first_session = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(first_session)

    # Seed a real durable at-threshold poison row (with expired cooldown so probe is admitted)
    # and mark the stored anchor back to resp_old so completion replaces it.
    session_key_kind = first_session.key.affinity_kind
    session_key_hash = durable_bridge_hash(first_session.key.affinity_key)
    api_key_scope = durable_bridge_api_key_scope(first_session.key.api_key_id)
    now_wall = time.time()
    async with SessionLocal() as db:
        db.add(
            HttpBridgeRetryCircuit(
                session_key_kind=session_key_kind,
                session_key_hash=session_key_hash,
                api_key_scope=api_key_scope,
                consecutive_failures=2,
                cooldown_until_epoch=now_wall - 5.0,
                last_detail="stream_incomplete",
                updated_at_epoch=now_wall - 5.0,
                admission_generation=0,
            )
        )
        await db.execute(
            update(HttpBridgeSessionRecord)
            .where(HttpBridgeSessionRecord.session_key_hash == session_key_hash)
            .values(latest_response_id="resp_old_poisoned")
        )
        await db.commit()
    service_any = cast(Any, service)
    service_any._http_bridge_retry_circuits.clear()
    service_any._http_bridge_retry_circuit_loaded_keys.clear()
    service_any._http_bridge_retry_circuit_persisted_keys.clear()
    quarantine._quarantine_http_bridge_session(
        service,
        first_session,
        reason=quarantine._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
    )

    # Unanchored full resend settles the real retry-circuit row, persists the new anchor,
    # and reconciles the transitional anchor_abandoned tombstone.
    full_resend = [
        *first_input,
        {"role": "assistant", "content": [{"type": "output_text", "text": "OK"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "second turn"}]},
    ]
    second = await _collect_sse_events(
        async_client,
        "/v1/responses",
        headers=hard_headers,
        json_body={"model": "gpt-5.4", "instructions": "test", "stream": True, "input": full_resend},
    )
    assert second[-1]["type"] == "response.completed"
    new_response_id = second[-1]["response"]["id"]

    async with SessionLocal() as db:
        settled_row = await db.scalar(
            select(HttpBridgeRetryCircuit).where(
                HttpBridgeRetryCircuit.session_key_kind == session_key_kind,
                HttpBridgeRetryCircuit.session_key_hash == session_key_hash,
                HttpBridgeRetryCircuit.api_key_scope == api_key_scope,
            )
        )
        assert settled_row is None or (settled_row.consecutive_failures == 0 and settled_row.last_detail is None)

    # Force a fresh reattach on the follow-up without touching the DB row in the test;
    # the follow-up must read a clean row (not anchor_abandoned) and inject new_response_id.
    second_session = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(second_session)
    service_any = cast(Any, service)
    service_any._http_bridge_retry_circuits.clear()
    service_any._http_bridge_retry_circuit_loaded_keys.clear()
    service_any._http_bridge_retry_circuit_persisted_keys.clear()

    delta_followup = [{"role": "user", "content": [{"type": "input_text", "text": "delta follow up"}]}]
    third = await _collect_sse_events(
        async_client,
        "/v1/responses",
        headers=hard_headers,
        json_body={"model": "gpt-5.4", "instructions": "test", "stream": True, "input": delta_followup},
    )
    assert third[-1]["type"] == "response.completed"
    assert len(upstreams) == 3
    third_frame = json.loads(upstreams[2].sent_text[0])
    assert third_frame["previous_response_id"] == new_response_id
