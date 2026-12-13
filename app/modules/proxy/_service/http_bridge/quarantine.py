from __future__ import annotations

import logging
import weakref
from dataclasses import dataclass
from typing import Any

from app.core.clock import clock_for
from app.modules.proxy._service.http_bridge.helpers import _log_http_bridge_event
from app.modules.proxy._service.observability import _hash_identifier
from app.modules.proxy._service.support import (
    _REQUEST_TRANSPORT_HTTP,
    _HTTPBridgeSession,
    _HTTPBridgeSessionKey,
    _WebSocketRequestState,
)
from app.modules.proxy.affinity import _extract_model_class

logger = logging.getLogger("app.modules.proxy.service")

# Quarantine is a bounded, in-memory, session-scoped (never account-scoped)
# marker for HTTP bridge session keys that have proven silent/wedged: a later
# request must not re-attach to them and must take the existing fresh
# session/no-anchor path instead (#1534). It complements — and never replaces
# — the in-flight recovery machinery: the eventless watchdog and bounded
# replay (#1394) recover the request that is currently stuck, the fenced
# durable-anchor clear (#1563) stops a *fully eventless* full-resend anchor
# from being re-injected, and the durable retry circuit backs off in-place
# retries. Quarantine covers what those leave open: the reattached stream
# that delivers response events but never gets ``response.created`` (the
# ``response_event_count == 0`` gates in the stale/eventless detection never
# trip on it), and the repeated-wedge case where consecutive eventless
# timeouts keep rebuilding the same reattach.
_HTTP_BRIDGE_QUARANTINE_TTL_SECONDS = 600.0
_HTTP_BRIDGE_QUARANTINE_EVENTLESS_TIMEOUT_THRESHOLD = 2
_HTTP_BRIDGE_QUARANTINE_MAX_ENTRIES = 1024
_HTTP_BRIDGE_QUARANTINE_OVERFLOW_MAX_ENTRIES = 128
# One maximum retry-circuit cooldown plus one half-open lease.
_HTTP_BRIDGE_QUARANTINE_OVERFLOW_MAX_SECONDS = 1200.0

_HTTP_BRIDGE_QUARANTINE_WEDGED_REATTACH_REASON = "reattach_missing_response_created"
_HTTP_BRIDGE_QUARANTINE_REPEATED_EVENTLESS_REASON = "repeated_eventless_timeout"
# The hard-affinity retry circuit opened on an eventless poison-class failure
# (``stream_incomplete`` / ``stream_idle_timeout``): the anchor it opened on
# must not be re-injected into the probe admitted after the cooldown (#1852).
_HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON = "retry_circuit_poisoned_anchor"


@dataclass(slots=True)
class _HTTPBridgeQuarantineEntry:
    generation: int = 0
    owner_ref: weakref.ReferenceType[_HTTPBridgeSession] | None = None
    local_failure_generation: int = 0
    local_poison_generation: int = 0
    local_poison_until: float = 0.0
    quarantined_until: float = 0.0
    consecutive_eventless_timeouts: int = 0
    last_touched_monotonic: float = 0.0
    reason: str | None = None
    # Generation at the most recent poison arm. Weaker arms during a
    # speculative poison window bump ``generation`` without touching this,
    # so a revocation can still recognize its own arm.
    poison_generation: int = 0
    # The poison classification's OWN deadline. The shared
    # ``quarantined_until`` keeps the session fenced under whatever
    # evidence extended it last, but only a poison arm may extend this
    # one: weaker arms landing near the end of a poison window must not
    # prolong the anchor-is-dead classification indefinitely.
    poison_quarantined_until: float = 0.0
    # A weaker fence that arrived while the poison reason was active: the
    # no-downgrade guard keeps the poison reason, and a later revocation of
    # the poison evidence downgrades to this instead of evicting the entry.
    # The deadline is the weaker arm's own expiry, so a downgrade does not
    # keep serving the disproved poison arm's longer floor.
    suppressed_weaker_reason: str | None = None
    suppressed_weaker_until: float = 0.0
    # Reserve admissions expire at the first arm's deadline even when touched again.
    overflow_until: float | None = None


