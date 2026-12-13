from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.dependencies import get_proxy_service_for_app
from app.modules.proxy._service.http_bridge import quarantine, upstream_events
from tests.integration.http_quarantine_fixtures import arm, complete, seed_durable_poison
from tests.integration.http_quarantine_fixtures import quarantine_clock as quarantine_clock
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions as cleanup_http_bridge_sessions,  # noqa: F401
)
from tests.integration.test_http_responses_bridge import promotion_transport as promotion_transport

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["none", "weaker", "poison", "first-strike"])
@pytest.mark.parametrize("retry_load", [False, True], ids=["preload", "failed-load-retry"])
@pytest.mark.parametrize("outcome", ["success", "settle-failure", "alias-failure"])
async def test_completion_separates_local_failure_from_durable_adoption(
    async_client, app_instance, promotion_transport, monkeypatch, evidence, retry_load, outcome
):
    service = get_proxy_service_for_app(app_instance)
    lookup = service._durable_bridge.lookup_retry_circuit
    clear = service._durable_bridge.clear_retry_circuit
    register = service._register_http_bridge_previous_response_id
    process = service._process_http_bridge_upstream_text
    completing = None
    original = None
    lookups = 0
    seeded = False
    registered = False
    settled = False

    async def track(session, text, *args, **kwargs):
        nonlocal completing, original
        completing = session if json.loads(text).get("type") == "response.completed" else None
        if completing is not None:
            original = session
        try:
            return await process(session, text, *args, **kwargs)
        finally:
            completing = None

    async def load(**kwargs):
        nonlocal lookups, seeded
        if completing is not None:
            lookups += 1
            if not seeded:
                seeded = True
                assert completing.key.strength == "hard"
                await seed_durable_poison(service, **kwargs)
                if retry_load and evidence == "poison":
                    # A sibling load can adopt the persisted row before the
                    # local arm. Pin that ordering for the failed-load case.
                    quarantine._quarantine_http_bridge_session(
                        service,
                        completing,
                        reason="retry_circuit_poisoned_anchor",
                        minimum_seconds=1_500.0,
                        durable_adoption=True,
                    )
                if evidence != "none":
                    arm(service, completing, evidence)
                if retry_load:
                    raise RuntimeError("injected first durable lookup failure")
        return await lookup(**kwargs)

    async def settle(**kwargs):
        nonlocal settled
        if completing is not None:
            settled = True
            if outcome == "settle-failure":
                raise RuntimeError("injected durable settlement failure")
        return await clear(**kwargs)

    async def registration(session, *args, **kwargs):
        nonlocal registered
        if completing is not None:
            registered = True
            if outcome == "alias-failure":
                return False
        return await register(session, *args, **kwargs)

    monkeypatch.setattr(service, "_process_http_bridge_upstream_text", track)
    monkeypatch.setattr(service._durable_bridge, "lookup_retry_circuit", load)
    monkeypatch.setattr(service._durable_bridge, "clear_retry_circuit", settle)
    monkeypatch.setattr(service, "_register_http_bridge_previous_response_id", registration)
    await complete(async_client, session_id="quarantine-provenance")
    assert seeded and settled and registered
    assert lookups >= 2
    assert original is not None
    entry = quarantine._http_bridge_quarantine_registry(service).get(original.key)
    if outcome != "success":
        assert entry is not None
        assert quarantine._http_bridge_session_key_poison_quarantined(service, original.key) is True
        return
    if evidence == "none":
        assert entry is None
        assert original.quarantined is False
    elif evidence == "first-strike":
        assert entry is not None
        assert entry.consecutive_eventless_timeouts == 1
        assert entry.quarantined_until == 0.0
        assert quarantine._http_bridge_session_key_poison_quarantined(service, original.key) is False
        assert original.quarantined is False
        quarantine._record_http_bridge_quarantine_eventless_timeout(service, original)
        assert entry.consecutive_eventless_timeouts == 2
        assert quarantine._http_bridge_session_key_quarantined(service, original.key) is True
    else:
        assert entry is not None
        assert entry.reason == (
            "retry_circuit_poisoned_anchor" if evidence == "poison" else "reattach_missing_response_created"
        )
        assert entry.quarantined_until == 700.0
        assert entry.poison_quarantined_until == (700.0 if evidence == "poison" else 0.0)
        assert original.quarantined is True


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["poison", "first-strike", "weaker"])
@pytest.mark.parametrize("registered_owner", [False, True], ids=["detached", "registered"])
async def test_predecessor_completion_preserves_replacement_evidence(
    async_client, app_instance, promotion_transport, monkeypatch, evidence, registered_owner
):
    service = get_proxy_service_for_app(app_instance)
    process = service._process_http_bridge_upstream_text
    register = service._register_http_bridge_previous_response_id
    replacement = None
    old_generation = None
    expected_generation = None
    original = None

    async def track(session, text, *args, **kwargs):
        nonlocal old_generation, original
        if json.loads(text).get("type") == "response.completed":
            original = session
            quarantine._quarantine_http_bridge_session(service, session, reason="retry_circuit_poisoned_anchor")
            old_generation = quarantine._http_bridge_quarantine_registry(service)[session.key].generation
        return await process(session, text, *args, **kwargs)

    async def replace_owner(session, *args, **kwargs):
        nonlocal replacement, expected_generation
        result = await register(session, *args, **kwargs)
        replacement = replace(session)
        quarantine._http_bridge_quarantine_registry(service).pop(session.key, None)
        if registered_owner:
            service._http_bridge_sessions[session.key] = replacement
        else:
            service._http_bridge_sessions.pop(session.key, None)
        arm(service, replacement, evidence)
        expected_generation = quarantine._http_bridge_quarantine_registry(service)[session.key].generation
        return result

    monkeypatch.setattr(service, "_process_http_bridge_upstream_text", track)
    monkeypatch.setattr(service, "_register_http_bridge_previous_response_id", replace_owner)
    try:
        await complete(async_client)
        assert replacement is not None and original is not None
        entry = quarantine._http_bridge_quarantine_registry(service).get(replacement.key)
        assert entry is not None
        assert entry.generation == expected_generation
        assert old_generation is not None
        assert expected_generation > old_generation
        assert replacement.quarantined is True
        if evidence == "first-strike":
            assert entry.consecutive_eventless_timeouts == 1
        else:
            assert quarantine._http_bridge_session_key_quarantined(service, replacement.key) is True
    finally:
        if original is not None:
            service._http_bridge_sessions[original.key] = original


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["detached-predecessor", "weak-successor", "canonical-successor"])
async def test_completion_applies_explicit_fence_only_for_the_quarantine_owner(
    async_client, app_instance, promotion_transport, monkeypatch, owner
):
    service = get_proxy_service_for_app(app_instance)
    process = service._process_http_bridge_upstream_text
    register = service._register_http_bridge_previous_response_id
    clear = upstream_events._clear_http_bridge_quarantine
    registry = quarantine._http_bridge_quarantine_registry(service)
    predecessor = successor = entry = None
    observed_generation = None

    async def arrange_evidence(session, text, *args, **kwargs):
        nonlocal predecessor, successor, entry
        if json.loads(text).get("type") == "response.completed":
            # Replace an expired strike before completion captures either
            # fence. Both fences match the new entry, so identity must decide.
            predecessor = session
            arm(service, session, "first-strike")
            evicted_generation = registry[session.key].generation
            quarantine._prune_http_bridge_quarantine_registry(
                registry, 101.0 + quarantine._HTTP_BRIDGE_QUARANTINE_TTL_SECONDS
            )
            assert session.key not in registry
            successor = replace(session)
            entry_owner = successor if owner == "weak-successor" else session
            arm(service, entry_owner, "weaker")
            entry = registry[session.key]
            assert entry.generation > evicted_generation
            assert entry.owner_ref is not None and entry.owner_ref() is entry_owner
        return await process(session, text, *args, **kwargs)

    async def detach_after_registration(session, *args, **kwargs):
        assert await register(session, *args, **kwargs)
        assert session is predecessor
        async with service._http_bridge_lock:
            assert service._detach_http_bridge_session_locked(session.key, expected_session=session) is session
            if owner == "canonical-successor":
                assert successor is not None
                service._http_bridge_sessions[session.key] = successor
        return True

    def observe_clear(proxy, session, *, key_generation, **kwargs):
        nonlocal observed_generation
        assert session is predecessor
        assert entry is not None
        assert service._http_bridge_detached_sessions[id(session)] is session
        assert service._http_bridge_sessions.get(session.key) is (successor if owner == "canonical-successor" else None)
        assert key_generation == entry.generation
        assert kwargs["local_failure_fence"] >= entry.local_failure_generation
        observed_generation = key_generation
        clear(proxy, session, key_generation=key_generation, **kwargs)

    monkeypatch.setattr(service, "_process_http_bridge_upstream_text", arrange_evidence)
    monkeypatch.setattr(service, "_register_http_bridge_previous_response_id", detach_after_registration)
    monkeypatch.setattr(upstream_events, "_clear_http_bridge_quarantine", observe_clear)

    await complete(async_client)
    assert predecessor is not None and entry is not None
    assert observed_generation == entry.generation
    if owner == "detached-predecessor":
        assert predecessor.key not in registry
        assert not predecessor.quarantined
    else:
        assert registry[predecessor.key] is entry
        assert entry.quarantined_until == 700.0