def _http_bridge_quarantine_registry(
    service: Any,
) -> dict[_HTTPBridgeSessionKey, _HTTPBridgeQuarantineEntry]:
    registry = getattr(service, "_http_bridge_quarantined_keys", None)
    if registry is None:
        registry = {}
        service._http_bridge_quarantined_keys = registry
    return registry


def _http_bridge_local_failure_fence(service: Any) -> int:
    return getattr(service, "_http_bridge_quarantine_sequence", 0)


def _next_http_bridge_quarantine_generation(service: Any) -> int:
    generation = _http_bridge_local_failure_fence(service) + 1
    service._http_bridge_quarantine_sequence = generation
    return generation


def _http_bridge_quarantine_owned_by(
    service: Any, session: _HTTPBridgeSession, entry: _HTTPBridgeQuarantineEntry
) -> bool:
    current = getattr(service, "_http_bridge_sessions", {}).get(session.key)
    if current is not None:
        return current is session
    return entry.owner_ref is not None and entry.owner_ref() is session


def _retain_http_bridge_local_failure(service: Any, entry: _HTTPBridgeQuarantineEntry, cutoff: int, now: float) -> bool:
    """Subtract settled poison while retaining independent local evidence."""
    if entry.local_failure_generation <= cutoff:
        return False
    poison_until = entry.local_poison_until if entry.local_poison_generation > cutoff else 0.0
    weaker_until = entry.suppressed_weaker_until
    weaker_reason = entry.suppressed_weaker_reason
    if entry.reason != _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON:
        return True
    if poison_until <= now:
        entry.local_poison_generation = 0
        entry.local_poison_until = 0.0
    entry.poison_quarantined_until = poison_until
    entry.poison_generation = entry.local_poison_generation if poison_until > now else 0
    if poison_until > now:
        entry.quarantined_until = max(poison_until, weaker_until)
    elif weaker_reason is not None and weaker_until > now:
        entry.reason = weaker_reason
        entry.quarantined_until = weaker_until
        entry.suppressed_weaker_reason = None
        entry.suppressed_weaker_until = 0.0
    else:
        entry.reason = None
        entry.quarantined_until = 0.0
    entry.generation = _next_http_bridge_quarantine_generation(service)
    return entry.quarantined_until > now or entry.consecutive_eventless_timeouts > 0


def _prune_http_bridge_quarantine_registry(
    registry: dict[_HTTPBridgeSessionKey, _HTTPBridgeQuarantineEntry],
    now: float,
) -> None:
    expiry = now - _HTTP_BRIDGE_QUARANTINE_TTL_SECONDS
    for key, entry in list(registry.items()):
        if entry.overflow_until is not None:
            if entry.overflow_until <= now:
                registry.pop(key)
        elif entry.last_touched_monotonic <= expiry and entry.quarantined_until <= now:
            registry.pop(key)


def _admit_http_bridge_quarantine_key(
    registry: dict[_HTTPBridgeSessionKey, _HTTPBridgeQuarantineEntry],
    key: _HTTPBridgeSessionKey,
    now: float,
    *,
    overflow_until: float | None = None,
) -> _HTTPBridgeQuarantineEntry | None:
    """Make room for the exact key without evicting active poison evidence."""
    _prune_http_bridge_quarantine_registry(registry, now)
    entry = registry.get(key)
    if entry is not None:
        return entry
    if len(registry) < _HTTP_BRIDGE_QUARANTINE_MAX_ENTRIES:
        return registry.setdefault(key, _HTTPBridgeQuarantineEntry())
    primary_count = 0
    oldest_evictable = None
    for candidate, entry in registry.items():
        if entry.overflow_until is not None:
            continue
        primary_count += 1
        if entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON and entry.poison_quarantined_until > now:
            continue
        if oldest_evictable is None or entry.last_touched_monotonic < registry[oldest_evictable].last_touched_monotonic:
            oldest_evictable = candidate
    if primary_count < _HTTP_BRIDGE_QUARANTINE_MAX_ENTRIES:
        return registry.setdefault(key, _HTTPBridgeQuarantineEntry())
    if oldest_evictable is not None:
        registry.pop(oldest_evictable)
        return registry.setdefault(key, _HTTPBridgeQuarantineEntry())
    if overflow_until is not None and len(registry) - primary_count < _HTTP_BRIDGE_QUARANTINE_OVERFLOW_MAX_ENTRIES:
        entry = _HTTPBridgeQuarantineEntry(overflow_until=overflow_until)
        registry[key] = entry
        return entry
    return None


def _log_http_bridge_quarantine_admission_rejected(
    session: _HTTPBridgeSession,
    *,
    reason: str,
) -> None:
    """Make a rejected hard-cap admission visible without exposing the key."""
    logger.warning(
        "http_bridge_quarantine event=admission_rejected bridge_kind=%s bridge_key=%s reason=%s",
        session.key.affinity_kind,
        _hash_identifier(session.key.affinity_key),
        reason,
    )


def _revoke_http_bridge_poison_quarantine(
    service: Any,
    key: _HTTPBridgeSessionKey,
    *,
    generation: int | None,
    restore_reason: str | None = None,
    restore_until: float = 0.0,
    local_failure_fence: int | None = None,
    session: _HTTPBridgeSession | None = None,
) -> bool:
    """Remove a poison quarantine whose opening did not survive persistence.

    A strike arms the poison quarantine before its durable write; when the
    returned row shows the lineage was actually reset or opened clean, that
    speculative quarantine would suppress a valid anchor for its full
    deadline. The generation fence removes exactly the entry this strike
    armed: any concurrent re-arm bumps the generation and is preserved.

    When the speculative arm upgraded a weaker quarantine that was active in
    its own right — a wedged reattach or repeated eventless fence — revoking
    the poison evidence must not evict that fence with it: the prior reason
    and deadline are restored instead, since only the poison upgrade is what
    the lost race disproved.
    """
    if generation is None:
        return False
    registry = _http_bridge_quarantine_registry(service)
    entry = registry.get(key)
    if (
        entry is not None
        and entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
        # The poison provenance, not the raw generation: a weaker fence
        # arming during the speculative window bumps the generation while
        # the no-downgrade guard keeps the poison reason, and that must not
        # let disproved poison evidence outlive its revocation.
        and entry.poison_generation == generation
    ):
        if local_failure_fence is not None:
            if session is not None and not _http_bridge_quarantine_owned_by(service, session, entry):
                return False
            if _retain_http_bridge_local_failure(service, entry, local_failure_fence, clock_for(service).monotonic()):
                return False
        entry.poison_quarantined_until = 0.0
        entry.local_poison_generation = 0
        entry.local_poison_until = 0.0
        if (
            entry.suppressed_weaker_reason is not None
            and entry.suppressed_weaker_until > clock_for(service).monotonic()
        ):
            entry.reason = entry.suppressed_weaker_reason
            entry.quarantined_until = entry.suppressed_weaker_until
            entry.suppressed_weaker_reason = None
            entry.suppressed_weaker_until = 0.0
            entry.generation = _next_http_bridge_quarantine_generation(service)
            return True
        if restore_reason is not None and restore_until > clock_for(service).monotonic():
            entry.reason = restore_reason
            entry.quarantined_until = restore_until
            entry.generation = _next_http_bridge_quarantine_generation(service)
            return True
        registry.pop(key, None)
        return True
    return False


def _http_bridge_request_state_wedged_reattach(request_state: _WebSocketRequestState) -> bool:
    """Identify the #1534 wedge shape on a request that is being failed/retired.

    A reattached stream (proxy-injected ``previous_response_id``) whose
    ``response.create`` was sent and that observed upstream response events,
    but whose ``response.created`` was never assigned. This is only evaluated
    when the request is already being failed or its session retired — never
    against a live owned turn — so legitimate long event gaps (for example
    deferred-reasoning streams) can never trip it, and any request whose
    ``response.created`` was observed (``response_id`` or created latency set)
    is excluded by construction.
    """
    return (
        getattr(request_state, "transport", None) == _REQUEST_TRANSPORT_HTTP
        and not getattr(request_state, "skip_request_log", False)
        and getattr(request_state, "proxy_injected_previous_response_id", False)
        and getattr(request_state, "response_create_sent_at", None) is not None
        and getattr(request_state, "response_id", None) is None
        and getattr(request_state, "latency_response_created_ms", None) is None
        and getattr(request_state, "response_event_count", 0) > 0
    )


def _http_bridge_session_key_quarantined(service: Any, key: _HTTPBridgeSessionKey) -> bool:
    registry = _http_bridge_quarantine_registry(service)
    now = clock_for(service).monotonic()
    _prune_http_bridge_quarantine_registry(registry, now)
    entry = registry.get(key)
    return entry is not None and entry.quarantined_until > now


def _http_bridge_session_key_poison_quarantined(service: Any, key: _HTTPBridgeSessionKey) -> bool:
    """Return whether the key is fenced because its anchor was proven dead.

    The registry is shared with the wedged-reattach and repeated-eventless
    quarantines, which fence the *session* and say nothing about the anchor it
    carried. Only the retry circuit's poison quarantine records that the anchor
    itself kept failing, so callers that drop a continuity anchor must ask for
    the reason rather than for an active window: dropping it on either of the
    other two turns a valid delta-only continuation into a context-free
    request.
    """
    registry = _http_bridge_quarantine_registry(service)
    now = clock_for(service).monotonic()
    _prune_http_bridge_quarantine_registry(registry, now)
    entry = registry.get(key)
    return (
        entry is not None
        and entry.quarantined_until > now
        and entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
        # The classification expires on the poison arm's OWN deadline even
        # while weaker evidence keeps the shared session fence alive.
        and entry.poison_quarantined_until > now
    )


def _http_bridge_session_key_has_unretained_poison(service: Any, key: _HTTPBridgeSessionKey) -> bool:
    """Read poison evidence for this key when the registry refused the arm."""
    state = getattr(service, "_http_bridge_retry_circuits", {}).get(key)
    return bool(
        state is not None
        and state.poison_quarantine_unretained
        and not state.poison_anchor_cleared
        and state.owed_poison_detail is not None
    )


def _http_bridge_session_key_has_poisoned_anchor(service: Any, key: _HTTPBridgeSessionKey) -> bool:
    return _http_bridge_session_key_poison_quarantined(service, key) or _http_bridge_session_key_has_unretained_poison(
        service, key
    )


def _http_bridge_quarantine_generation(service: Any, key: _HTTPBridgeSessionKey) -> int | None:
    """Return the active quarantine generation observed for one recovery."""
    registry = _http_bridge_quarantine_registry(service)
    now = clock_for(service).monotonic()
    _prune_http_bridge_quarantine_registry(registry, now)
    entry = registry.get(key)
    if entry is None or entry.quarantined_until <= now:
        return None
    return entry.generation


def _http_bridge_quarantine_clear_fence(service: Any, key: _HTTPBridgeSessionKey) -> int | None:
    """Capture the provenance fence a later completion clear must present.

    Poison entries fence on their poison provenance so a weaker arm during
    the completion's durable awaits cannot block the clear; other entries
    fence on the raw generation. ``None`` records that no entry was present at
    capture, so a quarantine armed afterwards survives the clear.
    """
    registry = _http_bridge_quarantine_registry(service)
    now = clock_for(service).monotonic()
    _prune_http_bridge_quarantine_registry(registry, now)
    entry = registry.get(key)
    if entry is None:
        return None
    if entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON:
        return entry.poison_generation
    return entry.generation


def _quarantine_http_bridge_session(
    service: Any,
    session: _HTTPBridgeSession,
    *,
    reason: str,
    minimum_seconds: float | None = None,
    durable_adoption: bool = False,
) -> bool:
    """Quarantine a bridge session that has proven silent/wedged.

    Session-scoped only: no account-health writes happen here, and the entry
    is bounded by TTL, a registry size cap, and the healthy-completion clear.

    ``durable_adoption`` records a loaded row without granting cleanup
    authority over local failures. Its deadline can be removed independently
    of a newer local poison arm's own deadline.

    ``minimum_seconds`` raises the floor for callers whose suppression window
    is itself bounded elsewhere. The default TTL equals the retry circuit's
    maximum cooldown, so a poison quarantine armed at that cooldown would
    otherwise expire in the same instant the cooldown does, handing the
    poisoned anchor straight back to the request that cooldown was holding.
    """
    now = clock_for(service).monotonic()
    registry = _http_bridge_quarantine_registry(service)
    ttl_seconds = max(_HTTP_BRIDGE_QUARANTINE_TTL_SECONDS, minimum_seconds or 0.0)
    deadline = now + ttl_seconds
    entry = _admit_http_bridge_quarantine_key(
        registry,
        session.key,
        now,
        overflow_until=(
            min(deadline, now + _HTTP_BRIDGE_QUARANTINE_OVERFLOW_MAX_SECONDS)
            if reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
            else None
        ),
    )
    session.quarantined = True
    if entry is None:
        _log_http_bridge_quarantine_admission_rejected(session, reason=reason)
        return False
    if entry.overflow_until is not None:
        deadline = min(deadline, entry.overflow_until)
    already_quarantined = entry.quarantined_until > now
    # Captured before the deadline extension below: a poison arm upgrading
    # over an active weaker fence must stash the weaker's OWN deadline, not
    # the extended one, so a later poison revocation downgrades to exactly
    # the window the weaker evidence earned.
    prior_reason = entry.reason
    prior_quarantined_until = entry.quarantined_until
    entry.generation = _next_http_bridge_quarantine_generation(service)
    if not durable_adoption:
        entry.local_failure_generation = entry.generation
        entry.owner_ref = weakref.ref(session)
        if reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON:
            entry.local_poison_generation = entry.generation
            entry.local_poison_until = max(entry.local_poison_until, deadline)
    elif entry.owner_ref is None and isinstance(session, _HTTPBridgeSession):
        entry.owner_ref = weakref.ref(session)
    entry.quarantined_until = max(entry.quarantined_until, deadline)
    entry.last_touched_monotonic = now
    # The registry holds one entry per key, so a wedged-reattach or
    # repeated-eventless quarantine arriving while a poison quarantine is still
    # active would otherwise overwrite the only record that the anchor was
    # proven dead. Callers that drop a continuity anchor test this reason, and
    # losing it re-attaches the poisoned anchor. The weaker fence still extends
    # the deadline above; it just cannot downgrade the evidence.
    if not (
        entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
        and already_quarantined
        # An expired poison classification no longer outranks the weaker
        # arm: the anchor-is-dead window ended on its own deadline, and
        # the weaker evidence takes the reason normally.
        and entry.poison_quarantined_until > now
        and reason != _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
    ):
        if (
            reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
            and already_quarantined
            and prior_reason is not None
            and prior_reason != _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
        ):
            # The mirror of the weaker-over-poison stash below: the wedged
            # or repeated-eventless fence stands on its own evidence, and a
            # later load disproving the poison episode must downgrade to it
            # instead of evicting the entry and freeing the still-wedged
            # session before its original TTL.
            entry.suppressed_weaker_reason = prior_reason
            entry.suppressed_weaker_until = max(entry.suppressed_weaker_until, prior_quarantined_until)
        entry.reason = reason
        if reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON:
            entry.poison_generation = entry.generation
            entry.poison_quarantined_until = max(entry.poison_quarantined_until, deadline)
    else:
        # The weaker fence stands on its own evidence; record it, with its
        # own expiry, so a later revocation of the poison arm can downgrade
        # to it instead of evicting the entry or serving the disproved
        # arm's longer deadline.
        entry.suppressed_weaker_reason = reason
        entry.suppressed_weaker_until = max(entry.suppressed_weaker_until, deadline)
    if already_quarantined:
        return True
    _log_http_bridge_event(
        "session_quarantined",
        session.key,
        account_id=session.account.id,
        model=session.request_model,
        detail=f"reason={reason}, ttl_seconds={deadline - now:.0f}",
        cache_key_family=session.key.affinity_kind,
        model_class=_extract_model_class(session.request_model) if session.request_model else None,
    )
    return True


def _record_http_bridge_quarantine_wedged_pending(
    service: Any,
    session: _HTTPBridgeSession,
    request_states: Any,
) -> bool:
    """Quarantine the session when a failed/retired pending request proves the wedge shape."""
    if not any(_http_bridge_request_state_wedged_reattach(request_state) for request_state in request_states):
        return False
    _quarantine_http_bridge_session(
        service,
        session,
        reason=_HTTP_BRIDGE_QUARANTINE_WEDGED_REATTACH_REASON,
    )
    return True


def _record_http_bridge_quarantine_eventless_timeout(service: Any, session: _HTTPBridgeSession) -> None:
    """Count a ``missing_response_created_timeout`` retire; quarantine on repeats.

    The first eventless timeout is left to the merged recovery machinery
    (bounded pre-created retry, fenced durable-anchor clear). A second
    consecutive one for the same session key proves that path is also
    rebuilding a wedged attach, so later requests must stop re-attaching.
    """
    now = clock_for(service).monotonic()
    registry = _http_bridge_quarantine_registry(service)
    # Prune before touching the entry: a strike whose TTL already lapsed must
    # not be resurrected into a "consecutive" second strike hours later.
    entry = _admit_http_bridge_quarantine_key(registry, session.key, now)
    if entry is None:
        _log_http_bridge_quarantine_admission_rejected(
            session, reason=_HTTP_BRIDGE_QUARANTINE_REPEATED_EVENTLESS_REASON
        )
        return
    entry.local_failure_generation = _next_http_bridge_quarantine_generation(service)
    if entry.quarantined_until <= now:
        entry.generation = entry.local_failure_generation
    entry.owner_ref = weakref.ref(session)
    entry.consecutive_eventless_timeouts += 1
    entry.last_touched_monotonic = now
    if entry.consecutive_eventless_timeouts < _HTTP_BRIDGE_QUARANTINE_EVENTLESS_TIMEOUT_THRESHOLD:
        return
    _quarantine_http_bridge_session(
        service,
        session,
        reason=_HTTP_BRIDGE_QUARANTINE_REPEATED_EVENTLESS_REASON,
    )


def _clear_http_bridge_quarantine(
    service: Any,
    session: _HTTPBridgeSession,
    *,
    key_generation: int | None,
    local_failure_fence: int | None = None,
    additional_key: _HTTPBridgeSessionKey | None = None,
    additional_key_generation: int | None = None,
    additional_local_failure_fence: int | None = None,
) -> None:
    """A completed response disproves the wedges captured when it settled.

    The early local cutoff protects failures during every completion await.
    The later generation fence authorizes cleanup of adopted durable evidence
    only after settlement and registration succeed. A poison entry fences
    on its own provenance: a weaker arm bumps the raw generation without disproving
    the recovery — and a matched clear downgrades to a concurrent weaker
    fence instead of evicting it.
    """
    registry = _http_bridge_quarantine_registry(service)
    now = clock_for(service).monotonic()

    def clear_fenced(key: _HTTPBridgeSessionKey, captured_generation: int | None, local_cutoff: int | None) -> bool:
        entry = registry.get(key)
        if entry is None:
            return True
        if key == session.key and not _http_bridge_quarantine_owned_by(service, session, entry):
            return False
        if local_cutoff is not None and entry.local_failure_generation > local_cutoff:
            if entry.reason != _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON:
                # A first strike records fresh evidence without rearming an
                # active quarantine. Only clear the older, captured arm.
                if (
                    entry.consecutive_eventless_timeouts == 1
                    and entry.generation <= local_cutoff
                    and entry.generation == captured_generation
                ):
                    registry[key] = _HTTPBridgeQuarantineEntry(
                        generation=entry.local_failure_generation,
                        owner_ref=entry.owner_ref,
                        local_failure_generation=entry.local_failure_generation,
                        consecutive_eventless_timeouts=1,
                        last_touched_monotonic=entry.last_touched_monotonic,
                        overflow_until=entry.overflow_until,
                    )
                    return True
                return False
        if entry.quarantined_until <= now:
            if local_cutoff is None:
                if (
                    captured_generation is None
                    or entry.generation != captured_generation
                    or entry.local_failure_generation > entry.generation
                ):
                    return False
            elif entry.generation > local_cutoff:
                return False
            elif entry.local_failure_generation > local_cutoff:
                if entry.consecutive_eventless_timeouts > 0:
                    registry[key] = _HTTPBridgeQuarantineEntry(
                        generation=entry.local_failure_generation,
                        owner_ref=entry.owner_ref,
                        local_failure_generation=entry.local_failure_generation,
                        consecutive_eventless_timeouts=entry.consecutive_eventless_timeouts,
                        last_touched_monotonic=entry.last_touched_monotonic,
                        overflow_until=entry.overflow_until,
                    )
                    return True
                return False
            registry.pop(key, None)
            return True
        fence_generation = (
            entry.poison_generation
            if entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
            else entry.generation
        )
        if captured_generation is None or fence_generation != captured_generation:
            return False
        if local_cutoff is not None and _retain_http_bridge_local_failure(service, entry, local_cutoff, now):
            return entry.quarantined_until <= now
        if (
            entry.reason == _HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON
            and entry.suppressed_weaker_reason is not None
            and entry.suppressed_weaker_until > now
        ):
            # The concurrent weaker fence stands on its own evidence:
            # downgrade to it instead of evicting the entry with the
            # disproved poison classification.
            entry.local_poison_generation = 0
            entry.local_poison_until = 0.0
            entry.poison_quarantined_until = 0.0
            entry.reason = entry.suppressed_weaker_reason
            entry.quarantined_until = entry.suppressed_weaker_until
            entry.suppressed_weaker_reason = None
            entry.suppressed_weaker_until = 0.0
            entry.generation = _next_http_bridge_quarantine_generation(service)
            return False
        registry.pop(key, None)
        _log_http_bridge_event(
            "session_quarantine_cleared",
            key,
            account_id=session.account.id,
            model=session.request_model,
            detail=f"reason={entry.reason}",
            cache_key_family=key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        return True

    origin_cutoff = (
        additional_local_failure_fence if additional_local_failure_fence is not None else additional_key_generation
    )
    if additional_key == session.key:
        key_generation = additional_key_generation
        local_failure_fence = origin_cutoff
    if clear_fenced(session.key, key_generation, local_failure_fence):
        session.quarantined = False
    if additional_key is not None and additional_key != session.key:
        clear_fenced(additional_key, additional_key_generation, origin_cutoff)
