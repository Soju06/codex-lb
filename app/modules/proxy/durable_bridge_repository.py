from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import Any, cast

from sqlalchemy import Row, and_, case, delete, exists, func, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.time import naive_utc_to_epoch, to_utc_naive, utcnow
from app.db.models import (
    HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2,
    HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
    HTTP_BRIDGE_TERMINAL_APPEND_PHASE_APPENDED,
    HTTP_BRIDGE_TERMINAL_APPEND_PHASE_PENDING,
    HTTP_BRIDGE_TERMINAL_APPEND_PHASE_SETTLED,
    Account,
    HttpBridgeOperationEvent,
    HttpBridgeOperationEventChunk,
    HttpBridgeOperationRecord,
    HttpBridgeRecoveryAttemptRecord,
    HttpBridgeRecoveryAttemptState,
    HttpBridgeRetryCircuit,
    HttpBridgeSessionAlias,
    HttpBridgeSessionRecord,
    HttpBridgeSessionState,
)
from app.db.session import sqlite_writer_section
from app.modules.proxy.account_eligibility import HARD_OWNER_UNAVAILABLE_STATUSES
from app.modules.proxy.affinity import _is_synthesized_turn_state
from app.modules.proxy.continuity import (
    HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KEY_PREFIX,
    HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KIND,
    HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_REBINDABLE_KINDS,
    is_http_bridge_account_neutral_replay,
    resolve_required_account_id,
)
from app.modules.proxy.durable_bridge_transcript_codec import (
    DURABLE_BRIDGE_TRANSCRIPT_MAX_EVENTS,
    DurableBridgeTranscriptDecodeError,
    decode_durable_bridge_transcript_chunk,
    encode_durable_bridge_transcript_chunk,
)

_ANONYMOUS_API_KEY_SCOPE = "__anonymous__"
REQUIRED_DURABLE_BRIDGE_TABLES = (
    "http_bridge_sessions",
    "http_bridge_session_aliases",
    "http_bridge_retry_circuits",
    "http_bridge_recovery_attempts",
    "http_bridge_operations",
    "http_bridge_operation_events",
    "http_bridge_operation_event_chunks",
)
DURABLE_BRIDGE_RETRY_CIRCUIT_STATE_TTL_SECONDS = 3600.0
# Mirrors the HTTP bridge retry circuit's abandonment tombstone detail; the
# scheduled purge preserves such rows until the bridge-retention cutoff.
_RETRY_CIRCUIT_ABANDONED_TOMBSTONE_DETAIL = "anchor_abandoned"
DURABLE_BRIDGE_OPERATION_SPOOL_PURGE_BATCH_SIZE = 50
_PURGE_CLOSED_BATCH_SIZE = 500
# Marks a retirement taken on the request path rather than by the sweep.
# The sweep writes the global timestamp form instead; both read as retired.
_REQUEST_PATH_ABANDONMENT_SCOPE = "request_path"
# Claim retry budget: insert races and epoch-CAS losses re-read and retry;
# each round has a winner, so a small budget converges under any realistic
# same-row claim contention.
_CLAIM_CAS_ATTEMPTS = 5
_SESSION_ID_LOOKUP_CHUNK_SIZE = 500
# Keep expanding ``IN`` predicates below the smallest supported SQLite bind
# budget.  The bridge heartbeat can collect IDs from every pending request and
# event-spool context, so the caller's protection snapshot is not inherently
# bounded by this repository's batch size.
_PROTECTED_OPERATION_ID_SAFE_LIMIT = _SESSION_ID_LOOKUP_CHUNK_SIZE
# An oversized protection snapshot is scanned in small maintenance slices. The
# coordinator resumes from the returned keyset cursor on the next heartbeat so
# a large protected prefix cannot hold the SQLite writer section indefinitely.
_PROTECTED_OPERATION_SCAN_BUDGET = 128
_ABANDONMENT_LOG_AGE_CAP_SECONDS = 30 * 24 * 60 * 60
# Operation states that publish a final upstream outcome. ``abandoned`` is a
# duplicate-suppression fence rather than an outcome and is handled separately.
_HTTP_BRIDGE_TERMINAL_OPERATION_STATES = frozenset({"completed", "incomplete", "failed"})
# A terminal transcript outcome was already recorded for this dispatch, so a
# second terminal append must not rewrite it.
_HTTP_BRIDGE_TERMINAL_APPEND_RECORDED_PHASES = frozenset(
    {HTTP_BRIDGE_TERMINAL_APPEND_PHASE_APPENDED, HTTP_BRIDGE_TERMINAL_APPEND_PHASE_SETTLED}
)


# Sentinel: rebind continuity clears without an anchor fence (legacy callers).
REBIND_ANCHOR_UNFENCED: object = object()


class DurableBridgeAliasRegistration(StrEnum):
    REGISTERED = "registered"
    OWNER_FENCED = "owner_fenced"
    ALIAS_PROTECTED = "alias_protected"


@dataclass(frozen=True, slots=True)
class DurableBridgeAliasRegistrationReceipt:
    """Rollback data for a continuity alias published before dispatch."""

    status: DurableBridgeAliasRegistration
    session_id: str
    api_key_scope: str
    alias_kind: str
    alias_value: str
    instance_id: str
    owner_epoch: int
    previous_alias_session_id: str | None
    previous_alias_owner_epoch: int | None
    previous_alias_account_id: str | None
    previous_latest_turn_state: str | None


def durable_bridge_api_key_scope(api_key_id: str | None) -> str:
    if api_key_id is None:
        return _ANONYMOUS_API_KEY_SCOPE
    stripped = api_key_id.strip()
    return stripped or _ANONYMOUS_API_KEY_SCOPE


def durable_bridge_hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def durable_bridge_operation_fingerprint(*, api_key_scope: str, request_text: str) -> str:
    """Hash the logical turn together with its authorization namespace."""
    return durable_bridge_hash(f"{api_key_scope}:{request_text}")


def durable_bridge_operation_id(session_id: str, request_fingerprint: str) -> str:
    """Derive a stable, non-secret operation key for a continuity-bound turn."""
    return f"op_{durable_bridge_hash(f'{session_id}:{request_fingerprint}')[:64]}"


def _encode_pending_tool_calls(response_id: str, value: Mapping[str, str] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(
        {"response_id": response_id, "calls": dict(sorted(value.items()))},
        separators=(",", ":"),
    )


def _decode_pending_tool_calls(response_id: str | None, value: str | None) -> dict[str, str] | None:
    if response_id is None or value is None:
        return None
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("response_id") != response_id:
        return None
    calls = payload.get("calls")
    if not isinstance(calls, dict):
        return None
    result: dict[str, str] = {}
    for call_id, call_type in calls.items():
        if not isinstance(call_id, str) or not call_id.strip():
            return None
        if not isinstance(call_type, str) or not call_type.strip():
            return None
        result[call_id] = call_type
    return result


@dataclass(frozen=True, slots=True)
class DurableBridgeSessionSnapshot:
    id: str
    session_key_kind: str
    session_key_value: str
    session_key_hash: str
    api_key_scope: str
    owner_instance_id: str | None
    owner_epoch: int
    lease_expires_at: datetime | None
    state: HttpBridgeSessionState
    account_id: str | None
    model: str | None
    service_tier: str | None
    latest_turn_state: str | None
    latest_response_id: str | None
    latest_input_item_count: int | None
    latest_input_full_fingerprint: str | None
    last_seen_at: datetime
    closed_at: datetime | None
    latest_pending_tool_calls: dict[str, str] | None = None
    owner_process_epoch: str | None = None
    # True once a writer retired this row's continuity owner. Readers must
    # treat ``account_id`` as absent and may use ``abandoned_account_id`` only
    # as exclusion evidence, never as a routing target.
    continuity_abandoned: bool = False
    abandoned_account_id: str | None = None


@dataclass(frozen=True, slots=True)
class DurableBridgeRetryCircuitSnapshot:
    session_key_kind: str
    session_key_hash: str
    api_key_scope: str
    consecutive_failures: int
    cooldown_until_epoch: float
    last_detail: str | None
    updated_at_epoch: float
    admission_generation: int


@dataclass(frozen=True, slots=True)
class DurableBridgeRecoveryAttemptSnapshot:
    session_id: str
    request_fingerprint: str
    request_id: str
    account_id: str | None
    model: str | None
    replay_safe: bool
    state: HttpBridgeRecoveryAttemptState
    response_id: str | None


@dataclass(frozen=True, slots=True)
class DurableBridgeOperationSnapshot:
    operation_id: str
    session_id: str
    request_fingerprint: str
    account_id: str | None
    model: str | None
    parent_response_id: str | None
    state: str
    response_id: str | None
    recovery_dispatch_count: int = 0
    # Durable claim token written by the complete-transcript recovery rebind.
    # ``rollback_operation_before_dispatch`` requires it when supplied so
    # compensation is fenced to the recovery attempt that actually committed.
    rebind_claim_id: str | None = None
    request_text: str | None = None
    event_spool_complete: bool = True
    transcript_version: int = 0
    response_output_items_json: str | None = None
    response_output_items_complete: bool = False
    response_replay_input_json: str | None = None
    response_replay_input_complete: bool = False
    # Number of conversation turns represented by the self-contained replay
    # snapshot.  A synthetic snapshot turn may embed many older turns.
    response_replay_input_turn_count: int = 0
    created: bool = False
    rebound: bool = False
    rebound_from_session_id: str | None = None
    rebound_from_account_id: str | None = None
    rebound_from_model: str | None = None
    rebound_from_parent_response_id: str | None = None
    # Pre-rebind request body. A complete-transcript rollback restores this
    # body together with the rebound identities so a refunded generation
    # cannot re-dispatch the recovery replay text.
    rebound_from_request_text: str | None = None


@dataclass(frozen=True, slots=True)
class DurableBridgeOperationAbandonment:
    """Low-cardinality evidence for one operation abandoned by maintenance."""

    source_state: str
    age_seconds: float
    owner_lease_outcome: str
    session_hash: str


@dataclass(frozen=True, slots=True)
class DurableBridgeOperationAbandonmentScanCursor:
    """Keyset position for the next oversized-protection maintenance slice."""

    updated_at: datetime
    operation_id: str


@dataclass(frozen=True, slots=True)
class DurableBridgeOperationAbandonmentSweep:
    """Abandonments plus the cursor needed to continue a bounded sweep."""

    abandonments: tuple[DurableBridgeOperationAbandonment, ...]
    next_cursor: DurableBridgeOperationAbandonmentScanCursor | None


@dataclass(frozen=True, slots=True)
class DurableBridgeTranscriptTurn:
    operation: DurableBridgeOperationSnapshot
    events: tuple[str, ...]
    response_output_items_json: str = "[]"
    # A replay snapshot already contains the operation's terminal output in
    # its canonical input list.  Keep that fact on the synthetic turn so the
    # replay builder does not append the same output a second time when the
    # client resends it as the continuation prefix.
    replay_input_includes_response_output: bool = False
    represented_turn_count: int = 1


class DurableBridgeTranscriptRejected:
    """Sentinel: a durable chain exists but a recovery control rejected it.

    ``get_complete_transcript`` returns this instead of ``None`` when the
    anchor resolves to a completed operation whose chain cannot be replayed
    (cycle, over-bound, unprovable depth, or an incomplete snapshot). The
    recovery reader treats it as distinct from a genuinely absent legacy
    transcript (``None``): a rejected chain MUST NOT fall back to the
    client's unanchored root input, because the durable reader declined to
    replay the very history the client root would replace.
    """


DURABLE_BRIDGE_TRANSCRIPT_REJECTED = DurableBridgeTranscriptRejected()


@dataclass(frozen=True, slots=True)
class DurableBridgeOperationEventInput:
    operation_id: str
    session_id: str
    instance_id: str
    owner_epoch: int
    event_text: str


@dataclass(frozen=True, slots=True)
class DurableBridgeOperationPurgeBatchResult:
    selected_operations: int
    deleted_operations: int


class DurableBridgeClaimSupersededError(RuntimeError):
    """Raised when an in-flight bridge claim is superseded before commit."""


class DurableBridgeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _commit_writer_section(self) -> None:
        async with sqlite_writer_section():
            await self._session.commit()

    async def _delete_operation_spool_material(self, operation_ids: Sequence[str]) -> None:
        if not operation_ids:
            return
        await self._session.execute(
            delete(HttpBridgeOperationEvent).where(HttpBridgeOperationEvent.operation_id.in_(operation_ids))
        )
        await self._session.execute(
            delete(HttpBridgeOperationEventChunk).where(HttpBridgeOperationEventChunk.operation_id.in_(operation_ids))
        )

    async def _operation_has_spool_material(self, operation_id: str) -> bool:
        legacy_event = await self._session.scalar(
            select(HttpBridgeOperationEvent.event_id)
            .where(HttpBridgeOperationEvent.operation_id == operation_id)
            .limit(1)
        )
        if legacy_event is not None:
            return True
        chunk_sequence = await self._session.scalar(
            select(HttpBridgeOperationEventChunk.first_sequence_number)
            .where(HttpBridgeOperationEventChunk.operation_id == operation_id)
            .limit(1)
        )
        return chunk_sequence is not None

    async def _operation_has_legacy_events(self, operation_id: str) -> bool:
        event_id = await self._session.scalar(
            select(HttpBridgeOperationEvent.event_id)
            .where(HttpBridgeOperationEvent.operation_id == operation_id)
            .limit(1)
        )
        return event_id is not None

    async def _lock_operation_for_chunk_append(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        expected_recovery_dispatch_count: int | None = None,
    ) -> tuple[HttpBridgeOperationRecord, bool] | None:
        owner_exists = await self._session.scalar(
            select(HttpBridgeSessionRecord.id)
            .where(
                HttpBridgeSessionRecord.id == session_id,
                HttpBridgeSessionRecord.owner_instance_id == instance_id,
                HttpBridgeSessionRecord.owner_epoch == owner_epoch,
            )
            .with_for_update()
        )
        operation_statement = select(HttpBridgeOperationRecord).where(
            HttpBridgeOperationRecord.operation_id == operation_id,
            HttpBridgeOperationRecord.session_id == session_id,
        )
        if expected_recovery_dispatch_count is not None:
            operation_statement = operation_statement.where(
                HttpBridgeOperationRecord.recovery_dispatch_count == expected_recovery_dispatch_count
            )
        operation = await self._session.scalar(operation_statement.with_for_update())
        # ``abandoned`` is a terminal duplicate-suppression fence that the
        # maintenance sweep applies without clearing session ownership, so the
        # original owner still passes the instance/epoch fence above. Refuse
        # the lock like the rows_v1 writers do; otherwise a late terminal chunk
        # rewrites ``state`` and a late batch grows the abandoned spool.
        if owner_exists is None or operation is None or operation.state == "abandoned":
            await self._session.rollback()
            return None
        # This dispatch already recorded a terminal transcript outcome (an
        # append committed, or a fallback settlement published it), so the row
        # is final: refuse the lock rather than let a duplicate or late
        # terminal write rewrite it. The predicate is the dedicated phase
        # marker, never ``event_spool_complete`` — an ordinary operation is
        # ``state = completed`` with an incomplete spool for the whole window
        # in which its terminal append runs, because the relay publishes the
        # operation state before appending.
        if operation.terminal_append_phase in _HTTP_BRIDGE_TERMINAL_APPEND_RECORDED_PHASES:
            return operation, False
        if operation.spool_format == HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2:
            if await self._operation_has_legacy_events(operation_id):
                return operation, False
            return operation, True
        if operation.spool_format != HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1:
            return operation, False
        if int(operation.event_bytes or 0) != 0 or await self._operation_has_spool_material(operation_id):
            return operation, False
        return operation, True

    async def _next_operation_chunk_sequence(self, operation_id: str) -> int:
        latest = (
            await self._session.execute(
                select(
                    HttpBridgeOperationEventChunk.first_sequence_number,
                    HttpBridgeOperationEventChunk.event_count,
                )
                .where(HttpBridgeOperationEventChunk.operation_id == operation_id)
                .order_by(HttpBridgeOperationEventChunk.first_sequence_number.desc())
                .limit(1)
            )
        ).one_or_none()
        if latest is None:
            return 1
        first_sequence_number, event_count = latest
        return int(first_sequence_number) + int(event_count)

    async def _chunk_append_owner_exists(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
    ) -> bool:
        return (
            await self._session.scalar(
                select(HttpBridgeSessionRecord.id).where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
            )
        ) is not None

    async def _chunk_append_preflight_allows_encoding(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        event_bytes: int,
        event_count: int,
        max_bytes: int,
    ) -> bool:
        if not await self._chunk_append_owner_exists(
            session_id=session_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
        ):
            return False
        current_event_bytes = await self._session.scalar(
            select(HttpBridgeOperationRecord.event_bytes).where(
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
            )
        )
        if current_event_bytes is None:
            return False
        first_sequence_number = await self._next_operation_chunk_sequence(operation_id)
        return (
            int(current_event_bytes) + event_bytes <= max_bytes
            and first_sequence_number - 1 + event_count <= DURABLE_BRIDGE_TRANSCRIPT_MAX_EVENTS
        )

    async def get_session(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = select(HttpBridgeSessionRecord).where(
            HttpBridgeSessionRecord.session_key_kind == session_key_kind,
            HttpBridgeSessionRecord.session_key_hash == durable_bridge_hash(session_key_value),
            HttpBridgeSessionRecord.api_key_scope == api_key_scope,
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def get_retry_circuit(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
    ) -> DurableBridgeRetryCircuitSnapshot | None:
        result = await self._session.execute(
            select(HttpBridgeRetryCircuit).where(
                HttpBridgeRetryCircuit.session_key_kind == session_key_kind,
                HttpBridgeRetryCircuit.session_key_hash == durable_bridge_hash(session_key_value),
                HttpBridgeRetryCircuit.api_key_scope == api_key_scope,
            )
        )
        return _to_retry_circuit_snapshot(result.scalar_one_or_none())

    async def upsert_retry_circuit(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        consecutive_failures: int,
        cooldown_until_epoch: float,
        last_detail: str | None,
        updated_at_epoch: float,
        base_updated_at_epoch: float = 0.0,
        failure_threshold: int = 1,
        poison_sticky_threshold: int | None = None,
        conflict_cooldown_until_epoch: float | None = None,
        base_backoff_seconds: float = 60.0,
        max_backoff_seconds: float = 600.0,
        clean_close_max_backoff_seconds: float = 30.0,
    ) -> None:
        sticky_threshold = poison_sticky_threshold if poison_sticky_threshold is not None else failure_threshold
        values = {
            "session_key_kind": session_key_kind,
            "session_key_hash": durable_bridge_hash(session_key_value),
            "api_key_scope": api_key_scope,
            "consecutive_failures": consecutive_failures,
            "cooldown_until_epoch": cooldown_until_epoch,
            "last_detail": last_detail,
            "updated_at_epoch": updated_at_epoch,
        }
        threshold = max(1, failure_threshold)
        cooldown_floor = (
            max(0.0, conflict_cooldown_until_epoch)
            if conflict_cooldown_until_epoch is not None
            else max(0.0, cooldown_until_epoch)
        )
        # A reset starts a new failure lineage. Never carry the incoming
        # cooldown into that fresh lineage, even when the threshold is one.
        base_backoff = max(0.001, base_backoff_seconds)
        max_backoff = max(base_backoff, max_backoff_seconds)
        clean_close_max_backoff = max(0.001, clean_close_max_backoff_seconds)

        def cooldown_for_failure_count(failure_count: Any, last_detail: Any) -> Any:
            regular_cooldown = case(
                (failure_count < threshold, 0.0),
                (failure_count == threshold, base_backoff),
                (failure_count == threshold + 1, min(max_backoff, base_backoff * 2.0)),
                (failure_count == threshold + 2, min(max_backoff, base_backoff * 4.0)),
                else_=max_backoff,
            )
            clean_cooldown = case(
                (failure_count < threshold, 0.0),
                else_=clean_close_max_backoff,
            )
            return case((last_detail == "clean_close", clean_cooldown), else_=regular_cooldown)

        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            insert_statement = pg_insert(HttpBridgeRetryCircuit).values(**values)
            excluded = insert_statement.excluded
            # ``updated_at_epoch`` is an observation timestamp, not a
            # concurrency version. Equality with the loaded base is the CAS
            # match, even when a replica's wall clock lags it; the failure
            # count guard still rejects an older snapshot that was loaded
            # from the same row after a newer failure had already been
            # merged. Every base-mismatched write is stale — its episode was
            # settled, replaced, or outrun while the write waited — and
            # drops, leaving the row byte-identical so in-flight fences and
            # bases stay valid; the writer reconciles from the returned row.
            # Wall-clock recency cannot stand in for lineage: a delayed
            # write always carries a newer timestamp than the base it
            # loaded, so admitting "newer than base" writes would merge a
            # finished episode's count into whatever lineage owns the row
            # now, including a reset row another replica has already
            # re-struck. A concurrent same-lineage strike that loses this
            # race undercounts by exactly its own strike, which is the
            # accepted direction: the circuit opens at most one failure
            # later, and a stale count can never reopen a settled episode's
            # cooldown against a fresh lineage.
            failure_from_current_row = and_(
                HttpBridgeRetryCircuit.updated_at_epoch == base_updated_at_epoch,
                excluded.consecutive_failures >= HttpBridgeRetryCircuit.consecutive_failures,
            )
            # An at-threshold poison detail is sticky against non-poison
            # strikes: the row is the cross-replica record that a poisoned
            # anchor's clear is still owed, and letting a clean probe
            # failure overwrite it would strand that debt for every worker.
            # Only a reset/settle (which rewrites the row wholesale) or
            # another poison-class strike may change it.
            sticky_poison_detail = and_(
                HttpBridgeRetryCircuit.last_detail.in_(
                    ("stream_incomplete", "stream_idle_timeout", "bridge_eventless_timeout")
                ),
                # The effective anchor-poison threshold, not the circuit
                # threshold: a configured threshold of one authorizes the
                # abandonment at the first poison strike, and its failed
                # clear leaves a one-failure debt this predicate must keep.
                HttpBridgeRetryCircuit.consecutive_failures >= sticky_threshold,
                excluded.last_detail.notin_(("stream_incomplete", "stream_idle_timeout", "bridge_eventless_timeout")),
            )
            # An abandonment tombstone is sticky against every strike
            # detail: continuity is already gone, the tombstone is what
            # fails anchorless deltas closed on every replica, and only the
            # fenced settle/supersede paths — a completion establishing
            # fresh continuity — may rewrite it.
            # NULL-safe: a NULL detail must make this term FALSE (so its
            # negation stays TRUE), not NULL — three-valued logic would
            # otherwise freeze the detail of every reset row.
            sticky_tombstone = and_(
                HttpBridgeRetryCircuit.last_detail.is_not(None),
                HttpBridgeRetryCircuit.last_detail == _RETRY_CIRCUIT_ABANDONED_TOMBSTONE_DETAIL,
            )
            conflict_failures = case(
                (
                    failure_from_current_row,
                    func.greatest(
                        HttpBridgeRetryCircuit.consecutive_failures + 1,
                        excluded.consecutive_failures,
                    ),
                ),
                else_=HttpBridgeRetryCircuit.consecutive_failures,
            )
            merged_updated_at = func.greatest(
                HttpBridgeRetryCircuit.updated_at_epoch,
                excluded.updated_at_epoch,
            )
            merged_cooldown = case(
                (
                    conflict_failures >= threshold,
                    func.greatest(
                        cooldown_floor,
                        merged_updated_at + cooldown_for_failure_count(conflict_failures, excluded.last_detail),
                    ),
                ),
                else_=0.0,
            )
            statement = insert_statement.on_conflict_do_update(
                index_elements=[
                    HttpBridgeRetryCircuit.session_key_kind,
                    HttpBridgeRetryCircuit.session_key_hash,
                    HttpBridgeRetryCircuit.api_key_scope,
                ],
                set_={
                    "consecutive_failures": conflict_failures,
                    "cooldown_until_epoch": case(
                        (
                            failure_from_current_row,
                            func.greatest(
                                HttpBridgeRetryCircuit.cooldown_until_epoch,
                                excluded.cooldown_until_epoch,
                                merged_cooldown,
                            ),
                        ),
                        else_=HttpBridgeRetryCircuit.cooldown_until_epoch,
                    ),
                    "last_detail": case(
                        (
                            and_(failure_from_current_row, ~sticky_poison_detail, ~sticky_tombstone),
                            excluded.last_detail,
                        ),
                        else_=HttpBridgeRetryCircuit.last_detail,
                    ),
                    "updated_at_epoch": case(
                        (failure_from_current_row, merged_updated_at),
                        else_=HttpBridgeRetryCircuit.updated_at_epoch,
                    ),
                },
            )
        elif dialect == "sqlite":
            insert_statement = sqlite_insert(HttpBridgeRetryCircuit).values(**values)
            excluded = insert_statement.excluded
            # ``updated_at_epoch`` is an observation timestamp, not a
            # concurrency version. Equality with the loaded base is the CAS
            # match, even when a replica's wall clock lags it; the failure
            # count guard still rejects an older snapshot that was loaded
            # from the same row after a newer failure had already been
            # merged. Every base-mismatched write is stale — its episode was
            # settled, replaced, or outrun while the write waited — and
            # drops, leaving the row byte-identical so in-flight fences and
            # bases stay valid; the writer reconciles from the returned row.
            # Wall-clock recency cannot stand in for lineage: a delayed
            # write always carries a newer timestamp than the base it
            # loaded, so admitting "newer than base" writes would merge a
            # finished episode's count into whatever lineage owns the row
            # now, including a reset row another replica has already
            # re-struck. A concurrent same-lineage strike that loses this
            # race undercounts by exactly its own strike, which is the
            # accepted direction: the circuit opens at most one failure
            # later, and a stale count can never reopen a settled episode's
            # cooldown against a fresh lineage.
            failure_from_current_row = and_(
                HttpBridgeRetryCircuit.updated_at_epoch == base_updated_at_epoch,
                excluded.consecutive_failures >= HttpBridgeRetryCircuit.consecutive_failures,
            )
            # An at-threshold poison detail is sticky against non-poison
            # strikes: the row is the cross-replica record that a poisoned
            # anchor's clear is still owed, and letting a clean probe
            # failure overwrite it would strand that debt for every worker.
            # Only a reset/settle (which rewrites the row wholesale) or
            # another poison-class strike may change it.
            sticky_poison_detail = and_(
                HttpBridgeRetryCircuit.last_detail.in_(
                    ("stream_incomplete", "stream_idle_timeout", "bridge_eventless_timeout")
                ),
                # The effective anchor-poison threshold, not the circuit
                # threshold: a configured threshold of one authorizes the
                # abandonment at the first poison strike, and its failed
                # clear leaves a one-failure debt this predicate must keep.
                HttpBridgeRetryCircuit.consecutive_failures >= sticky_threshold,
                excluded.last_detail.notin_(("stream_incomplete", "stream_idle_timeout", "bridge_eventless_timeout")),
            )
            # An abandonment tombstone is sticky against every strike
            # detail: continuity is already gone, the tombstone is what
            # fails anchorless deltas closed on every replica, and only the
            # fenced settle/supersede paths — a completion establishing
            # fresh continuity — may rewrite it.
            # NULL-safe: a NULL detail must make this term FALSE (so its
            # negation stays TRUE), not NULL — three-valued logic would
            # otherwise freeze the detail of every reset row.
            sticky_tombstone = and_(
                HttpBridgeRetryCircuit.last_detail.is_not(None),
                HttpBridgeRetryCircuit.last_detail == _RETRY_CIRCUIT_ABANDONED_TOMBSTONE_DETAIL,
            )
            conflict_failures = case(
                (
                    failure_from_current_row,
                    func.max(
                        HttpBridgeRetryCircuit.consecutive_failures + 1,
                        excluded.consecutive_failures,
                    ),
                ),
                else_=HttpBridgeRetryCircuit.consecutive_failures,
            )
            merged_updated_at = func.max(
                HttpBridgeRetryCircuit.updated_at_epoch,
                excluded.updated_at_epoch,
            )
            merged_cooldown = case(
                (
                    conflict_failures >= threshold,
                    func.max(
                        cooldown_floor,
                        merged_updated_at + cooldown_for_failure_count(conflict_failures, excluded.last_detail),
                    ),
                ),
                else_=0.0,
            )
            statement = insert_statement.on_conflict_do_update(
                index_elements=[
                    HttpBridgeRetryCircuit.session_key_kind,
                    HttpBridgeRetryCircuit.session_key_hash,
                    HttpBridgeRetryCircuit.api_key_scope,
                ],
                set_={
                    "consecutive_failures": conflict_failures,
                    "cooldown_until_epoch": case(
                        (
                            failure_from_current_row,
                            func.max(
                                HttpBridgeRetryCircuit.cooldown_until_epoch,
                                excluded.cooldown_until_epoch,
                                merged_cooldown,
                            ),
                        ),
                        else_=HttpBridgeRetryCircuit.cooldown_until_epoch,
                    ),
                    "last_detail": case(
                        (
                            and_(failure_from_current_row, ~sticky_poison_detail, ~sticky_tombstone),
                            excluded.last_detail,
                        ),
                        else_=HttpBridgeRetryCircuit.last_detail,
                    ),
                    "updated_at_epoch": case(
                        (failure_from_current_row, merged_updated_at),
                        else_=HttpBridgeRetryCircuit.updated_at_epoch,
                    ),
                },
            )
        else:
            raise RuntimeError(f"DurableBridgeRepository retry circuit upsert unsupported for dialect={dialect!r}")
        async with sqlite_writer_section():
            await self._session.execute(statement)
            await self._session.commit()

    async def claim_retry_circuit_generation(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        expected_updated_at_epoch: float | None,
        expected_admission_generation: int,
        expected_consecutive_failures: int,
        expected_cooldown_until_epoch: float,
    ) -> DurableBridgeRetryCircuitSnapshot | None:
        """Linearize replay admission against a retry-circuit generation.

        ``admission_generation`` is independent from the failure observation
        timestamp. A failure committed first makes this claim fail; a delayed
        failure committed afterward still sees its original ``updated_at``
        baseline and is merged after the already-admitted dispatch.
        """
        values = {
            "session_key_kind": session_key_kind,
            "session_key_hash": durable_bridge_hash(session_key_value),
            "api_key_scope": api_key_scope,
            "consecutive_failures": 0,
            "cooldown_until_epoch": 0.0,
            "last_detail": None,
            "updated_at_epoch": time.time(),
            "admission_generation": 1,
        }
        dialect = self._session.get_bind().dialect.name
        async with sqlite_writer_section():
            if expected_updated_at_epoch is None:
                if expected_admission_generation != 0:
                    return None
                if dialect == "postgresql":
                    statement = pg_insert(HttpBridgeRetryCircuit).values(**values).on_conflict_do_nothing()
                elif dialect == "sqlite":
                    statement = sqlite_insert(HttpBridgeRetryCircuit).values(**values).on_conflict_do_nothing()
                else:
                    raise RuntimeError(
                        f"DurableBridgeRepository retry circuit claim unsupported for dialect={dialect!r}"
                    )
            else:
                statement = (
                    update(HttpBridgeRetryCircuit)
                    .where(
                        HttpBridgeRetryCircuit.session_key_kind == session_key_kind,
                        HttpBridgeRetryCircuit.session_key_hash == durable_bridge_hash(session_key_value),
                        HttpBridgeRetryCircuit.api_key_scope == api_key_scope,
                        HttpBridgeRetryCircuit.admission_generation == expected_admission_generation,
                        HttpBridgeRetryCircuit.updated_at_epoch == expected_updated_at_epoch,
                        HttpBridgeRetryCircuit.consecutive_failures == expected_consecutive_failures,
                        HttpBridgeRetryCircuit.cooldown_until_epoch == expected_cooldown_until_epoch,
                    )
                    .values(admission_generation=expected_admission_generation + 1)
                )
            result = await self._session.execute(statement)
            if getattr(result, "rowcount", 0) != 1:
                await self._session.rollback()
                return None
            await self._session.commit()
        return await self.get_retry_circuit(
            session_key_kind=session_key_kind,
            session_key_value=session_key_value,
            api_key_scope=api_key_scope,
        )

    async def supersede_retry_circuit_detail(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        expected_updated_at_epoch: float,
        expected_consecutive_failures: int,
        expected_last_detail: str | None,
        last_detail: str | None,
    ) -> bool:
        """Rewrite a surviving row's failure detail under its version fence.

        Detail-only by design: the strike upsert increments the merged count,
        so persisting an anchor supersession through it would charge a
        phantom failure. The version is deliberately left unchanged so a
        concurrent strike still merges onto the row and its failure class
        overwrites this one. The count is part of the fence because a
        lagging-clock strike can merge without moving the version — every
        landed merge increments the count, so a strike that slipped in
        ahead of this rewrite makes it miss instead of being overwritten.
        """
        async with sqlite_writer_section():
            result = await self._session.execute(
                update(HttpBridgeRetryCircuit)
                .where(
                    HttpBridgeRetryCircuit.session_key_kind == session_key_kind,
                    HttpBridgeRetryCircuit.session_key_hash == durable_bridge_hash(session_key_value),
                    HttpBridgeRetryCircuit.api_key_scope == api_key_scope,
                    HttpBridgeRetryCircuit.updated_at_epoch == expected_updated_at_epoch,
                    HttpBridgeRetryCircuit.consecutive_failures == expected_consecutive_failures,
                    # The prior detail is part of the fence: two completions
                    # can otherwise both believe they own the supersession of
                    # one shared row, and the loser's rollback would destroy
                    # the winner's — re-poisoning a freshly registered
                    # anchor. With this fence exactly one write owns each
                    # transition, forward and back.
                    HttpBridgeRetryCircuit.last_detail == expected_last_detail,
                )
                .values(last_detail=last_detail)
            )
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def delete_retry_circuit(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        expected_updated_at_epoch: float | None = None,
        expected_admission_generation: int | None = None,
        expected_consecutive_failures: int | None = None,
        reset_detail: str | None = None,
    ) -> bool:
        conditions = [
            HttpBridgeRetryCircuit.session_key_kind == session_key_kind,
            HttpBridgeRetryCircuit.session_key_hash == durable_bridge_hash(session_key_value),
            HttpBridgeRetryCircuit.api_key_scope == api_key_scope,
        ]
        if expected_consecutive_failures is not None:
            # A lagging-clock strike merges a higher count without moving
            # the epoch; the count keeps this reset from zeroing a newer
            # episode's cooldown the caller never observed.
            conditions.append(HttpBridgeRetryCircuit.consecutive_failures == expected_consecutive_failures)
        if expected_updated_at_epoch is not None:
            conditions.append(HttpBridgeRetryCircuit.updated_at_epoch == expected_updated_at_epoch)
            if expected_admission_generation is not None:
                # A replay claim bumps only ``admission_generation``, leaving
                # the failure-observation epoch untouched; without this fence
                # a reset authorized before the claim would clear the circuit
                # beneath the admitted replay that depends on it.
                conditions.append(HttpBridgeRetryCircuit.admission_generation == expected_admission_generation)
        async with sqlite_writer_section():
            result = await self._session.execute(
                update(HttpBridgeRetryCircuit)
                .where(*conditions)
                .values(
                    consecutive_failures=0,
                    cooldown_until_epoch=0.0,
                    # An abandonment-driven settle leaves a durable tombstone
                    # so restarted workers and other replicas fail
                    # delta-only follow-ups closed; a completion's settle
                    # writes None, erasing it on real recovery.
                    last_detail=reset_detail,
                    updated_at_epoch=time.time(),
                )
            )
            await self._session.commit()
        # A fenced reset that matched no row is a CAS miss, not a settlement:
        # another writer moved the row after the caller's lookup.
        return bool(getattr(result, "rowcount", 0))

    async def purge_retry_circuit(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        expected_updated_at_epoch: float | None = None,
        expected_admission_generation: int | None = None,
        expected_consecutive_failures: int | None = None,
        fence_last_detail: bool = False,
        expected_last_detail: str | None = None,
        reset_detail: str | None = None,
    ) -> bool:
        conditions = [
            HttpBridgeRetryCircuit.session_key_kind == session_key_kind,
            HttpBridgeRetryCircuit.session_key_hash == durable_bridge_hash(session_key_value),
            HttpBridgeRetryCircuit.api_key_scope == api_key_scope,
        ]
        if expected_consecutive_failures is not None:
            conditions.append(HttpBridgeRetryCircuit.consecutive_failures == expected_consecutive_failures)
        if fence_last_detail:
            # A detail-only rewrite — the transitional tombstone supersede —
            # deliberately moves neither the timestamp nor the admission
            # generation, so the observed detail is the only fence that can
            # see it. NULL-safe: an expected NULL matches only NULL.
            conditions.append(
                HttpBridgeRetryCircuit.last_detail.is_(None)
                if expected_last_detail is None
                else HttpBridgeRetryCircuit.last_detail == expected_last_detail
            )
        if expected_updated_at_epoch is not None:
            conditions.append(HttpBridgeRetryCircuit.updated_at_epoch == expected_updated_at_epoch)
            if expected_admission_generation is not None:
                # A replay claim advances only the admission generation and
                # leaves the timestamp untouched; without this fence a
                # stale-row purge racing the claim would delete the active
                # claimed generation and a later recovery could dispatch a
                # second replay beside the first.
                conditions.append(HttpBridgeRetryCircuit.admission_generation == expected_admission_generation)
        async with sqlite_writer_section():
            result = await self._session.execute(delete(HttpBridgeRetryCircuit).where(*conditions))
            await self._session.commit()
        # A fenced purge that matched nothing is a CAS miss: another replica
        # moved the row after this worker's lookup, and the caller must
        # reconcile against the surviving row instead of assuming deletion.
        return bool(getattr(result, "rowcount", 0)) or expected_updated_at_epoch is None

    async def get_session_by_id(self, session_id: str) -> DurableBridgeSessionSnapshot | None:
        row = await self._session.get(HttpBridgeSessionRecord, session_id)
        return _to_snapshot(row)

    async def resolve_alias(
        self,
        *,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .join(HttpBridgeSessionAlias, HttpBridgeSessionAlias.session_id == HttpBridgeSessionRecord.id)
            .where(
                HttpBridgeSessionAlias.alias_kind == alias_kind,
                HttpBridgeSessionAlias.alias_hash == durable_bridge_hash(alias_value),
                HttpBridgeSessionAlias.api_key_scope == api_key_scope,
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def find_session_by_latest_turn_state(
        self,
        *,
        turn_state: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.latest_turn_state == turn_state,
                HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                or_(
                    HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
                    and_(
                        HttpBridgeSessionRecord.state == HttpBridgeSessionState.CLOSED,
                        HttpBridgeSessionRecord.account_id.is_not(None),
                        HttpBridgeSessionRecord.continuity_abandoned_at.is_(None),
                    ),
                ),
            )
            .order_by(
                case(
                    (HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE, 0),
                    (HttpBridgeSessionRecord.state == HttpBridgeSessionState.DRAINING, 1),
                    else_=2,
                ),
                HttpBridgeSessionRecord.last_seen_at.desc(),
                HttpBridgeSessionRecord.updated_at.desc(),
            )
        )
        result = await self._session.execute(statement)
        rows = result.scalars().all()
        live_rows = [
            row
            for row in rows
            if not _bridge_continuity_is_abandoned(row.continuity_abandoned_at, row.continuity_abandonment_scope)
        ]
        active_live_rows = [
            row for row in live_rows if row.state in (HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)
        ]
        ranked_live_rows = active_live_rows or live_rows
        eligible_owners = {row.account_id for row in ranked_live_rows if row.account_id is not None}
        resolve_required_account_id(*(("durable latest turn state", owner) for owner in eligible_owners))
        # A retired row carries recovery evidence only if no live row matches.
        candidates = ranked_live_rows or rows
        return _to_snapshot(candidates[0] if candidates else None)

    async def find_session_by_latest_response_id(
        self,
        *,
        response_id: str,
        api_key_scope: str,
    ) -> DurableBridgeSessionSnapshot | None:
        statement = (
            select(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.latest_response_id == response_id,
                HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
            )
            .order_by(
                case((HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE, 0), else_=1),
                HttpBridgeSessionRecord.last_seen_at.desc(),
                HttpBridgeSessionRecord.updated_at.desc(),
            )
            .limit(1)
        )
        result = await self._session.execute(statement)
        row = result.scalar_one_or_none()
        return _to_snapshot(row)

    async def claim_session(
        self,
        *,
        session_key_kind: str,
        session_key_value: str,
        api_key_scope: str,
        instance_id: str,
        lease_ttl_seconds: float,
        account_id: str | None,
        model: str | None,
        service_tier: str | None,
        latest_turn_state: str | None,
        latest_response_id: str | None,
        allow_takeover: bool,
        owner_process_epoch: str,
        force_owner_epoch_advance: bool = False,
        should_commit: Callable[[], bool] | None = None,
    ) -> DurableBridgeSessionSnapshot:
        session_key_hash = durable_bridge_hash(session_key_value)
        # ``allow_takeover`` was decided by the caller against a pre-claim
        # lookup. Once another claimant has demonstrably written this row under
        # us (lost CAS, or lost insert race), that decision is stale: the row
        # we re-read may now carry the winner's live lease, and reusing the
        # permission would let the loser steal it. Revalidate from the fresh
        # read instead — a live foreign owner then fails closed exactly like a
        # non-takeover claim, which surfaces as the correct cross-replica
        # "retry to reach the correct replica" response.
        contended = False
        # Bounded retry budget shared by the insert race (IntegrityError) and
        # the epoch CAS: every round has a winner, so a loser converges after
        # at most one fresh read per concurrent claimant.
        for attempt in range(_CLAIM_CAS_ATTEMPTS):
            now = utcnow()
            lease_expires_at = now + timedelta(seconds=max(1.0, lease_ttl_seconds))
            row = await self._session.execute(
                select(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.session_key_kind == session_key_kind,
                    HttpBridgeSessionRecord.session_key_hash == session_key_hash,
                    HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                )
                .with_for_update()
            )
            existing = row.scalar_one_or_none()
            if existing is None:
                record = HttpBridgeSessionRecord(
                    session_key_kind=session_key_kind,
                    session_key_value=session_key_value,
                    session_key_hash=session_key_hash,
                    api_key_scope=api_key_scope,
                    owner_instance_id=instance_id,
                    owner_process_epoch=owner_process_epoch,
                    owner_epoch=1,
                    lease_expires_at=lease_expires_at,
                    state=HttpBridgeSessionState.ACTIVE,
                    account_id=account_id,
                    model=model,
                    service_tier=service_tier,
                    latest_turn_state=latest_turn_state,
                    latest_response_id=latest_response_id,
                    last_seen_at=now,
                    closed_at=None,
                )
                self._session.add(record)
                try:
                    async with sqlite_writer_section():
                        if should_commit is not None and not should_commit():
                            await self._session.rollback()
                            raise DurableBridgeClaimSupersededError(
                                "Durable bridge claim superseded before insert commit"
                            )
                        await self._session.commit()
                except IntegrityError:
                    await self._session.rollback()
                    if attempt < _CLAIM_CAS_ATTEMPTS - 1:
                        contended = True
                        continue
                    raise
                # Same reason the CAS path builds its own snapshot: another
                # same-instance claimant can advance this brand-new row before
                # a refresh runs, and returning that epoch would hand two
                # claimants the same fence.
                inserted_id = record.id
                return DurableBridgeSessionSnapshot(
                    id=inserted_id,
                    session_key_kind=session_key_kind,
                    session_key_value=session_key_value,
                    session_key_hash=session_key_hash,
                    api_key_scope=api_key_scope,
                    owner_instance_id=instance_id,
                    owner_process_epoch=owner_process_epoch,
                    owner_epoch=1,
                    lease_expires_at=lease_expires_at,
                    state=HttpBridgeSessionState.ACTIVE,
                    account_id=account_id,
                    model=model,
                    service_tier=service_tier,
                    latest_turn_state=latest_turn_state,
                    latest_response_id=latest_response_id,
                    latest_input_item_count=None,
                    latest_input_full_fingerprint=None,
                    latest_pending_tool_calls=None,
                    last_seen_at=now,
                    closed_at=None,
                )

            state_closed = existing.state == HttpBridgeSessionState.CLOSED
            owner_absent = existing.owner_instance_id is None
            account_changed = existing.account_id != account_id
            # Reclaiming a retired row discards continuity for the same reason
            # an account change does. ``_to_lookup`` masked the anchors while
            # the marker stood, so the request that triggered this claim was
            # planned as an unanchored fresh start. Clearing only the marker
            # would leave the old response id, turn state, fingerprints and
            # pending calls behind, and the next lookup would serve that
            # abandoned anchor as ordinary continuity — including when the
            # retired account itself recovers and is selected again, where
            # ``account_changed`` is False.
            continuity_retired = _bridge_continuity_is_abandoned(
                existing.continuity_abandoned_at,
                existing.continuity_abandonment_scope,
            )
            owner_changed = existing.owner_instance_id != instance_id
            if owner_changed:
                lease_expired = existing.lease_expires_at is None or to_utc_naive(existing.lease_expires_at) <= now
                live_owned_draining = (
                    existing.state == HttpBridgeSessionState.DRAINING and not lease_expired and not owner_absent
                )
                takeover_permitted = allow_takeover and not contended
                if live_owned_draining or (
                    not takeover_permitted and not lease_expired and not owner_absent and not state_closed
                ):
                    return _to_snapshot_required(existing)
            # Every claim advances the owner epoch, including a same-owner
            # reclaim: claims come only from a successor in-memory session (a
            # reused session renews instead of claiming), so a live same-owner
            # row means the predecessor local session is retiring concurrently
            # and its outstanding fenced release/renewals must no-op rather
            # than race this claim into a closed, ownerless row (issue #1695).
            next_epoch = existing.owner_epoch + 1

            # Write through an explicit UPDATE that sets every ownership field
            # unconditionally. Mutating ORM attributes lets SQLAlchemy omit
            # fields whose values match this transaction's (possibly stale)
            # read, so a release committing between the SELECT and this write
            # survived the claim and the refresh below returned a closed,
            # ownerless row to a claimant that believed it had succeeded
            # (issue #1695; SQLite's with_for_update is a no-op).
            values: dict[str, object] = {
                "owner_instance_id": instance_id,
                "owner_process_epoch": owner_process_epoch,
                "owner_epoch": next_epoch,
                "lease_expires_at": lease_expires_at,
                "state": HttpBridgeSessionState.ACTIVE,
                "account_id": account_id,
                "model": model,
                "service_tier": service_tier,
                "last_seen_at": now,
                "closed_at": None,
                # A successful claim re-establishes ownership, so any prior
                # retirement is over. Clearing both markers here is what makes
                # retirement reversible: the same row, re-pinned to a healthy
                # account, becomes ordinary hard ownership again.
                "continuity_abandoned_at": None,
                "continuity_abandonment_scope": None,
            }
            if account_changed or continuity_retired:
                values["latest_turn_state"] = latest_turn_state
                values["latest_response_id"] = latest_response_id
                values["latest_input_item_count"] = None
                values["latest_input_full_fingerprint"] = None
                values["latest_pending_tool_calls_json"] = None
            else:
                if latest_turn_state is not None:
                    values["latest_turn_state"] = latest_turn_state
                if latest_response_id is not None:
                    values["latest_response_id"] = latest_response_id
                    values["latest_input_item_count"] = None
                    values["latest_input_full_fingerprint"] = None
                    values["latest_pending_tool_calls_json"] = None
            async with sqlite_writer_section():
                if should_commit is not None and not should_commit():
                    await self._session.rollback()
                    raise DurableBridgeClaimSupersededError("Durable bridge claim superseded before update")
                # Compare-and-set on the epoch read above: SQLite's
                # with_for_update is a no-op, so two successor claims can both
                # read epoch N; without the guard both would write N+1 and both
                # believe they own the row with colliding fences. The loser's
                # update matches zero rows and retries against fresh state.
                result = await self._session.execute(
                    update(HttpBridgeSessionRecord)
                    .where(
                        HttpBridgeSessionRecord.id == existing.id,
                        HttpBridgeSessionRecord.owner_epoch == existing.owner_epoch,
                    )
                    .values(**values)
                )
                if not bool(getattr(result, "rowcount", 0)):
                    await self._session.rollback()
                    if attempt < _CLAIM_CAS_ATTEMPTS - 1:
                        contended = True
                        continue
                    raise RuntimeError("Failed to claim durable bridge session after retry")
                if account_changed or continuity_retired:
                    await self._clear_aliases_for_session(existing.id)
                if should_commit is not None and not should_commit():
                    await self._session.rollback()
                    raise DurableBridgeClaimSupersededError("Durable bridge claim superseded before commit")
                await self._session.commit()
            # Build the snapshot from the values THIS CAS wrote rather than a
            # post-commit refresh: another successor can commit its own CAS
            # between this commit and a refresh, and returning that later epoch
            # would hand this claimant a fence that collides with the winner's.
            written_turn_state = values.get("latest_turn_state", existing.latest_turn_state)
            written_response_id = values.get("latest_response_id", existing.latest_response_id)
            written_pending_json = values.get("latest_pending_tool_calls_json", existing.latest_pending_tool_calls_json)
            return DurableBridgeSessionSnapshot(
                id=existing.id,
                session_key_kind=existing.session_key_kind,
                session_key_value=existing.session_key_value,
                session_key_hash=existing.session_key_hash,
                api_key_scope=existing.api_key_scope,
                owner_instance_id=instance_id,
                owner_process_epoch=owner_process_epoch,
                owner_epoch=next_epoch,
                lease_expires_at=lease_expires_at,
                state=HttpBridgeSessionState.ACTIVE,
                account_id=account_id,
                model=model,
                service_tier=service_tier,
                latest_turn_state=cast("str | None", written_turn_state),
                latest_response_id=cast("str | None", written_response_id),
                latest_input_item_count=cast(
                    "int | None", values.get("latest_input_item_count", existing.latest_input_item_count)
                ),
                latest_input_full_fingerprint=cast(
                    "str | None",
                    values.get("latest_input_full_fingerprint", existing.latest_input_full_fingerprint),
                ),
                latest_pending_tool_calls=_decode_pending_tool_calls(
                    cast("str | None", written_response_id),
                    cast("str | None", written_pending_json),
                ),
                last_seen_at=now,
                closed_at=None,
            )
        raise RuntimeError("Failed to claim durable bridge session after retry")

    async def renew_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        lease_ttl_seconds: float,
        latest_turn_state: str | None = None,
        latest_response_id: str | None = None,
        latest_input_item_count: int | None = None,
        latest_input_full_fingerprint: str | None = None,
        latest_pending_tool_calls: Mapping[str, str] | None = None,
        state: HttpBridgeSessionState | None = None,
    ) -> DurableBridgeSessionSnapshot | None:
        """Renew the lease with a single fenced UPDATE.

        Fenced-out callers mutate nothing and receive the current owner snapshot.
        """

        now = utcnow()
        values: dict[str, object] = {
            "lease_expires_at": now + timedelta(seconds=max(1.0, lease_ttl_seconds)),
            "last_seen_at": now,
        }
        if latest_turn_state is not None:
            values["latest_turn_state"] = latest_turn_state
        if latest_response_id is not None:
            values["latest_response_id"] = latest_response_id
            values["latest_pending_tool_calls_json"] = _encode_pending_tool_calls(
                latest_response_id,
                latest_pending_tool_calls,
            )
            if latest_input_item_count is None or latest_input_full_fingerprint is None:
                values["latest_input_item_count"] = None
                values["latest_input_full_fingerprint"] = None
        if latest_input_item_count is not None and latest_input_full_fingerprint is not None:
            values["latest_input_item_count"] = latest_input_item_count
            values["latest_input_full_fingerprint"] = latest_input_full_fingerprint
        if state is not None:
            values["state"] = state
        return await self._execute_fenced_session_update(
            session_id=session_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            values=values,
        )

    async def latest_session_continuity(self, *, session_id: str) -> tuple[str | None, str | None] | None:
        """Read the durable session's current continuity anchors.

        Returns ``(latest_response_id, latest_turn_state)``, or ``None`` when
        the session row does not exist. Both anchors are read together because
        a continuity clear removes both: fencing on the response id alone
        would let the clear match while a concurrently registered turn state
        still occupies the row, deleting continuity the caller never proved
        dead.
        """
        result = await self._session.execute(
            select(
                HttpBridgeSessionRecord.latest_response_id,
                HttpBridgeSessionRecord.latest_turn_state,
            ).where(HttpBridgeSessionRecord.id == session_id)
        )
        row = result.first()
        return None if row is None else (row[0], row[1])

    async def rebind_session_account(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        account_id: str,
        clear_continuity: bool = False,
        expected_latest_response_id: object = REBIND_ANCHOR_UNFENCED,
        expected_latest_turn_state: object = REBIND_ANCHOR_UNFENCED,
    ) -> bool:
        """Persist a replacement account only while this worker owns the lease.

        ``expected_latest_response_id`` and ``expected_latest_turn_state``
        fence a continuity clear on the anchors the caller validated: fresh
        continuity registered by a concurrent completion or turn-state write
        changes a column, the fenced UPDATE matches zero rows, and the caller
        observes a failed clear instead of deleting continuity its episode
        never proved dead.
        """

        async with sqlite_writer_section():
            values: dict[str, object] = {"account_id": account_id}
            conditions = [
                HttpBridgeSessionRecord.id == session_id,
                HttpBridgeSessionRecord.owner_instance_id == instance_id,
                HttpBridgeSessionRecord.owner_epoch == owner_epoch,
            ]
            existing_account_id: str | None = None
            if clear_continuity:
                existing_row = (
                    await self._session.execute(select(HttpBridgeSessionRecord.account_id).where(*conditions))
                ).first()
                if existing_row is None:
                    await self._session.commit()
                    return False
                existing_account_id = existing_row[0]
                values.update(
                    latest_turn_state=None,
                    latest_response_id=None,
                    latest_input_item_count=None,
                    latest_input_full_fingerprint=None,
                    latest_pending_tool_calls_json=None,
                )
                if expected_latest_response_id is not REBIND_ANCHOR_UNFENCED:
                    if expected_latest_response_id is None:
                        conditions.append(HttpBridgeSessionRecord.latest_response_id.is_(None))
                    else:
                        conditions.append(HttpBridgeSessionRecord.latest_response_id == expected_latest_response_id)
                if expected_latest_turn_state is not REBIND_ANCHOR_UNFENCED:
                    if expected_latest_turn_state is None:
                        conditions.append(HttpBridgeSessionRecord.latest_turn_state.is_(None))
                    else:
                        conditions.append(HttpBridgeSessionRecord.latest_turn_state == expected_latest_turn_state)
            result = await self._session.execute(update(HttpBridgeSessionRecord).where(*conditions).values(**values))
            updated = bool(getattr(result, "rowcount", 0))
            if clear_continuity and updated:
                same_account = existing_account_id is not None and existing_account_id == account_id
                await self._clear_aliases_for_session(
                    session_id,
                    preserve_synthesized_turn_states=same_account,
                )
            await self._session.commit()
        return updated

    async def release_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        draining: bool,
    ) -> DurableBridgeSessionSnapshot | None:
        """Release the lease with a single fenced UPDATE.

        Fenced-out callers mutate nothing and receive the current owner snapshot.
        """

        now = utcnow()
        values: dict[str, object] = {
            "owner_instance_id": None,
            "lease_expires_at": now,
            "last_seen_at": now,
            "state": HttpBridgeSessionState.DRAINING if draining else HttpBridgeSessionState.CLOSED,
            "closed_at": None if draining else now,
        }
        return await self._execute_fenced_session_update(
            session_id=session_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            values=values,
        )

    async def clear_latest_response_anchor(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
    ) -> DurableBridgeSessionSnapshot | None:
        """Invalidate a stuck eventless anchor with a single fenced UPDATE.

        Clears only the response-id anchor and the state bound to it
        (input fingerprint/count, pending tool-call manifest). Leaves
        ``latest_turn_state`` and aliases untouched so the durable session
        remains reattachable without the stale anchor. Fenced-out callers
        mutate nothing and receive the current owner snapshot.
        """

        values: dict[str, object] = {
            "latest_response_id": None,
            "latest_input_item_count": None,
            "latest_input_full_fingerprint": None,
            "latest_pending_tool_calls_json": None,
        }
        return await self._execute_fenced_session_update(
            session_id=session_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            values=values,
        )

    async def clear_latest_response_anchor_if_matches(
        self,
        *,
        session_id: str,
        api_key_scope: str,
        instance_id: str,
        owner_epoch: int,
        response_id: str,
    ) -> DurableBridgeSessionSnapshot | None:
        """Clear one response anchor and its matching alias under the owner fence.

        The response-id predicate makes a concurrent newer completion win over
        a stale denial. Only the denied response alias is removed; turn-state
        and other response aliases remain routable.
        """

        values: dict[str, object] = {
            "latest_response_id": None,
            "latest_input_item_count": None,
            "latest_input_full_fingerprint": None,
            "latest_pending_tool_calls_json": None,
        }
        async with sqlite_writer_section():
            cleared = await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                    HttpBridgeSessionRecord.latest_response_id == response_id,
                )
                .values(**values)
                .returning(HttpBridgeSessionRecord.id)
            )
            if cleared.scalar_one_or_none() is None:
                await self._session.rollback()
                return None
            await self._session.execute(
                delete(HttpBridgeSessionAlias).where(
                    HttpBridgeSessionAlias.session_id == session_id,
                    HttpBridgeSessionAlias.alias_kind == "previous_response_id",
                    HttpBridgeSessionAlias.alias_hash == durable_bridge_hash(response_id),
                    HttpBridgeSessionAlias.alias_value == response_id,
                    HttpBridgeSessionAlias.api_key_scope == api_key_scope,
                )
            )
            row = await self._session.get(
                HttpBridgeSessionRecord,
                session_id,
                populate_existing=True,
            )
            await self._session.commit()
        return _to_snapshot(row)

    async def record_recovery_attempt(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        request_fingerprint: str,
        request_id: str,
        account_id: str | None,
        model: str | None,
        replay_safe: bool,
    ) -> DurableBridgeRecoveryAttemptSnapshot | None:
        """Record a safe request before dispatch so an ambiguous outcome is recoverable."""
        async with sqlite_writer_section():
            # Lock the owner row through the journal write so a takeover
            # cannot advance the epoch after this check but before dispatch.
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return None
            attempt = await self._session.scalar(
                select(HttpBridgeRecoveryAttemptRecord)
                .where(HttpBridgeRecoveryAttemptRecord.session_id == session_id)
                .where(HttpBridgeRecoveryAttemptRecord.request_fingerprint == request_fingerprint)
                .with_for_update()
            )
            if attempt is None:
                attempt = HttpBridgeRecoveryAttemptRecord(
                    session_id=session_id,
                    request_fingerprint=request_fingerprint,
                    request_id=request_id,
                    account_id=account_id,
                    model=model,
                    replay_safe=replay_safe,
                    state=HttpBridgeRecoveryAttemptState.UNKNOWN,
                )
                self._session.add(attempt)
            elif attempt.state == HttpBridgeRecoveryAttemptState.REPLAYED:
                snapshot = _to_recovery_attempt_snapshot(attempt)
                await self._session.rollback()
                return snapshot
            elif attempt.request_id != request_id:
                # A different request already owns the UNKNOWN checkpoint.
                # Do not overwrite it while that request may still be between
                # admission and dispatch; the caller must fail closed rather
                # than sharing a journal generation.
                snapshot = _to_recovery_attempt_snapshot(attempt)
                await self._session.rollback()
                return snapshot
            else:
                attempt.request_id = request_id
                attempt.account_id = account_id
                attempt.model = model
                attempt.replay_safe = replay_safe
                attempt.state = HttpBridgeRecoveryAttemptState.UNKNOWN
                attempt.response_id = None
            try:
                await self._session.commit()
            except IntegrityError:
                # A concurrent owner may have inserted the same fingerprint
                # after our initial SELECT (the absent-row case cannot be
                # locked by SQLite). Re-read the winner and use its durable
                # state instead of surfacing a transient uniqueness failure.
                await self._session.rollback()
                owner_exists = await self._session.scalar(
                    select(HttpBridgeSessionRecord.id)
                    .where(
                        HttpBridgeSessionRecord.id == session_id,
                        HttpBridgeSessionRecord.owner_instance_id == instance_id,
                        HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                    )
                    .with_for_update()
                )
                if owner_exists is None:
                    await self._session.rollback()
                    return None
                attempt = await self._session.scalar(
                    select(HttpBridgeRecoveryAttemptRecord)
                    .where(HttpBridgeRecoveryAttemptRecord.session_id == session_id)
                    .where(HttpBridgeRecoveryAttemptRecord.request_fingerprint == request_fingerprint)
                )
                if attempt is None:
                    raise
                if attempt.state == HttpBridgeRecoveryAttemptState.REPLAYED:
                    snapshot = _to_recovery_attempt_snapshot(attempt)
                    await self._session.rollback()
                    return snapshot
                if attempt.request_id != request_id:
                    snapshot = _to_recovery_attempt_snapshot(attempt)
                    await self._session.rollback()
                    return snapshot
                attempt.request_id = request_id
                attempt.account_id = account_id
                attempt.model = model
                attempt.replay_safe = replay_safe
                attempt.state = HttpBridgeRecoveryAttemptState.UNKNOWN
                attempt.response_id = None
                await self._session.commit()
            await self._session.refresh(attempt)
            return _to_recovery_attempt_snapshot(attempt)

    async def lookup_recovery_attempt(
        self,
        *,
        session_id: str,
        request_fingerprint: str,
    ) -> DurableBridgeRecoveryAttemptSnapshot | None:
        attempt = await self._session.scalar(
            select(HttpBridgeRecoveryAttemptRecord)
            .where(HttpBridgeRecoveryAttemptRecord.session_id == session_id)
            .where(HttpBridgeRecoveryAttemptRecord.request_fingerprint == request_fingerprint)
            .where(HttpBridgeRecoveryAttemptRecord.state == HttpBridgeRecoveryAttemptState.UNKNOWN)
            .where(HttpBridgeRecoveryAttemptRecord.replay_safe.is_(True))
        )
        return _to_recovery_attempt_snapshot(attempt) if attempt is not None else None

    async def mark_recovery_attempt_replayed(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        request_fingerprint: str,
        response_id: str | None = None,
    ) -> bool:
        async with sqlite_writer_section():
            # Keep the owner fence and journal transition in one transaction.
            # PostgreSQL's row lock prevents a concurrent takeover from
            # advancing the epoch between the check and the state update;
            # sqlite_writer_section provides the equivalent writer
            # serialization for SQLite.
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return False
            values: dict[str, object] = {"state": HttpBridgeRecoveryAttemptState.REPLAYED}
            if response_id is not None:
                values["response_id"] = response_id
            # A claim authorizes one replay and must only transition UNKNOWN
            # rows. Settlement (which supplies response_id) remains idempotent
            # for a REPLAYED row after the replay completes.
            claimable_states = (
                (HttpBridgeRecoveryAttemptState.UNKNOWN,)
                if response_id is None
                else (HttpBridgeRecoveryAttemptState.UNKNOWN, HttpBridgeRecoveryAttemptState.REPLAYED)
            )
            result = await self._session.execute(
                update(HttpBridgeRecoveryAttemptRecord)
                .where(
                    HttpBridgeRecoveryAttemptRecord.session_id == session_id,
                    HttpBridgeRecoveryAttemptRecord.request_fingerprint == request_fingerprint,
                    HttpBridgeRecoveryAttemptRecord.state.in_(claimable_states),
                )
                .values(**values)
            )
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def rollback_recovery_attempt_replayed(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        request_fingerprint: str,
    ) -> bool:
        """Return a pre-dispatch replay claim to UNKNOWN under the owner fence."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return False
            result = await self._session.execute(
                update(HttpBridgeRecoveryAttemptRecord)
                .where(
                    HttpBridgeRecoveryAttemptRecord.session_id == session_id,
                    HttpBridgeRecoveryAttemptRecord.request_fingerprint == request_fingerprint,
                    HttpBridgeRecoveryAttemptRecord.state == HttpBridgeRecoveryAttemptState.REPLAYED,
                    HttpBridgeRecoveryAttemptRecord.response_id.is_(None),
                )
                .values(state=HttpBridgeRecoveryAttemptState.UNKNOWN)
            )
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def rollback_recovery_attempt_before_dispatch(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        request_fingerprint: str,
    ) -> bool:
        """Delete an UNKNOWN checkpoint proven not to have reached upstream."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return False
            result = await self._session.execute(
                delete(HttpBridgeRecoveryAttemptRecord).where(
                    HttpBridgeRecoveryAttemptRecord.session_id == session_id,
                    HttpBridgeRecoveryAttemptRecord.request_fingerprint == request_fingerprint,
                    HttpBridgeRecoveryAttemptRecord.state == HttpBridgeRecoveryAttemptState.UNKNOWN,
                )
            )
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def record_operation(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        request_fingerprint: str,
        account_id: str | None,
        model: str | None,
        parent_response_id: str | None,
        api_key_scope: str | None = None,
        request_text: str | None = None,
        recovery_attempt_session_id: str | None = None,
        recovery_attempt_owner_epoch: int | None = None,
        recovery_attempt_fingerprint: str | None = None,
        recovery_attempt_consumed: bool = False,
        on_new_attempt: Callable[[str], None] | None = None,
    ) -> DurableBridgeOperationSnapshot | None:
        """Create a fenced operation identity, or return the existing one."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return None
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(HttpBridgeOperationRecord.operation_id == operation_id)
                .with_for_update()
            )
            if operation is None:
                fingerprint_statement = select(HttpBridgeOperationRecord).where(
                    HttpBridgeOperationRecord.request_fingerprint == request_fingerprint
                )
                if api_key_scope is not None:
                    fingerprint_statement = fingerprint_statement.join(
                        HttpBridgeSessionRecord,
                        HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
                    ).where(HttpBridgeSessionRecord.api_key_scope == api_key_scope)
                operation = await self._session.scalar(fingerprint_statement.with_for_update())
            if operation is not None:
                rebound_from_session_id = operation.session_id if operation.state == "failed" else None
                rebound_from_account_id = operation.account_id if operation.state == "failed" else None
                rebound_from_model = operation.model if operation.state == "failed" else None
                rebound_from_parent_response_id = operation.parent_response_id if operation.state == "failed" else None
                if operation.state == "abandoned":
                    # Abandonment is a terminal duplicate-suppression fence.
                    # A later continuation must receive the public recovery
                    # signal rather than rebinding or resetting this row.
                    snapshot = _to_operation_snapshot(operation)
                    await self._session.rollback()
                    return snapshot
                if recovery_attempt_consumed:
                    # A REPLAYED recovery checkpoint is immutable. Return the
                    # existing row for safe transcript replay or fail-closed
                    # handling; never rebind a failed row and clear its spool.
                    snapshot = _to_operation_snapshot(operation)
                    await self._session.rollback()
                    return snapshot
                rebound = False
                handoff_allowed = True
                if operation.session_id != session_id and operation.state not in {"completed", "incomplete"}:
                    # A global fingerprint can outlive the durable session
                    # that first recorded it. Do not steal an operation from
                    # a still-live owner: its stream may still be dispatching
                    # the turn, and rebinding would fence its writes while a
                    # second owner sends a duplicate upstream request.
                    previous_session = await self._session.scalar(
                        select(HttpBridgeSessionRecord)
                        .where(HttpBridgeSessionRecord.id == operation.session_id)
                        .with_for_update()
                    )
                    now = utcnow()
                    recovery_handoff_allowed = False
                    if (
                        previous_session is not None
                        and recovery_attempt_session_id == operation.session_id
                        and recovery_attempt_owner_epoch is not None
                        and recovery_attempt_fingerprint is not None
                        and previous_session.owner_instance_id == instance_id
                        and previous_session.owner_epoch == recovery_attempt_owner_epoch
                    ):
                        # A fresh account-neutral replay has already fenced
                        # the one-shot journal on the origin session. That
                        # journal owner must remain fenced until settlement,
                        # but the operation itself must move to the
                        # replacement owner so its transcript and outcome
                        # writes are accepted there. This is the only
                        # cross-session handoff allowed while the origin
                        # lease is still active.
                        recovery_attempt = await self._session.scalar(
                            select(HttpBridgeRecoveryAttemptRecord)
                            .where(
                                HttpBridgeRecoveryAttemptRecord.session_id == recovery_attempt_session_id,
                                HttpBridgeRecoveryAttemptRecord.request_fingerprint == recovery_attempt_fingerprint,
                                HttpBridgeRecoveryAttemptRecord.state == HttpBridgeRecoveryAttemptState.REPLAYED,
                                HttpBridgeRecoveryAttemptRecord.response_id.is_(None),
                            )
                            .with_for_update()
                        )
                        recovery_handoff_allowed = recovery_attempt is not None
                    handoff_allowed = (
                        recovery_handoff_allowed
                        or previous_session is None
                        or not (
                            previous_session.owner_instance_id is not None
                            and previous_session.lease_expires_at is not None
                            # PostgreSQL returns timestamptz values with an
                            # attached UTC offset, while ``utcnow`` is a
                            # naive UTC value used by the durable layer.
                            # Normalize before comparing so cross-session
                            # recovery remains database-backend agnostic.
                            and to_utc_naive(previous_session.lease_expires_at) > now
                        )
                    )
                    if handoff_allowed:
                        # Transfer only nonterminal operations to the currently
                        # fenced owner before the caller resets the attempt
                        # spool; completed transcripts remain attached to
                        # their original session for replay.
                        operation.session_id = session_id
                        operation.account_id = account_id
                        operation.model = model
                        operation.parent_response_id = parent_response_id
                        if request_text is not None and operation.request_text is None:
                            operation.request_text = request_text
                        operation.updated_at = now
                if operation.state == "failed" and handoff_allowed:
                    # An explicit upstream failure is retryable. Rebind the
                    # durable operation to the current owner while preserving
                    # its global identity; concurrent reconnects will see the
                    # submitted state and remain fenced.
                    operation.session_id = session_id
                    operation.account_id = account_id
                    operation.model = model
                    operation.parent_response_id = parent_response_id
                    if request_text is not None and operation.request_text is None:
                        operation.request_text = request_text
                    operation.state = "submitted"
                    operation.response_id = None
                    # A failed attempt is a new replay attempt.  Remove the
                    # previous attempt's SSE spool atomically so a later
                    # successful retry cannot replay a stale response.failed
                    # event before its fresh response.created sequence.
                    await self._delete_operation_spool_material((operation.operation_id,))
                    operation.event_bytes = 0
                    operation.event_spool_complete = False
                    operation.terminal_append_phase = HTTP_BRIDGE_TERMINAL_APPEND_PHASE_PENDING
                    operation.spool_format = HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1
                    operation.updated_at = utcnow()
                    rebound = True
                if request_text is not None and operation.request_text is None:
                    operation.request_text = request_text
                    operation.updated_at = utcnow()
                snapshot = _to_operation_snapshot(
                    operation,
                    rebound=rebound,
                    rebound_from_session_id=rebound_from_session_id,
                    rebound_from_account_id=rebound_from_account_id,
                    rebound_from_model=rebound_from_model,
                    rebound_from_parent_response_id=rebound_from_parent_response_id,
                )
                if rebound and on_new_attempt is not None:
                    # Bump the in-process attempt generation before releasing
                    # the row lock so any in-flight terminal append from a
                    # prior attempt observes the reset before committing.
                    on_new_attempt(operation.operation_id)
                await self._session.commit()
                return snapshot
            operation = HttpBridgeOperationRecord(
                operation_id=operation_id,
                session_id=session_id,
                request_fingerprint=request_fingerprint,
                account_id=account_id,
                model=model,
                parent_response_id=parent_response_id,
                request_text=request_text,
                state="submitted",
                # A transcript is replayable only after the event batcher has
                # drained and finalized it.  Set this explicitly rather than
                # relying on a backend-specific schema default (notably the
                # pre-existing SQLite default on migrated databases).
                event_spool_complete=False,
                spool_format=HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
            )
            self._session.add(operation)
            try:
                await self._session.commit()
            except IntegrityError:
                await self._session.rollback()
                operation = await self._session.scalar(
                    select(HttpBridgeOperationRecord).where(HttpBridgeOperationRecord.operation_id == operation_id)
                )
                if operation is None:
                    # A reconnect may derive a different session-scoped
                    # operation ID for the same anchored request. The global
                    # fingerprint fence makes that race resolve to the
                    # already-recorded operation instead of dispatching a
                    # duplicate.
                    fingerprint_statement = select(HttpBridgeOperationRecord).where(
                        HttpBridgeOperationRecord.request_fingerprint == request_fingerprint
                    )
                    if api_key_scope is not None:
                        fingerprint_statement = fingerprint_statement.join(
                            HttpBridgeSessionRecord,
                            HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
                        ).where(HttpBridgeSessionRecord.api_key_scope == api_key_scope)
                    operation = await self._session.scalar(fingerprint_statement)
                if operation is None:
                    raise
                return _to_operation_snapshot(operation)
            await self._session.refresh(operation)
            return _to_operation_snapshot(operation, created=True)

    async def rebind_operation_for_complete_transcript(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        account_id: str | None,
        model: str | None,
        request_text: str,
        expected_recovery_dispatch_count: int | None = None,
        rebind_claim_id: str | None = None,
    ) -> DurableBridgeOperationSnapshot | None:
        """Atomically replace a pending operation with a complete replay.

        Transcript recovery must not expose a retryable ``failed`` row between
        the old-anchor retirement and the replay rebind. Keep the owner fence,
        operation validation, spool reset, and new submitted body in one write
        transaction so a failed rebind leaves the original operation fenced.

        A supplied ``expected_recovery_dispatch_count`` is a compare-and-set
        claim and advances the recovery generation so late events and
        concurrent recovery attempts remain fenced.  A supplied
        ``rebind_claim_id`` is the durable token written to the row so the
        pre-dispatch compensation can prove which attempt committed the
        generation, fencing compensation to the recovery attempt that
        actually committed.
        """
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            operation_filters = [
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
                HttpBridgeOperationRecord.state.in_(("submitted", "unknown")),
                HttpBridgeOperationRecord.response_id.is_(None),
            ]
            if expected_recovery_dispatch_count is not None:
                # Recovery is a compare-and-set claim. A second concurrent
                # recovery must not rebind the row after the first caller
                # advances its dispatch generation.
                operation_filters.append(
                    HttpBridgeOperationRecord.recovery_dispatch_count == expected_recovery_dispatch_count
                )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord).where(*operation_filters).with_for_update()
            )
            if owner_exists is None or operation is None:
                await self._session.rollback()
                return None
            rebound_from_session_id = operation.session_id
            rebound_from_account_id = operation.account_id
            rebound_from_model = operation.model
            rebound_from_parent_response_id = operation.parent_response_id
            rebound_from_request_text = operation.request_text
            # Recovery may rebind an operation that was using the chunked
            # spool. Clear both spool backends before the replacement starts;
            # otherwise stale chunks would be mixed with the new transcript
            # and would also block undispatched rollback detection.
            await self._delete_operation_spool_material((operation_id,))
            operation.account_id = account_id
            operation.model = model
            operation.parent_response_id = None
            operation.request_text = request_text
            operation.state = "submitted"
            operation.response_id = None
            operation.event_bytes = 0
            operation.event_spool_complete = False
            operation.spool_format = HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1
            operation.response_output_items_json = None
            operation.response_output_items_complete = False
            operation.response_replay_input_json = None
            operation.response_replay_input_complete = False
            operation.response_replay_input_turn_count = 0
            operation.transcript_version = 0
            if expected_recovery_dispatch_count is not None:
                # Advance the generation for the complete-transcript recovery.
                # This makes a successful rebind visible to a concurrent
                # caller that read the same prior generation before awaiting
                # transcript reconstruction.
                operation.recovery_dispatch_count += 1
            # Write the durable claim token so the pre-dispatch compensation
            # can prove which attempt committed the generation.  The token
            # is unique per recovery attempt; a losing caller's compensation
            # presents its own token and cannot match the winner's row.
            operation.rebind_claim_id = rebind_claim_id
            operation.updated_at = utcnow()
            snapshot = _to_operation_snapshot(
                operation,
                rebound=True,
                rebound_from_session_id=rebound_from_session_id,
                rebound_from_account_id=rebound_from_account_id,
                rebound_from_model=rebound_from_model,
                rebound_from_parent_response_id=rebound_from_parent_response_id,
                rebound_from_request_text=rebound_from_request_text,
            )
            await self._session.commit()
        return snapshot

    async def get_operation(self, *, operation_id: str) -> DurableBridgeOperationSnapshot | None:
        operation = await self._session.scalar(
            select(HttpBridgeOperationRecord).where(HttpBridgeOperationRecord.operation_id == operation_id)
        )
        return _to_operation_snapshot(operation) if operation is not None else None

    async def abandon_stale_operations(
        self,
        *,
        cutoff: datetime,
        lease_expired_before: datetime,
        protected_operation_ids: Collection[str] = (),
        batch_size: int = _PURGE_CLOSED_BATCH_SIZE,
        scan_cursor: DurableBridgeOperationAbandonmentScanCursor | None = None,
    ) -> DurableBridgeOperationAbandonmentSweep:
        """Fence stale ownerless ambiguous operations without replaying them.

        The candidate read and the conditional update run in one writer
        transaction. PostgreSQL locks the operation and owning session on the
        normal bounded-predicate path while SQLite is serialized by
        ``sqlite_writer_section``. An oversized protection snapshot is read in
        finite pages without an expanding predicate; the caller resumes from
        the returned keyset cursor on the next sweep. Its final updates still
        compare every value that can change the abandonment decision, including
        durable event-spool progress, so a recovery claim, owner renewal, or
        status event that wins the race leaves the row untouched.
        """
        now = utcnow()
        if batch_size <= 0:
            return DurableBridgeOperationAbandonmentSweep(abandonments=(), next_cursor=None)
        protected_ids = tuple(
            dict.fromkeys(str(operation_id) for operation_id in protected_operation_ids if operation_id)
        )
        protected_id_set = frozenset(protected_ids)
        # A large snapshot cannot be represented by one expanding ``NOT IN``
        # predicate safely; the bounded-page path below filters it in memory.
        use_bounded_protection = len(protected_ids) > _PROTECTED_OPERATION_ID_SAFE_LIMIT
        ambiguous_states = ("unknown", "acknowledged")
        stale_owner = or_(
            HttpBridgeSessionRecord.lease_expires_at.is_(None),
            HttpBridgeSessionRecord.lease_expires_at <= lease_expired_before,
        )
        candidate_filter = [
            HttpBridgeOperationRecord.state.in_(ambiguous_states),
            HttpBridgeOperationRecord.updated_at < cutoff,
            stale_owner,
        ]
        if protected_ids and not use_bounded_protection:
            candidate_filter.append(~HttpBridgeOperationRecord.operation_id.in_(protected_ids))

        abandoned: list[DurableBridgeOperationAbandonment] = []
        next_cursor: DurableBridgeOperationAbandonmentScanCursor | None = None
        async with sqlite_writer_section():
            candidates = []
            cursor = scan_cursor if use_bounded_protection else None
            scanned_rows = 0
            while len(candidates) < batch_size and (
                not use_bounded_protection or scanned_rows < _PROTECTED_OPERATION_SCAN_BUDGET
            ):
                page_filter = list(candidate_filter)
                if cursor is not None:
                    # Best-effort keyset resume: on SQLite a row whose
                    # ``updated_at`` was stamped by ``onupdate`` shares the
                    # cursor row's second but not its text form, so it is
                    # neither ``>`` nor ``==`` the bound cursor value and is
                    # skipped until the cursor wraps to ``None``. The sweep
                    # still converges because every pass restarts from the
                    # oldest unprotected row once the scan reaches the end.
                    page_filter.append(
                        or_(
                            HttpBridgeOperationRecord.updated_at > cursor.updated_at,
                            and_(
                                HttpBridgeOperationRecord.updated_at == cursor.updated_at,
                                HttpBridgeOperationRecord.operation_id > cursor.operation_id,
                            ),
                        )
                    )
                page_size = batch_size
                if use_bounded_protection:
                    page_size = min(
                        _PROTECTED_OPERATION_ID_SAFE_LIMIT,
                        _PROTECTED_OPERATION_SCAN_BUDGET - scanned_rows,
                    )
                statement = (
                    select(
                        HttpBridgeOperationRecord,
                        HttpBridgeSessionRecord.owner_instance_id,
                        HttpBridgeSessionRecord.owner_epoch,
                        HttpBridgeOperationRecord.event_bytes,
                    )
                    .join(
                        HttpBridgeSessionRecord,
                        HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
                    )
                    .where(*page_filter)
                    .order_by(
                        HttpBridgeOperationRecord.updated_at.asc(),
                        HttpBridgeOperationRecord.operation_id.asc(),
                    )
                    .limit(page_size)
                )
                statement = statement.with_for_update()
                selected = await self._session.execute(statement)
                page = list(selected.all())
                if not page:
                    # Reaching the end after a prior cursor wraps the next
                    # heartbeat to the beginning of the keyset.
                    next_cursor = None
                    break
                if use_bounded_protection:
                    scanned_rows += len(page)
                    candidates.extend(row for row in page if str(row[0].operation_id) not in protected_id_set)
                    last_operation = page[-1][0]
                    next_cursor = DurableBridgeOperationAbandonmentScanCursor(
                        updated_at=last_operation.updated_at,
                        operation_id=str(last_operation.operation_id),
                    )
                    if len(candidates) >= batch_size:
                        candidates = candidates[:batch_size]
                        break
                    cursor = next_cursor
                    if len(page) < page_size:
                        next_cursor = None
                        break
                    if scanned_rows >= _PROTECTED_OPERATION_SCAN_BUDGET:
                        break
                else:
                    candidates = page
                    break
            for operation, owner_instance_id, owner_epoch, candidate_event_bytes in candidates:
                source_state = str(operation.state)
                candidate_updated_at = operation.updated_at
                candidate_event_bytes = int(candidate_event_bytes or 0)
                owner_predicates = [
                    HttpBridgeSessionRecord.id == operation.session_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                ]
                if owner_instance_id is None:
                    owner_predicates.extend(
                        (
                            HttpBridgeSessionRecord.owner_instance_id.is_(None),
                            or_(
                                HttpBridgeSessionRecord.lease_expires_at.is_(None),
                                HttpBridgeSessionRecord.lease_expires_at <= lease_expired_before,
                            ),
                        )
                    )
                    owner_lease_outcome = "ownerless"
                else:
                    owner_predicates.extend(
                        (
                            HttpBridgeSessionRecord.owner_instance_id == owner_instance_id,
                            or_(
                                HttpBridgeSessionRecord.lease_expires_at.is_(None),
                                HttpBridgeSessionRecord.lease_expires_at <= lease_expired_before,
                            ),
                        )
                    )
                    owner_lease_outcome = "expired"
                # The inactivity clock is compared against ``cutoff`` rather
                # than for equality with the loaded candidate value. SQLite
                # stores the ``onupdate=func.now()`` timestamp written by the
                # event appenders as second-precision text while the ORM
                # binds the loaded datetime back with microseconds, so an
                # equality predicate never matches the rows this sweep
                # exists for. Any competing progress, claim, or renewal write
                # stamps ``updated_at`` at roughly ``now``, which is never
                # older than ``cutoff``, so the race fence is preserved.
                compare_and_set = await self._session.execute(
                    update(HttpBridgeOperationRecord)
                    .where(
                        HttpBridgeOperationRecord.operation_id == operation.operation_id,
                        HttpBridgeOperationRecord.state == source_state,
                        HttpBridgeOperationRecord.updated_at < cutoff,
                        HttpBridgeOperationRecord.event_bytes == candidate_event_bytes,
                        exists(select(HttpBridgeSessionRecord.id).where(*owner_predicates)),
                    )
                    .values(state="abandoned", updated_at=now)
                )
                if not getattr(compare_and_set, "rowcount", 0):
                    continue
                age_seconds = max(0.0, (to_utc_naive(now) - to_utc_naive(candidate_updated_at)).total_seconds())
                abandoned.append(
                    DurableBridgeOperationAbandonment(
                        source_state=source_state,
                        age_seconds=min(age_seconds, float(_ABANDONMENT_LOG_AGE_CAP_SECONDS)),
                        owner_lease_outcome=owner_lease_outcome,
                        session_hash=durable_bridge_hash(operation.session_id)[:16],
                    )
                )
            await self._session.commit()
        return DurableBridgeOperationAbandonmentSweep(
            abandonments=tuple(abandoned),
            next_cursor=next_cursor if use_bounded_protection else None,
        )

    async def reset_operation_event_spool(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        on_new_attempt: Callable[[str], None] | None = None,
    ) -> bool:
        """Start a fresh transcript for a server-owned ambiguous retry."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id == operation_id,
                    HttpBridgeOperationRecord.session_id == session_id,
                    HttpBridgeOperationRecord.state.not_in(("completed", "incomplete", "abandoned")),
                )
                .with_for_update()
            )
            if owner_exists is None or operation is None or operation.state == "abandoned":
                await self._session.rollback()
                return False
            await self._delete_operation_spool_material((operation_id,))
            operation.event_bytes = 0
            operation.event_spool_complete = False
            # The phase fences the terminal write of one attempt only. A fresh
            # transcript is a fresh attempt, so it must not inherit a previous
            # attempt's recorded outcome (``failed`` rows are resettable).
            operation.terminal_append_phase = HTTP_BRIDGE_TERMINAL_APPEND_PHASE_PENDING
            operation.spool_format = HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1
            operation.updated_at = utcnow()
            if on_new_attempt is not None:
                on_new_attempt(operation_id)
            await self._session.commit()
        return True

    async def claim_unknown_operation_for_recovery(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        max_recovery_dispatches: int | None = None,
        on_new_attempt: Callable[[str], None] | None = None,
    ) -> bool:
        """Atomically claim an UNKNOWN operation for one recovery attempt.

        Recovery admission can be reached by multiple reconnects at once. A
        reset followed by a later state transition leaves a window where each
        reconnect can observe UNKNOWN and submit the same operation. Keep the
        owner fence, state transition, and transcript reset in one serialized
        write so exactly one caller can move UNKNOWN back to SUBMITTED.
        """
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id == operation_id,
                    HttpBridgeOperationRecord.session_id == session_id,
                    HttpBridgeOperationRecord.state == "unknown",
                )
                .with_for_update()
            )
            if owner_exists is None or operation is None or operation.state == "abandoned":
                await self._session.rollback()
                return False
            if max_recovery_dispatches is not None and operation.recovery_dispatch_count >= max_recovery_dispatches:
                await self._session.rollback()
                return False
            await self._delete_operation_spool_material((operation_id,))
            operation.state = "submitted"
            operation.response_id = None
            operation.recovery_dispatch_count += 1
            operation.event_bytes = 0
            operation.event_spool_complete = False
            operation.spool_format = HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1
            operation.updated_at = utcnow()
            if on_new_attempt is not None:
                on_new_attempt(operation_id)
            await self._session.commit()
        return True

    async def mark_operation_unknown(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        restore_recovery_dispatch_claim: bool = False,
    ) -> bool:
        """Fence an ambiguously dispatched SUBMITTED operation as UNKNOWN.

        The operation event reader can race the send-failure cleanup. Lock the
        row before changing it and leave an already acknowledged or terminal
        operation untouched; those states carry stronger evidence than the
        transport exception and must never be downgraded to UNKNOWN.
        """
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id == operation_id,
                    HttpBridgeOperationRecord.session_id == session_id,
                )
                .with_for_update()
            )
            if owner_exists is None or operation is None or operation.state == "abandoned":
                await self._session.rollback()
                return False
            if operation.state == "submitted":
                operation.state = "unknown"
                if restore_recovery_dispatch_claim and operation.recovery_dispatch_count > 0:
                    operation.recovery_dispatch_count -= 1
                operation.updated_at = utcnow()
            elif (
                restore_recovery_dispatch_claim
                and operation.state == "unknown"
                and operation.recovery_dispatch_count > 0
            ):
                # A concurrent cleanup may have fenced the row first. The
                # caller still owns a proven pre-dispatch recovery claim, so
                # refund exactly that claim while retaining UNKNOWN.
                operation.recovery_dispatch_count -= 1
                operation.updated_at = utcnow()
            await self._session.commit()
        return True

    async def mark_operation_rejected(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        recovery_checkpoint: tuple[str, str] | None = None,
    ) -> bool:
        """Fence a dispatched-but-proven-rejected SUBMITTED operation as FAILED.

        A deterministic peer rejection (for example a websocket close 1009
        raised before the frame was parsed) proves the operation never
        executed upstream, so the row can take the explicit-failure terminal
        immediately instead of lingering as submitted: ``record_operation``
        rebinds a later identical attempt off a failed row, while a
        submitted row would fence that attempt behind a 503
        ``upstream_operation_status_unknown``. Lock the row before changing
        it and leave an acknowledged or terminal operation untouched; those
        states carry stronger evidence than the transport rejection.

        If this send created an UNKNOWN checkpoint, remove that exact request's
        checkpoint in the same transaction. A claimed replay remains consumed.
        """
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id == operation_id,
                    HttpBridgeOperationRecord.session_id == session_id,
                    HttpBridgeOperationRecord.state == "submitted",
                    HttpBridgeOperationRecord.response_id.is_(None),
                    HttpBridgeOperationRecord.event_bytes == 0,
                )
                .with_for_update()
            )
            if owner_exists is None or operation is None:
                await self._session.rollback()
                return False
            if await self._operation_has_spool_material(operation_id):
                await self._session.rollback()
                return False
            if recovery_checkpoint is not None:
                fingerprint, request_id = recovery_checkpoint
                checkpoint = await self._session.execute(
                    delete(HttpBridgeRecoveryAttemptRecord).where(
                        HttpBridgeRecoveryAttemptRecord.session_id == session_id,
                        HttpBridgeRecoveryAttemptRecord.request_fingerprint == fingerprint,
                        HttpBridgeRecoveryAttemptRecord.request_id == request_id,
                        HttpBridgeRecoveryAttemptRecord.state == HttpBridgeRecoveryAttemptState.UNKNOWN,
                        HttpBridgeRecoveryAttemptRecord.response_id.is_(None),
                    )
                )
                if not getattr(checkpoint, "rowcount", 0):
                    await self._session.rollback()
                    return False
            operation.state = "failed"
            operation.updated_at = utcnow()
            await self._session.commit()
        return True

    async def rollback_operation_before_dispatch(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        restore_rebound: bool = False,
        rebound_from_session_id: str | None = None,
        rebound_from_account_id: str | None = None,
        rebound_from_model: str | None = None,
        rebound_from_parent_response_id: str | None = None,
        rebound_from_request_text: str | None = None,
        expected_recovery_dispatch_count: int | None = None,
        rebind_claim_id: str | None = None,
    ) -> bool:
        """Undo an operation transition that never reached upstream."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            rollback_filters = [
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
                HttpBridgeOperationRecord.state == "submitted",
                HttpBridgeOperationRecord.response_id.is_(None),
                HttpBridgeOperationRecord.event_bytes == 0,
            ]
            if expected_recovery_dispatch_count is not None:
                # Mirror the rebind's compare-and-set claim: only the exact
                # generation this caller advanced may be rolled back, so a
                # concurrent recovery's generation is never undone.
                rollback_filters.append(
                    HttpBridgeOperationRecord.recovery_dispatch_count == expected_recovery_dispatch_count + 1
                )
            if rebind_claim_id is not None:
                # The durable claim token fences compensation to the recovery
                # attempt that actually committed.  A losing caller whose
                # rebind raised before reading the row cannot present the
                # winner's token, so the winner's generation is never refunded.
                rollback_filters.append(HttpBridgeOperationRecord.rebind_claim_id == rebind_claim_id)
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord).where(*rollback_filters).with_for_update()
            )
            if owner_exists is None or operation is None:
                await self._session.rollback()
                return False
            if await self._operation_has_spool_material(operation_id):
                await self._session.rollback()
                return False
            if restore_rebound:
                operation.state = "failed"
                operation.event_spool_complete = False
                if expected_recovery_dispatch_count is not None:
                    # Rebind increments the generation before dispatch. A
                    # pre-dispatch rollback must refund that exact claim so a
                    # later retry can claim the same generation safely.
                    operation.recovery_dispatch_count = expected_recovery_dispatch_count
                if rebound_from_session_id is not None:
                    operation.session_id = rebound_from_session_id
                    operation.account_id = rebound_from_account_id
                    operation.model = rebound_from_model
                    operation.parent_response_id = rebound_from_parent_response_id
                if rebound_from_request_text is not None:
                    # The rebind replaced the body with the recovery replay.
                    # Restoring the original body alongside the rebound
                    # identities prevents a refunded generation from
                    # re-dispatching the recovery replay text.
                    operation.request_text = rebound_from_request_text
                operation.updated_at = utcnow()
            else:
                await self._session.delete(operation)
            await self._session.commit()
        return True

    async def get_operation_by_fingerprint(
        self,
        *,
        request_fingerprint: str,
        api_key_scope: str | None = None,
    ) -> DurableBridgeOperationSnapshot | None:
        statement = select(HttpBridgeOperationRecord).where(
            HttpBridgeOperationRecord.request_fingerprint == request_fingerprint
        )
        if api_key_scope is not None:
            statement = statement.join(
                HttpBridgeSessionRecord,
                HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
            ).where(HttpBridgeSessionRecord.api_key_scope == api_key_scope)
        operation = await self._session.scalar(statement)
        return _to_operation_snapshot(operation) if operation is not None else None

    async def get_operation_events(self, *, operation_id: str, max_bytes: int = 8 * 1024 * 1024) -> list[str]:
        operation = (
            await self._session.execute(
                select(
                    HttpBridgeOperationRecord.spool_format,
                    HttpBridgeOperationRecord.event_bytes,
                ).where(HttpBridgeOperationRecord.operation_id == operation_id)
            )
        ).one_or_none()
        if operation is None:
            return []
        spool_format = str(operation.spool_format)
        if type(operation.event_bytes) is not int:
            return []
        expected_event_bytes = operation.event_bytes
        if expected_event_bytes < 0 or expected_event_bytes > max_bytes:
            return []
        if spool_format == HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1:
            result = await self._session.execute(
                select(HttpBridgeOperationEvent.event_text)
                .where(HttpBridgeOperationEvent.operation_id == operation_id)
                .order_by(HttpBridgeOperationEvent.sequence_number.asc())
            )
            events = [str(value) for value in result.scalars().all()]
            if sum(len(event.encode("utf-8")) for event in events) != expected_event_bytes:
                return []
            return events
        if spool_format != HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2:
            return []

        chunks = (
            await self._session.execute(
                select(HttpBridgeOperationEventChunk)
                .where(HttpBridgeOperationEventChunk.operation_id == operation_id)
                .order_by(HttpBridgeOperationEventChunk.first_sequence_number.asc())
            )
        ).scalars()
        expected_sequence = 1
        total_event_count = 0
        remaining_bytes = expected_event_bytes
        events: list[str] = []
        for chunk in chunks:
            if type(chunk.event_count) is not int or not isinstance(chunk.payload, bytes):
                return []
            if chunk.first_sequence_number != expected_sequence:
                return []
            total_event_count += chunk.event_count
            if total_event_count > DURABLE_BRIDGE_TRANSCRIPT_MAX_EVENTS:
                return []
            try:
                decoded = decode_durable_bridge_transcript_chunk(
                    codec=chunk.codec,
                    payload=bytes(chunk.payload),
                    event_count=chunk.event_count,
                    uncompressed_bytes=chunk.uncompressed_bytes,
                    payload_sha256=chunk.payload_sha256,
                    max_uncompressed_bytes=remaining_bytes + 4 * chunk.event_count,
                )
            except DurableBridgeTranscriptDecodeError:
                return []
            decoded_bytes = sum(len(event.encode("utf-8")) for event in decoded)
            if decoded_bytes > remaining_bytes:
                return []
            events.extend(decoded)
            remaining_bytes -= decoded_bytes
            expected_sequence += chunk.event_count
        return events if remaining_bytes == 0 else []

    async def get_operation_by_response_id(self, *, response_id: str) -> DurableBridgeOperationSnapshot | None:
        operation = await self._session.scalar(
            select(HttpBridgeOperationRecord).where(
                HttpBridgeOperationRecord.response_id == response_id,
                HttpBridgeOperationRecord.state.in_(("completed", "incomplete")),
            )
        )
        return _to_operation_snapshot(operation) if operation is not None else None

    async def get_replayable_transcript(
        self,
        *,
        response_id: str,
        max_turns: int = 128,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> list[DurableBridgeTranscriptTurn] | None:
        """Return a complete parent-response chain, newest turn last.

        Missing request bodies, truncated event spools, or a broken parent
        chain make the transcript ineligible for reconstruction.
        """
        turns: list[DurableBridgeTranscriptTurn] = []
        visited: set[str] = set()
        total_bytes = 0
        current_response_id: str | None = response_id
        while current_response_id is not None:
            if current_response_id in visited or len(turns) >= max_turns:
                return None
            visited.add(current_response_id)
            operation = await self.get_operation_by_response_id(response_id=current_response_id)
            if operation is None or operation.request_text is None or not operation.event_spool_complete:
                return None
            remaining_event_bytes = max_bytes - total_bytes - len(operation.request_text.encode("utf-8"))
            if remaining_event_bytes < 0:
                return None
            events = await self.get_operation_events(
                operation_id=operation.operation_id,
                max_bytes=remaining_event_bytes,
            )
            if not events or not any(
                "response.completed" in event or "response.incomplete" in event for event in events
            ):
                return None
            turn_bytes = len(operation.request_text.encode("utf-8")) + sum(
                len(event.encode("utf-8")) for event in events
            )
            total_bytes += turn_bytes
            if total_bytes > max_bytes:
                return None
            turns.append(DurableBridgeTranscriptTurn(operation=operation, events=tuple(events)))
            current_response_id = operation.parent_response_id
        turns.reverse()
        return turns

    async def get_complete_transcript(
        self,
        *,
        response_id: str,
        max_turns: int = 256,
        max_bytes: int = 8 * 1024 * 1024,
        api_key_scope: str | None = None,
    ) -> list[DurableBridgeTranscriptTurn] | DurableBridgeTranscriptRejected | None:
        """Return the request/output chain without requiring SSE spool replay.

        Complete transcript recovery only needs the canonical request body and
        terminal response output for each parent turn. The event spool remains
        independently bounded and may be incomplete without invalidating this
        reconstruction path.

        The return value distinguishes three outcomes so the recovery reader
        can fail closed for the wrong reason:

        - a non-empty ``list`` of turns: the chain is complete and bounded;
        - ``None``: the anchor genuinely has no completed operation (a legacy
          transcript that was never persisted), so a client-supplied root may
          still be a usable recovery source;
        - ``DURABLE_BRIDGE_TRANSCRIPT_REJECTED``: the anchor resolves to a
          completed operation whose chain a recovery control rejected (cycle,
          over-bound, unprovable depth, or an incomplete snapshot). The reader
          MUST NOT fall back to the client's unanchored root in this case.
        """
        turns: list[DurableBridgeTranscriptTurn] = []
        represented_turns = 0
        visited: set[str] = set()
        total_bytes = 0
        current_response_id: str | None = response_id
        while current_response_id is not None:
            if current_response_id in visited:
                # A repeated response id is a durable chain cycle, not a
                # missing chain: the reader must not fall back to the client
                # root for it.
                return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
            if represented_turns >= max_turns:
                return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
            visited.add(current_response_id)
            statement = (
                select(HttpBridgeOperationRecord)
                .join(
                    HttpBridgeSessionRecord,
                    HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
                )
                .where(
                    HttpBridgeOperationRecord.response_id == current_response_id,
                    HttpBridgeOperationRecord.state == "completed",
                )
                .order_by(HttpBridgeOperationRecord.updated_at.desc())
                .limit(1)
            )
            if api_key_scope is not None:
                statement = statement.where(HttpBridgeSessionRecord.api_key_scope == api_key_scope)
            operation = await self._session.scalar(statement)
            if operation is None:
                # The first iteration finds no completed operation for the
                # anchor at all: a genuinely absent legacy transcript. A later
                # iteration loses its parent, which is a broken chain rather
                # than an absent one.
                return None if not turns else DURABLE_BRIDGE_TRANSCRIPT_REJECTED
            snapshot = _to_operation_snapshot(operation)
            if snapshot is not None and snapshot.response_replay_input_complete and snapshot.response_replay_input_json:
                # The turn-count migration uses zero for pre-existing rows.  A
                # complete snapshot with that sentinel has unknown historical
                # depth, so treating it as one could bypass the configured
                # max-turns bound.  Fail closed until a trustworthy count is
                # available.
                if snapshot.response_replay_input_turn_count <= 0:
                    return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
                # A complete replay snapshot replaces the oldest retained
                # ancestor, but the newer turns already collected still carry
                # the continuation that led to the requested response. Keep
                # them so recovery does not silently skip the tail of a long
                # session.
                try:
                    replay_input = json.loads(snapshot.response_replay_input_json)
                    original_payload = json.loads(snapshot.request_text or "")
                except (TypeError, ValueError, json.JSONDecodeError):
                    replay_input = None
                    original_payload = None
                if (
                    isinstance(replay_input, list)
                    and len(snapshot.response_replay_input_json.encode("utf-8")) <= max_bytes
                    and isinstance(original_payload, dict)
                ):
                    replay_payload = dict(original_payload)
                    replay_payload.pop("previous_response_id", None)
                    replay_payload.pop("stream", None)
                    replay_payload["type"] = "response.create"
                    replay_payload["input"] = replay_input
                    # The synthetic request carries the original payload
                    # fields as well as the self-contained replay input. Count
                    # the exact serialized request so retained instructions,
                    # tools, or metadata cannot bypass the byte bound.
                    synthetic_request_text = json.dumps(replay_payload, ensure_ascii=True, separators=(",", ":"))
                    snapshot_bytes = len(synthetic_request_text.encode("utf-8"))
                    snapshot_turn_count = max(1, snapshot.response_replay_input_turn_count)
                    if represented_turns + snapshot_turn_count > max_turns or total_bytes + snapshot_bytes > max_bytes:
                        return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
                    synthetic_operation = replace(
                        snapshot,
                        parent_response_id=None,
                        request_text=synthetic_request_text,
                    )
                    turns.append(
                        DurableBridgeTranscriptTurn(
                            operation=synthetic_operation,
                            events=(),
                            response_output_items_json=snapshot.response_output_items_json or "[]",
                            replay_input_includes_response_output=True,
                            represented_turn_count=snapshot_turn_count,
                        )
                    )
                    turns.reverse()
                    return turns
            if (
                snapshot.request_text is None
                or not snapshot.response_output_items_complete
                or not snapshot.response_output_items_json
            ):
                # The operation exists but its body or terminal output is
                # incomplete: a recovery control rejected the chain.
                return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
            persisted_turn_count = int(snapshot.response_replay_input_turn_count or 0)
            if snapshot.parent_response_id is None and persisted_turn_count <= 0:
                # Root requests can contain an arbitrary client-supplied
                # history. Without a persisted snapshot there is no
                # trustworthy turn count, so representing the whole request as
                # one turn could bypass the configured replay bound.
                return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
            represented_turn_count = max(1, persisted_turn_count)
            turn_bytes = len(snapshot.request_text.encode("utf-8")) + len(
                snapshot.response_output_items_json.encode("utf-8")
            )
            total_bytes += turn_bytes
            if total_bytes > max_bytes or represented_turns + represented_turn_count > max_turns:
                return DURABLE_BRIDGE_TRANSCRIPT_REJECTED
            turns.append(
                DurableBridgeTranscriptTurn(
                    operation=snapshot,
                    events=(),
                    response_output_items_json=snapshot.response_output_items_json,
                    represented_turn_count=represented_turn_count,
                )
            )
            represented_turns += represented_turn_count
            current_response_id = snapshot.parent_response_id
        turns.reverse()
        return turns

    async def purge_operation_spool_batch(
        self,
        *,
        cutoff: datetime,
        batch_size: int = DURABLE_BRIDGE_OPERATION_SPOOL_PURGE_BATCH_SIZE,
    ) -> DurableBridgeOperationPurgeBatchResult:
        """Delete eligible transcript material past retention.

        Nonterminal rows are purgeable only after their owning session is
        ownerless or its lease has expired. Recheck that predicate in the
        delete transaction so an in-flight operation cannot lose its
        duplicate-suppression ledger between selection and deletion.
        """
        terminal_states = ("completed", "incomplete", "failed", "abandoned")
        # UNKNOWN is an ambiguous, still-live operation while its owner lease
        # is active. Treat it like the other nonterminal states so retention
        # cannot delete the duplicate-suppression fence during a long-running
        # server-indefinite recovery attempt.
        nonterminal_states = ("submitted", "acknowledged", "unknown")
        stale_owner = or_(
            HttpBridgeSessionRecord.owner_instance_id.is_(None),
            HttpBridgeSessionRecord.lease_expires_at.is_(None),
            HttpBridgeSessionRecord.lease_expires_at < utcnow(),
        )
        stale_nonterminal = and_(
            HttpBridgeOperationRecord.state.in_(nonterminal_states),
            exists(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
                    stale_owner,
                )
                .correlate(HttpBridgeOperationRecord)
            ),
        )
        purgeable = or_(HttpBridgeOperationRecord.state.in_(terminal_states), stale_nonterminal)
        async with sqlite_writer_section():
            selected = await self._session.execute(
                select(HttpBridgeOperationRecord)
                .join(
                    HttpBridgeSessionRecord,
                    HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
                )
                .where(HttpBridgeOperationRecord.updated_at < cutoff, purgeable)
                .order_by(HttpBridgeOperationRecord.updated_at.asc())
                .limit(batch_size)
                .with_for_update()
            )
            # The joined FOR UPDATE locks both the operation and owning
            # session on PostgreSQL, serializing retention deletion with
            # claim_session() on the same continuity row.
            operation_ids = [str(operation.operation_id) for operation in selected.scalars().all()]
            if not operation_ids:
                await self._session.commit()
                return DurableBridgeOperationPurgeBatchResult(
                    selected_operations=0,
                    deleted_operations=0,
                )
            deleted = await self._session.execute(
                delete(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id.in_(operation_ids),
                    HttpBridgeOperationRecord.updated_at < cutoff,
                    purgeable,
                )
                .returning(HttpBridgeOperationRecord.operation_id)
            )
            deleted_ids = [str(value) for value in deleted.scalars().all()]
            if deleted_ids:
                await self._delete_operation_spool_material(deleted_ids)
            await self._session.commit()
        return DurableBridgeOperationPurgeBatchResult(
            selected_operations=len(operation_ids),
            deleted_operations=len(deleted_ids),
        )

    async def purge_operation_spool(
        self,
        *,
        cutoff: datetime,
        batch_size: int = DURABLE_BRIDGE_OPERATION_SPOOL_PURGE_BATCH_SIZE,
    ) -> int:
        """Delete one eligible transcript batch and return actual deletes."""
        result = await self.purge_operation_spool_batch(cutoff=cutoff, batch_size=batch_size)
        return result.deleted_operations

    async def append_operation_event_chunk(
        self,
        *,
        events: Sequence[DurableBridgeOperationEventInput],
        max_bytes: int,
    ) -> bool:
        """Append one compressed v2 chunk under the durable owner fence."""
        if not events:
            return True
        first = events[0]
        if any(
            event.operation_id != first.operation_id
            or event.session_id != first.session_id
            or event.instance_id != first.instance_id
            or event.owner_epoch != first.owner_epoch
            for event in events
        ):
            return False
        event_texts = [event.event_text for event in events]
        event_bytes = sum(len(event_text.encode("utf-8")) for event_text in event_texts)
        if event_bytes > max_bytes:
            return False
        if not await self._chunk_append_preflight_allows_encoding(
            operation_id=first.operation_id,
            session_id=first.session_id,
            instance_id=first.instance_id,
            owner_epoch=first.owner_epoch,
            event_bytes=event_bytes,
            event_count=len(event_texts),
            max_bytes=max_bytes,
        ):
            return False
        try:
            encoded = await asyncio.to_thread(encode_durable_bridge_transcript_chunk, event_texts)
        except ValueError:
            return False
        async with sqlite_writer_section():
            locked_operation = await self._lock_operation_for_chunk_append(
                operation_id=first.operation_id,
                session_id=first.session_id,
                instance_id=first.instance_id,
                owner_epoch=first.owner_epoch,
            )
            if locked_operation is None:
                return False
            operation, append_allowed = locked_operation
            if not append_allowed:
                await self._session.rollback()
                return False
            if int(operation.event_bytes or 0) + event_bytes > max_bytes:
                operation.event_spool_complete = False
                await self._session.commit()
                return False
            first_sequence_number = await self._next_operation_chunk_sequence(first.operation_id)
            if first_sequence_number - 1 + len(event_texts) > DURABLE_BRIDGE_TRANSCRIPT_MAX_EVENTS:
                operation.event_spool_complete = False
                await self._session.commit()
                return False
            self._session.add(
                HttpBridgeOperationEventChunk(
                    operation_id=first.operation_id,
                    first_sequence_number=first_sequence_number,
                    event_count=encoded.event_count,
                    codec=encoded.codec,
                    uncompressed_bytes=encoded.uncompressed_bytes,
                    payload=encoded.payload,
                    payload_sha256=encoded.payload_sha256,
                )
            )
            operation.spool_format = HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2
            operation.event_bytes = int(operation.event_bytes or 0) + event_bytes
            await self._session.commit()
        return True

    async def append_terminal_operation_chunk(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        event_text: str,
        max_bytes: int,
        state: str,
        expected_recovery_dispatch_count: int | None = None,
        response_id: str | None = None,
        complete_spool: bool = True,
        attempt_guard: Callable[[], bool] | None = None,
    ) -> bool:
        """Append a terminal v2 chunk and expose its outcome atomically."""
        if attempt_guard is not None and not attempt_guard():
            return False
        event_bytes = len(event_text.encode("utf-8"))
        preflight_allows_encoding = await self._chunk_append_preflight_allows_encoding(
            operation_id=operation_id,
            session_id=session_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            event_bytes=event_bytes,
            event_count=1,
            max_bytes=max_bytes,
        )
        try:
            encoded = (
                await asyncio.to_thread(encode_durable_bridge_transcript_chunk, (event_text,))
                if preflight_allows_encoding
                else None
            )
        except ValueError:
            encoded = None
        async with sqlite_writer_section():
            locked_operation = await self._lock_operation_for_chunk_append(
                operation_id=operation_id,
                session_id=session_id,
                instance_id=instance_id,
                owner_epoch=owner_epoch,
                expected_recovery_dispatch_count=expected_recovery_dispatch_count,
            )
            if locked_operation is None:
                return False
            if attempt_guard is not None and not attempt_guard():
                await self._session.rollback()
                return False
            operation, append_allowed = locked_operation
            if not append_allowed:
                if operation.terminal_append_phase in _HTTP_BRIDGE_TERMINAL_APPEND_RECORDED_PHASES:
                    # A terminal outcome is already recorded for this dispatch:
                    # keep it verbatim instead of restamping ``state`` from a
                    # duplicate or late terminal write.
                    await self._session.rollback()
                    return False
                operation.event_spool_complete = False
                operation.state = state
                if response_id is not None:
                    operation.response_id = response_id
                operation.updated_at = utcnow()
                await self._session.commit()
                return False
            if int(operation.event_bytes or 0) + event_bytes > max_bytes or encoded is None:
                operation.event_spool_complete = False
                operation.state = state
                if response_id is not None:
                    operation.response_id = response_id
                operation.updated_at = utcnow()
                await self._session.commit()
                return False
            first_sequence_number = await self._next_operation_chunk_sequence(operation_id)
            if first_sequence_number > DURABLE_BRIDGE_TRANSCRIPT_MAX_EVENTS:
                operation.event_spool_complete = False
                operation.state = state
                if response_id is not None:
                    operation.response_id = response_id
                operation.updated_at = utcnow()
                await self._session.commit()
                return False
            self._session.add(
                HttpBridgeOperationEventChunk(
                    operation_id=operation_id,
                    first_sequence_number=first_sequence_number,
                    event_count=encoded.event_count,
                    codec=encoded.codec,
                    uncompressed_bytes=encoded.uncompressed_bytes,
                    payload=encoded.payload,
                    payload_sha256=encoded.payload_sha256,
                )
            )
            operation.spool_format = HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2
            operation.event_bytes = int(operation.event_bytes or 0) + event_bytes
            operation.state = state
            if response_id is not None:
                operation.response_id = response_id
            operation.event_spool_complete = complete_spool
            # The terminal transcript block is committed with the outcome.
            # Recording the phase here is what makes a duplicate or late
            # terminal write observe a finished dispatch and refuse, while a
            # deferred ``complete_spool=False`` finalization is still allowed.
            operation.terminal_append_phase = HTTP_BRIDGE_TERMINAL_APPEND_PHASE_APPENDED
            operation.updated_at = utcnow()
            await self._session.commit()
        return True

    async def append_operation_event(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        event_text: str,
        max_bytes: int,
    ) -> bool:
        """Append one replayable SSE block under the durable owner fence."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id == operation_id,
                    HttpBridgeOperationRecord.session_id == session_id,
                    HttpBridgeOperationRecord.spool_format == HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
                )
                .with_for_update()
            )
            if owner_exists is None or operation is None or operation.state == "abandoned":
                await self._session.rollback()
                return False
            event_size = len(event_text.encode("utf-8"))
            if event_size > max_bytes or int(operation.event_bytes or 0) + event_size > max_bytes:
                operation.event_spool_complete = False
                await self._session.commit()
                return False
            next_sequence = await self._session.scalar(
                select(func.coalesce(func.max(HttpBridgeOperationEvent.sequence_number), 0) + 1).where(
                    HttpBridgeOperationEvent.operation_id == operation_id,
                )
            )
            sequence = int(next_sequence or 1)
            self._session.add(
                HttpBridgeOperationEvent(
                    operation_id=operation_id,
                    sequence_number=sequence,
                    # Include occurrence position so identical downstream
                    # blocks remain distinct in replay transcripts.
                    event_fingerprint=durable_bridge_hash(f"{sequence}:{event_text}"),
                    event_text=event_text,
                )
            )
            operation.event_bytes = int(operation.event_bytes or 0) + event_size
            await self._session.commit()
        return True

    async def append_terminal_operation_event(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        event_text: str,
        max_bytes: int,
        state: str,
        expected_recovery_dispatch_count: int | None = None,
        response_id: str | None = None,
        complete_spool: bool = True,
        attempt_guard: Callable[[], bool] | None = None,
    ) -> bool:
        """Append a terminal event and expose its operation state atomically."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            # ``expected_recovery_dispatch_count`` is opt-in: a caller that
            # claimed a recovery dispatch pins the generation it observed, and
            # a caller that never claimed one passes nothing rather than a
            # literal 0, so an operation retained from an older release with a
            # non-zero counter still settles.
            terminal_event_statement = select(HttpBridgeOperationRecord).where(
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
                HttpBridgeOperationRecord.spool_format == HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
            )
            if expected_recovery_dispatch_count is not None:
                terminal_event_statement = terminal_event_statement.where(
                    HttpBridgeOperationRecord.recovery_dispatch_count == expected_recovery_dispatch_count
                )
            operation = await self._session.scalar(terminal_event_statement.with_for_update())
            if owner_exists is None or operation is None or operation.state == "abandoned":
                await self._session.rollback()
                return False
            if attempt_guard is not None and not attempt_guard():
                await self._session.rollback()
                return False
            # Scoped to rows whose terminal outcome is already recorded: an
            # ordinary terminal append always observes its own row as
            # ``state = completed`` with an incomplete spool, because the relay
            # updates the operation state before appending.
            if operation.terminal_append_phase in _HTTP_BRIDGE_TERMINAL_APPEND_RECORDED_PHASES:
                await self._session.rollback()
                return False
            event_size = len(event_text.encode("utf-8"))
            persisted = event_size <= max_bytes and int(operation.event_bytes or 0) + event_size <= max_bytes
            if persisted:
                next_sequence = await self._session.scalar(
                    select(func.coalesce(func.max(HttpBridgeOperationEvent.sequence_number), 0) + 1).where(
                        HttpBridgeOperationEvent.operation_id == operation_id,
                    )
                )
                sequence = int(next_sequence or 1)
                self._session.add(
                    HttpBridgeOperationEvent(
                        operation_id=operation_id,
                        sequence_number=sequence,
                        event_fingerprint=durable_bridge_hash(f"{sequence}:{event_text}"),
                        event_text=event_text,
                    )
                )
                operation.event_bytes = int(operation.event_bytes or 0) + event_size
            else:
                operation.event_spool_complete = False
                # The terminal outcome is still authoritative even when the
                # transcript block cannot fit in the bounded spool. Expose
                # the failed state so an identical retry does not remain
                # fenced as an in-flight operation until retention expires.
                operation.state = state
                if response_id is not None:
                    operation.response_id = response_id
                operation.updated_at = utcnow()
                await self._session.commit()
                return False
            operation.state = state
            if response_id is not None:
                operation.response_id = response_id
            operation.event_spool_complete = complete_spool
            # Reached only when the terminal block was actually spooled (the
            # over-cap branch above returns early), so the dispatch's terminal
            # transcript outcome is now recorded.
            operation.terminal_append_phase = HTTP_BRIDGE_TERMINAL_APPEND_PHASE_APPENDED
            operation.updated_at = utcnow()
            await self._session.commit()
        return persisted

    async def append_operation_events(
        self,
        *,
        events: Sequence[DurableBridgeOperationEventInput],
        max_bytes: int,
    ) -> bool:
        """Append a batch of SSE blocks with one fenced transaction."""
        if not events:
            return True
        first = events[0]
        if any(
            event.operation_id != first.operation_id
            or event.session_id != first.session_id
            or event.instance_id != first.instance_id
            or event.owner_epoch != first.owner_epoch
            for event in events
        ):
            return False
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == first.session_id,
                    HttpBridgeSessionRecord.owner_instance_id == first.instance_id,
                    HttpBridgeSessionRecord.owner_epoch == first.owner_epoch,
                )
                .with_for_update()
            )
            operation = await self._session.scalar(
                select(HttpBridgeOperationRecord)
                .where(
                    HttpBridgeOperationRecord.operation_id == first.operation_id,
                    HttpBridgeOperationRecord.session_id == first.session_id,
                    HttpBridgeOperationRecord.spool_format == HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
                )
                .with_for_update()
            )
            if owner_exists is None or operation is None or operation.state == "abandoned":
                await self._session.rollback()
                return False
            next_sequence = await self._session.scalar(
                select(func.coalesce(func.max(HttpBridgeOperationEvent.sequence_number), 0) + 1).where(
                    HttpBridgeOperationEvent.operation_id == first.operation_id,
                )
            )
            sequence = int(next_sequence or 1)
            pending: list[tuple[str, int, str, int]] = []
            total_bytes = int(operation.event_bytes or 0)
            for event in events:
                event_size = len(event.event_text.encode("utf-8"))
                if total_bytes + event_size > max_bytes:
                    operation.event_spool_complete = False
                    await self._session.commit()
                    return False
                total_bytes += event_size
                pending.append(
                    (
                        event.event_text,
                        sequence,
                        durable_bridge_hash(f"{sequence}:{event.event_text}"),
                        event_size,
                    )
                )
                sequence += 1
            if pending:
                for event_text, sequence_number, fingerprint, event_size in pending:
                    self._session.add(
                        HttpBridgeOperationEvent(
                            operation_id=first.operation_id,
                            sequence_number=sequence_number,
                            event_fingerprint=fingerprint,
                            event_text=event_text,
                        )
                    )
                operation.event_bytes = total_bytes
            await self._session.commit()
        return True

    async def finalize_operation_event_spool(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        expected_state: str | None = None,
    ) -> bool:
        """Mark a terminal operation replay-complete after its queue drained."""
        if expected_state is not None and expected_state not in {"completed", "incomplete", "failed"}:
            return False
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            predicates = [
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
                HttpBridgeOperationRecord.event_spool_complete.is_(False),
                # A settled row was published without a confirmed append, so it
                # is not replayable no matter which attempt reaches finalization
                # (a terminal append can commit just as its bound expires, which
                # runs settlement and leaves a finalize in flight).
                HttpBridgeOperationRecord.terminal_append_phase != HTTP_BRIDGE_TERMINAL_APPEND_PHASE_SETTLED,
            ]
            predicates.append(
                HttpBridgeOperationRecord.state == expected_state
                if expected_state is not None
                else HttpBridgeOperationRecord.state.in_(("completed", "incomplete"))
            )
            result = await self._session.execute(
                update(HttpBridgeOperationRecord)
                .where(*predicates)
                .values(event_spool_complete=True, updated_at=utcnow())
            )
            if owner_exists is None:
                await self._session.rollback()
                return False
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def get_latest_completed_operation(
        self,
        *,
        session_id: str,
        parent_response_id: str,
        request_fingerprint: str | None = None,
    ) -> DurableBridgeOperationSnapshot | None:
        predicates = [
            HttpBridgeOperationRecord.session_id == session_id,
            HttpBridgeOperationRecord.parent_response_id == parent_response_id,
            HttpBridgeOperationRecord.state == "completed",
            HttpBridgeOperationRecord.response_id.is_not(None),
        ]
        if request_fingerprint is not None:
            predicates.append(HttpBridgeOperationRecord.request_fingerprint == request_fingerprint)
        operation = await self._session.scalar(
            select(HttpBridgeOperationRecord)
            .where(*predicates)
            .order_by(HttpBridgeOperationRecord.updated_at.desc())
            .limit(1)
        )
        return _to_operation_snapshot(operation) if operation is not None else None

    async def get_latest_completed_operation_any_session(
        self,
        *,
        parent_response_id: str,
        api_key_scope: str | None = None,
        request_fingerprint: str | None = None,
    ) -> DurableBridgeOperationSnapshot | None:
        statement = select(HttpBridgeOperationRecord)
        if api_key_scope is not None:
            statement = statement.join(
                HttpBridgeSessionRecord,
                HttpBridgeSessionRecord.id == HttpBridgeOperationRecord.session_id,
            ).where(HttpBridgeSessionRecord.api_key_scope == api_key_scope)
        operation = await self._session.scalar(
            statement.where(
                HttpBridgeOperationRecord.parent_response_id == parent_response_id,
                HttpBridgeOperationRecord.state == "completed",
                HttpBridgeOperationRecord.response_id.is_not(None),
                *(
                    [HttpBridgeOperationRecord.request_fingerprint == request_fingerprint]
                    if request_fingerprint is not None
                    else []
                ),
            )
            .order_by(HttpBridgeOperationRecord.updated_at.desc())
            .limit(1)
        )
        return _to_operation_snapshot(operation) if operation is not None else None

    async def settle_terminal_append_failure(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        state: str,
        expected_response_id: str | None,
        expected_recovery_dispatch_count: int | None = None,
        alternate_expected_response_id: str | None = None,
        response_id: str | None = None,
    ) -> bool:
        """Settle only the terminal attempt whose append outcome was ambiguous."""
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return False
            acknowledged_response_matches = (
                HttpBridgeOperationRecord.response_id == expected_response_id
                if expected_response_id is not None
                else HttpBridgeOperationRecord.response_id.is_(None)
            )
            if alternate_expected_response_id is not None:
                acknowledged_response_matches = or_(
                    acknowledged_response_matches,
                    HttpBridgeOperationRecord.response_id == alternate_expected_response_id,
                )
            terminal_response_matches = (
                HttpBridgeOperationRecord.response_id == response_id
                if response_id is not None
                else HttpBridgeOperationRecord.response_id.is_(None)
            )
            values: dict[str, object] = {
                "state": state,
                "event_spool_complete": False,
                "updated_at": utcnow(),
            }
            if state in _HTTP_BRIDGE_TERMINAL_OPERATION_STATES:
                # A terminal outcome is now published without a confirmed
                # transcript append. SETTLED makes the row final for this
                # dispatch so the append that lost the race can neither rewrite
                # the state nor flip the spool back to replayable.
                #
                # Only genuinely terminal settlements set it. A continuity
                # failure after acknowledgement settles back to
                # ``acknowledged``, where the operation is still live and its
                # later appends must keep working.
                values["terminal_append_phase"] = HTTP_BRIDGE_TERMINAL_APPEND_PHASE_SETTLED
            if response_id is not None:
                values["response_id"] = response_id
            # Opt-in recovery-dispatch fence, as in
            # ``append_terminal_operation_event``. The newer-attempt rejection
            # below does not depend on it: a retry that reset the row to
            # ``submitted`` matches neither ``acknowledged`` nor the terminal
            # state being settled, so the update touches no row.
            settlement_statement = update(HttpBridgeOperationRecord).where(
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
                HttpBridgeOperationRecord.state != "abandoned",
                or_(
                    and_(HttpBridgeOperationRecord.state == "acknowledged", acknowledged_response_matches),
                    and_(
                        HttpBridgeOperationRecord.state == state,
                        or_(acknowledged_response_matches, terminal_response_matches),
                    ),
                ),
            )
            if expected_recovery_dispatch_count is not None:
                settlement_statement = settlement_statement.where(
                    HttpBridgeOperationRecord.recovery_dispatch_count == expected_recovery_dispatch_count
                )
            result = await self._session.execute(settlement_statement.values(**values))
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def update_operation(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        state: str,
        expected_recovery_dispatch_count: int | None = None,
        response_id: str | None = None,
        response_output_items_json: str | None = None,
        response_output_items_complete: bool = False,
        response_replay_input_json: str | None = None,
        response_replay_input_complete: bool = False,
        response_replay_input_turn_count: int = 0,
    ) -> bool:
        async with sqlite_writer_section():
            owner_exists = await self._session.scalar(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .with_for_update()
            )
            if owner_exists is None:
                await self._session.rollback()
                return False
            values: dict[str, object] = {"state": state, "updated_at": utcnow()}
            if response_id is not None:
                values["response_id"] = response_id
            where_clauses = [
                HttpBridgeOperationRecord.operation_id == operation_id,
                HttpBridgeOperationRecord.session_id == session_id,
                HttpBridgeOperationRecord.state != "abandoned",
            ]
            if response_output_items_json is not None:
                # The spool completeness fence is enforced at the database write
                # boundary so a transcript payload can never be persisted onto a
                # row whose event spool is not finalized and complete.
                where_clauses.append(HttpBridgeOperationRecord.event_spool_complete.is_(True))
                values["response_output_items_json"] = response_output_items_json
                values["response_output_items_complete"] = response_output_items_complete
                values["transcript_version"] = 1
            if response_replay_input_json is not None:
                # A replay snapshot is only trustworthy on the same
                # spool-complete row as the terminal output it summarizes.
                where_clauses.append(HttpBridgeOperationRecord.event_spool_complete.is_(True))
                values["response_replay_input_json"] = response_replay_input_json
                values["response_replay_input_complete"] = response_replay_input_complete
                values["response_replay_input_turn_count"] = max(0, int(response_replay_input_turn_count))
            elif response_replay_input_turn_count > 0:
                # Retain a positive over-bound marker even when the snapshot
                # itself is intentionally omitted. The reader uses it to
                # reject the unsnapshotted root instead of treating it as one
                # represented turn and bypassing ``max_turns``.
                values["response_replay_input_turn_count"] = max(0, int(response_replay_input_turn_count))
            if expected_recovery_dispatch_count is not None:
                # Opt-in compare-and-set: a terminal settlement must not
                # overwrite the row a concurrent recovery rebind has claimed.
                where_clauses.append(
                    HttpBridgeOperationRecord.recovery_dispatch_count == expected_recovery_dispatch_count
                )
            result = await self._session.execute(
                update(HttpBridgeOperationRecord).where(*where_clauses).values(**values)
            )
            await self._session.commit()
        return bool(getattr(result, "rowcount", 0))

    async def _execute_fenced_session_update(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        values: dict[str, object],
    ) -> DurableBridgeSessionSnapshot | None:
        async with sqlite_writer_section():
            result = await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .values(**values)
                .returning(*_SNAPSHOT_COLUMNS)
            )
            updated_row = result.one_or_none()
            await self._session.commit()
        if updated_row is not None:
            return _returned_row_to_snapshot(updated_row)
        current = await self._session.get(HttpBridgeSessionRecord, session_id, populate_existing=True)
        return _to_snapshot(current)

    async def get_sessions_by_ids(
        self,
        session_ids: Sequence[str],
        *,
        chunk_size: int = _SESSION_ID_LOOKUP_CHUNK_SIZE,
    ) -> list[DurableBridgeSessionSnapshot]:
        unique_ids = list(dict.fromkeys(session_ids))
        if not unique_ids:
            return []
        snapshots: list[DurableBridgeSessionSnapshot] = []
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start : start + chunk_size]
            result = await self._session.execute(
                select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.id.in_(chunk))
            )
            snapshots.extend(_to_snapshot_required(row) for row in result.scalars().all())
        return snapshots

    async def mark_owner_draining(self, *, instance_id: str) -> int:
        result = await self._session.execute(
            select(HttpBridgeSessionRecord).where(
                HttpBridgeSessionRecord.owner_instance_id == instance_id,
                HttpBridgeSessionRecord.state == HttpBridgeSessionState.ACTIVE,
            )
        )
        rows = list(result.scalars().all())
        now = utcnow()
        for row in rows:
            row.state = HttpBridgeSessionState.DRAINING
            row.last_seen_at = now
        await self._commit_writer_section()
        return len(rows)

    async def purge_owned_sessions_on_startup(
        self,
        *,
        instance_id: str,
        owner_process_epoch: str | None = None,
        ownerless_cutoff: datetime | None = None,
        batch_size: int = _PURGE_CLOSED_BATCH_SIZE,
    ) -> int:
        """Remove durable bridge rows left by the previous process instance.

        Ownerless ACTIVE/DRAINING rows are preserved by default: a graceful
        drain release intentionally clears ownership while keeping continuity
        aliases reusable until the full bridge idle-retention window.  Callers
        that already computed that retention cutoff may pass ``ownerless_cutoff``
        to piggyback that abandoned-row cleanup onto startup.
        """

        deleted_count = 0
        while True:
            now = utcnow()
            if owner_process_epoch is None:
                owned_restart_filter = HttpBridgeSessionRecord.owner_instance_id == instance_id
            else:
                owned_restart_filter = and_(
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    or_(
                        HttpBridgeSessionRecord.owner_process_epoch.is_(None),
                        HttpBridgeSessionRecord.owner_process_epoch != owner_process_epoch,
                    ),
                )
            purge_predicates = [owned_restart_filter]
            if ownerless_cutoff is not None:
                purge_predicates.append(
                    and_(
                        HttpBridgeSessionRecord.owner_instance_id.is_(None),
                        HttpBridgeSessionRecord.state.in_(
                            (HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING),
                        ),
                        or_(
                            HttpBridgeSessionRecord.lease_expires_at.is_(None),
                            HttpBridgeSessionRecord.lease_expires_at < now,
                        ),
                        HttpBridgeSessionRecord.last_seen_at < ownerless_cutoff,
                    )
                )
            startup_purge_filter = or_(*purge_predicates)
            result = await self._session.execute(
                select(
                    HttpBridgeSessionRecord.id,
                    HttpBridgeSessionRecord.session_key_kind,
                    HttpBridgeSessionRecord.session_key_value,
                    HttpBridgeSessionRecord.owner_instance_id,
                    HttpBridgeSessionRecord.owner_process_epoch,
                    HttpBridgeSessionRecord.last_seen_at,
                )
                .where(startup_purge_filter)
                .order_by(HttpBridgeSessionRecord.last_seen_at.asc())
                .limit(batch_size)
            )
            candidates = list(result.all())
            session_ids = [candidate.id for candidate in candidates]
            if not session_ids:
                return deleted_count
            # Operation rows are the durable recovery ledger. Never cascade
            # delete a session that still owns a retained operation, including
            # completed replayable transcripts; detach it so the next instance
            # can inspect and take over without losing continuity history.
            operation_session_ids = set(
                await self._session.scalars(
                    select(HttpBridgeOperationRecord.session_id).where(
                        HttpBridgeOperationRecord.session_id.in_(session_ids),
                    )
                )
            )
            retained_recovery_ids = {
                candidate.id
                for candidate in candidates
                if candidate.id in operation_session_ids
                or (
                    candidate.owner_instance_id == instance_id
                    and getattr(candidate, "owner_process_epoch", None) == owner_process_epoch
                    and (
                        ownerless_cutoff is None
                        or to_utc_naive(candidate.last_seen_at) >= to_utc_naive(ownerless_cutoff)
                    )
                    and is_http_bridge_account_neutral_replay(
                        kind=candidate.session_key_kind,
                        key=candidate.session_key_value,
                    )
                )
            }
            async with sqlite_writer_section():
                ownerless_operation_ids = {
                    candidate.id
                    for candidate in candidates
                    if candidate.id in retained_recovery_ids
                    and candidate.id in operation_session_ids
                    and candidate.owner_instance_id is None
                }
                if ownerless_operation_ids:
                    # The ownerless-cutoff predicate is part of the same
                    # startup query. Refresh retained rows so the bounded
                    # loop cannot select them forever while their operation
                    # transcript is awaiting normal retention cleanup.
                    await self._session.execute(
                        update(HttpBridgeSessionRecord)
                        .where(
                            HttpBridgeSessionRecord.id.in_(ownerless_operation_ids),
                            HttpBridgeSessionRecord.owner_instance_id.is_(None),
                        )
                        .values(last_seen_at=now, lease_expires_at=now)
                    )
                if retained_recovery_ids:
                    # A process can die after recording a submitted
                    # operation but before upstream acknowledges it. Once
                    # startup has fenced and detached that owner's session,
                    # classify those rows as UNKNOWN so the replacement can
                    # enter the normal proof-gated recovery path.
                    operation_retained_session_ids = retained_recovery_ids & operation_session_ids
                    if operation_retained_session_ids:
                        eligible_operation_sessions = set(
                            await self._session.scalars(
                                select(HttpBridgeSessionRecord.id)
                                .where(
                                    HttpBridgeSessionRecord.id.in_(operation_retained_session_ids),
                                    startup_purge_filter,
                                )
                                .with_for_update()
                            )
                        )
                        await self._session.execute(
                            update(HttpBridgeOperationRecord)
                            .where(
                                HttpBridgeOperationRecord.session_id.in_(eligible_operation_sessions),
                                HttpBridgeOperationRecord.state == "submitted",
                            )
                            .values(state="unknown", updated_at=now)
                        )
                    await self._session.execute(
                        update(HttpBridgeSessionRecord)
                        .where(
                            HttpBridgeSessionRecord.id.in_(retained_recovery_ids),
                            # Detach the rows selected as belonging to the
                            # previous process.  With an explicit new epoch,
                            # matching the new epoch here would leave old
                            # retained rows selected forever on every loop.
                            startup_purge_filter,
                        )
                        .values(
                            owner_instance_id=None,
                            lease_expires_at=now,
                            state=HttpBridgeSessionState.DRAINING,
                            closed_at=None,
                        )
                    )
                deletable_ids = [session_id for session_id in session_ids if session_id not in retained_recovery_ids]
                if deletable_ids:
                    if owner_process_epoch is None:
                        deleted = await self._session.execute(
                            delete(HttpBridgeSessionRecord)
                            .where(HttpBridgeSessionRecord.id.in_(deletable_ids))
                            .where(startup_purge_filter)
                            .returning(HttpBridgeSessionRecord.id)
                        )
                        deleted_ids = list(deleted.scalars().all())
                    else:
                        previous_process_ids = [
                            candidate.id for candidate in candidates if candidate.owner_instance_id == instance_id
                        ]
                        ownerless_ids = [
                            candidate.id
                            for candidate in candidates
                            if candidate.owner_instance_id is None and candidate.id not in retained_recovery_ids
                        ]
                        retired_ids: list[str] = []
                        if previous_process_ids:
                            retired = await self._session.execute(
                                update(HttpBridgeSessionRecord)
                                .where(HttpBridgeSessionRecord.id.in_(previous_process_ids))
                                .where(
                                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                                    or_(
                                        HttpBridgeSessionRecord.owner_process_epoch.is_(None),
                                        HttpBridgeSessionRecord.owner_process_epoch != owner_process_epoch,
                                    ),
                                )
                                .values(
                                    owner_instance_id=None,
                                    lease_expires_at=None,
                                    state=HttpBridgeSessionState.CLOSED,
                                    closed_at=now,
                                    last_seen_at=now,
                                    latest_turn_state=None,
                                    latest_response_id=None,
                                    latest_input_item_count=None,
                                    latest_input_full_fingerprint=None,
                                    latest_pending_tool_calls_json=None,
                                )
                                .returning(HttpBridgeSessionRecord.id)
                            )
                            retired_ids = list(retired.scalars().all())
                        deleted_ownerless_ids: list[str] = []
                        if ownerless_ids:
                            deleted_ownerless = await self._session.execute(
                                delete(HttpBridgeSessionRecord)
                                .where(HttpBridgeSessionRecord.id.in_(ownerless_ids))
                                .where(
                                    HttpBridgeSessionRecord.owner_instance_id.is_(None),
                                    HttpBridgeSessionRecord.state.in_(
                                        (HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING),
                                    ),
                                    or_(
                                        HttpBridgeSessionRecord.lease_expires_at.is_(None),
                                        HttpBridgeSessionRecord.lease_expires_at < now,
                                    ),
                                    HttpBridgeSessionRecord.last_seen_at < ownerless_cutoff
                                    if ownerless_cutoff is not None
                                    else true(),
                                )
                                .returning(HttpBridgeSessionRecord.id)
                            )
                            deleted_ownerless_ids = list(deleted_ownerless.scalars().all())
                        deleted_ids = retired_ids + deleted_ownerless_ids
                else:
                    deleted_ids = []
                if deleted_ids:
                    await self._session.execute(
                        delete(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.session_id.in_(deleted_ids))
                    )
                await self._session.commit()
            deleted_count += len(deleted_ids)

    async def purge_closed_before(self, cutoff: datetime, *, batch_size: int = _PURGE_CLOSED_BATCH_SIZE) -> int:
        deleted_count = 0
        while True:
            result = await self._session.execute(
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.state == HttpBridgeSessionState.CLOSED,
                    HttpBridgeSessionRecord.last_seen_at < cutoff,
                    ~exists(
                        select(HttpBridgeOperationRecord.operation_id).where(
                            HttpBridgeOperationRecord.session_id == HttpBridgeSessionRecord.id,
                        )
                    ),
                )
                .order_by(HttpBridgeSessionRecord.last_seen_at.asc())
                .limit(batch_size)
            )
            session_ids = list(result.scalars().all())
            if not session_ids:
                return deleted_count
            async with sqlite_writer_section():
                await self._session.execute(
                    delete(HttpBridgeSessionAlias).where(
                        HttpBridgeSessionAlias.session_id.in_(
                            select(HttpBridgeSessionRecord.id).where(
                                HttpBridgeSessionRecord.id.in_(session_ids),
                                HttpBridgeSessionRecord.state == HttpBridgeSessionState.CLOSED,
                                HttpBridgeSessionRecord.last_seen_at < cutoff,
                                ~exists(
                                    select(HttpBridgeOperationRecord.operation_id).where(
                                        HttpBridgeOperationRecord.session_id == HttpBridgeSessionRecord.id,
                                    )
                                ),
                            )
                        )
                    )
                )
                deleted = await self._session.execute(
                    delete(HttpBridgeSessionRecord)
                    .where(HttpBridgeSessionRecord.id.in_(session_ids))
                    .where(HttpBridgeSessionRecord.state == HttpBridgeSessionState.CLOSED)
                    .where(HttpBridgeSessionRecord.last_seen_at < cutoff)
                    .where(
                        ~exists(
                            select(HttpBridgeOperationRecord.operation_id).where(
                                HttpBridgeOperationRecord.session_id == HttpBridgeSessionRecord.id,
                            )
                        )
                    )
                    .returning(HttpBridgeSessionRecord.id)
                )
                await self._session.commit()
            deleted_count += len(deleted.scalars().all())

    async def retire_continuity_owner_if_unavailable(
        self,
        session_id: str,
        *,
        expected_account_id: str,
        recovery_deadline_epoch: int,
    ) -> bool:
        """Retire one row's owner now, when it cannot return before the deadline.

        The scheduled sweep frees a thread six hours after its last turn. This
        is the request-path counterpart, and it asks a narrower question: can
        this owner come back before the request that is waiting on it gives up?
        ``reset_at`` is the answer for a rate or quota limit; ``paused``,
        ``reauth_required`` and ``deactivated`` carry no horizon at all, so the
        answer for them is always no.

        Mirrors ``StickySessionsRepository.abandon_legacy_session_header_owner_if_unavailable``,
        including why the account row is locked first: PostgreSQL evaluates the
        status subquery from the UPDATE's snapshot, so without the lock a
        concurrent recovery can commit while this statement waits on the
        session row and the stale snapshot would still authorize a retirement.
        The status predicate stays inside the UPDATE as a second, database-level
        invariant so a later refactor cannot turn a prior observation into an
        unconditional write.

        Writes the scope marker alone and leaves the timestamp NULL, so a
        replica running the previous build keeps treating ``account_id`` as
        hard ownership for the rest of a rolling deploy.
        """
        if not session_id or not expected_account_id:
            return False
        owner_status_lock = (
            select(Account.status, Account.reset_at).where(Account.id == expected_account_id).with_for_update()
        )
        unavailable_owner = select(Account.id).where(
            Account.id == expected_account_id,
            Account.status.in_(HARD_OWNER_UNAVAILABLE_STATUSES),
            or_(Account.reset_at.is_(None), Account.reset_at >= recovery_deadline_epoch),
        )
        statement = (
            update(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.id == session_id,
                HttpBridgeSessionRecord.account_id == expected_account_id,
                HttpBridgeSessionRecord.continuity_abandoned_at.is_(None),
                HttpBridgeSessionRecord.continuity_abandonment_scope.is_(None),
                HttpBridgeSessionRecord.account_id.in_(unavailable_owner),
            )
            .values(continuity_abandonment_scope=_REQUEST_PATH_ABANDONMENT_SCOPE)
            .returning(HttpBridgeSessionRecord.id)
        )
        async with sqlite_writer_section():
            locked = (await self._session.execute(owner_status_lock)).one_or_none()
            if locked is None or locked[0] not in HARD_OWNER_UNAVAILABLE_STATUSES:
                await self._session.commit()
                return False
            owner_reset_at = locked[1]
            if owner_reset_at is not None and owner_reset_at < recovery_deadline_epoch:
                # The owner is expected back inside the window the caller is
                # willing to wait, so waiting keeps the upstream prompt cache
                # instead of forcing a full resend onto another account.
                await self._session.commit()
                return False
            result = await self._session.execute(statement)
            if result.scalar_one_or_none() is not None:
                await self._session.commit()
                return True
            # The CAS also matches nothing when a racing duplicate retired this
            # row first. The caller's question is "is this owner retired now?",
            # not "did I retire it", so answer that: otherwise the loser of the
            # race falls through to the retryable owner-unavailable failure the
            # winner just replaced, and a client retrying quickly sees both.
            already_retired = (
                await self._session.execute(
                    select(
                        HttpBridgeSessionRecord.continuity_abandoned_at,
                        HttpBridgeSessionRecord.continuity_abandonment_scope,
                    ).where(
                        HttpBridgeSessionRecord.id == session_id,
                        HttpBridgeSessionRecord.account_id == expected_account_id,
                    )
                )
            ).one_or_none()
            await self._session.commit()
        return already_retired is not None and _bridge_continuity_is_abandoned(*already_retired)

    async def retire_stale_unavailable_bridge_owners(self, cutoff: datetime, *, now: datetime) -> int:
        """Retire continuity owners that have been unroutable since ``cutoff``.

        The durable-bridge counterpart of
        ``StickySessionsRepository.purge_stale_hard_codex_session_mappings``,
        and it exists for the same reason. Deleting the row outright would be
        indistinguishable from "this key was never seen", which leaves the
        anchored lookup failing closed forever; a tombstone instead says the
        owner was deliberately abandoned, so a later request may pick a fresh
        one. Two phases:

        1. Tombstone a row whose owner has sat in
           :data:`HARD_OWNER_UNAVAILABLE_STATUSES` past its reset horizon while
           the row itself went untouched for the whole grace window.
        2. Delete a tombstone that then sat another full window with nobody
           claiming it, as long as it owns no operation rows.

        Unlike the row deletes elsewhere in this module, phase 1 is **not**
        gated on ``~exists(operation)``. That guard protects the durable
        recovery ledger from a ``CASCADE``, which retirement does not trigger:
        it writes two columns and keeps every operation row intact. Gating it
        would reproduce the 2026-09-04 outage, where every poisoned row
        happened to own operations and so was never reachable by cleanup.
        """
        now_naive = to_utc_naive(now)
        cutoff_naive = to_utc_naive(cutoff)
        now_epoch = naive_utc_to_epoch(now_naive)
        unavailable_account_ids = select(Account.id).where(
            Account.status.in_(HARD_OWNER_UNAVAILABLE_STATUSES),
            or_(Account.reset_at.is_(None), Account.reset_at < now_epoch),
        )
        tombstone_stmt = (
            update(HttpBridgeSessionRecord)
            .where(
                HttpBridgeSessionRecord.continuity_abandoned_at.is_(None),
                HttpBridgeSessionRecord.last_seen_at < cutoff_naive,
                or_(
                    # A request-path retirement wrote the scope marker alone.
                    # Promote it once the row goes stale, exactly as the sticky
                    # sweep promotes its own younger scoped marker: without
                    # this, such a row satisfies neither phase — phase 1 wants
                    # both columns NULL and phase 2 wants a timestamp — and
                    # would sit in the table forever.
                    HttpBridgeSessionRecord.continuity_abandonment_scope.is_not(None),
                    and_(
                        HttpBridgeSessionRecord.continuity_abandonment_scope.is_(None),
                        HttpBridgeSessionRecord.account_id.is_not(None),
                        HttpBridgeSessionRecord.account_id.in_(unavailable_account_ids),
                    ),
                ),
            )
            # Timestamp with NULL scope is the global form: this sweep has no
            # per-source question to answer, and a replica that predates the
            # scope column still understands the timestamp.
            .values(continuity_abandoned_at=now_naive, continuity_abandonment_scope=None)
            .returning(HttpBridgeSessionRecord.id)
        )
        expired_tombstone_filter = (
            HttpBridgeSessionRecord.continuity_abandoned_at.is_not(None),
            HttpBridgeSessionRecord.continuity_abandonment_scope.is_(None),
            HttpBridgeSessionRecord.continuity_abandoned_at < cutoff_naive,
            ~exists(
                select(HttpBridgeOperationRecord.operation_id).where(
                    HttpBridgeOperationRecord.session_id == HttpBridgeSessionRecord.id,
                )
            ),
        )
        async with sqlite_writer_section():
            tombstoned = len((await self._session.execute(tombstone_stmt)).scalars().all())
            # Aliases first, matching ``purge_closed_before``: the FK cascade
            # would cover it, but SQLite builds without foreign-key enforcement
            # would leave orphans that later resolve to a deleted session.
            await self._session.execute(
                delete(HttpBridgeSessionAlias).where(
                    HttpBridgeSessionAlias.session_id.in_(
                        select(HttpBridgeSessionRecord.id).where(*expired_tombstone_filter)
                    )
                )
            )
            deleted = len(
                (
                    await self._session.execute(
                        delete(HttpBridgeSessionRecord)
                        .where(*expired_tombstone_filter)
                        .returning(HttpBridgeSessionRecord.id)
                    )
                )
                .scalars()
                .all()
            )
            await self._session.commit()
        return tombstoned + deleted

    async def purge_abandoned_before(self, cutoff: datetime, *, batch_size: int = _PURGE_CLOSED_BATCH_SIZE) -> int:
        """Purge ACTIVE/DRAINING rows whose lease expired and whose activity predates the cutoff."""

        deleted_count = 0
        while True:
            now = utcnow()
            abandoned_filter = (
                HttpBridgeSessionRecord.state.in_((HttpBridgeSessionState.ACTIVE, HttpBridgeSessionState.DRAINING)),
                or_(
                    HttpBridgeSessionRecord.lease_expires_at.is_(None),
                    HttpBridgeSessionRecord.lease_expires_at < now,
                ),
                HttpBridgeSessionRecord.last_seen_at < cutoff,
                ~exists(
                    select(HttpBridgeOperationRecord.operation_id).where(
                        HttpBridgeOperationRecord.session_id == HttpBridgeSessionRecord.id,
                    )
                ),
            )
            result = await self._session.execute(
                select(HttpBridgeSessionRecord.id)
                .where(*abandoned_filter)
                .order_by(HttpBridgeSessionRecord.last_seen_at.asc())
                .limit(batch_size)
            )
            session_ids = list(result.scalars().all())
            if not session_ids:
                return deleted_count
            async with sqlite_writer_section():
                await self._session.execute(
                    delete(HttpBridgeSessionAlias).where(
                        HttpBridgeSessionAlias.session_id.in_(
                            select(HttpBridgeSessionRecord.id).where(
                                HttpBridgeSessionRecord.id.in_(session_ids),
                                *abandoned_filter,
                            )
                        )
                    )
                )
                deleted = await self._session.execute(
                    delete(HttpBridgeSessionRecord)
                    .where(HttpBridgeSessionRecord.id.in_(session_ids))
                    .where(*abandoned_filter)
                    .returning(HttpBridgeSessionRecord.id)
                )
                await self._session.commit()
            deleted_count += len(deleted.scalars().all())

    async def purge_retry_circuits_before(
        self,
        cutoff_epoch: float,
        *,
        tombstone_cutoff_epoch: float | None = None,
        batch_size: int = _PURGE_CLOSED_BATCH_SIZE,
    ) -> int:
        # An anchor_abandoned tombstone guards continuity that outlives the
        # circuit TTL: reaping it on the circuit schedule would let the
        # unanchored-delta gate dispatch a context-free request. Tombstones
        # are purged only past the caller's bridge-retention cutoff, and
        # preserved entirely when no cutoff is given.
        non_tombstone = HttpBridgeRetryCircuit.last_detail.is_(None) | (
            HttpBridgeRetryCircuit.last_detail != _RETRY_CIRCUIT_ABANDONED_TOMBSTONE_DETAIL
        )
        # A replay claim advances only the admission generation and
        # deliberately leaves the timestamp unchanged, so a claimed
        # generation near the TTL could be reaped while its replay
        # is still in flight. Ever-claimed rows get one extra TTL of
        # grace before the scheduled purge takes them.
        stale_predicate = (
            non_tombstone
            & (HttpBridgeRetryCircuit.updated_at_epoch < cutoff_epoch)
            & (
                (HttpBridgeRetryCircuit.admission_generation == 0)
                | (
                    HttpBridgeRetryCircuit.updated_at_epoch
                    < cutoff_epoch - DURABLE_BRIDGE_RETRY_CIRCUIT_STATE_TTL_SECONDS
                )
            )
        )
        if tombstone_cutoff_epoch is not None:
            # A crash between a poison settle and its registration leaves a
            # live session storing the poisoned continuity while delta-only
            # requests keep refreshing its lease; the tombstone's own
            # updated_at_epoch stays fixed, so an age cutoff alone would
            # reap the fail-closed fence out from under that live session.
            # The tombstone falls only when no session still resolves the
            # key with continuity to protect.
            session_continuity_exists = (
                select(HttpBridgeSessionRecord.id)
                .where(
                    HttpBridgeSessionRecord.session_key_kind == HttpBridgeRetryCircuit.session_key_kind,
                    HttpBridgeSessionRecord.session_key_hash == HttpBridgeRetryCircuit.session_key_hash,
                    HttpBridgeSessionRecord.api_key_scope == HttpBridgeRetryCircuit.api_key_scope,
                    (HttpBridgeSessionRecord.latest_response_id.is_not(None))
                    | (HttpBridgeSessionRecord.latest_turn_state.is_not(None)),
                )
                .exists()
            )
            alias_continuity_exists = (
                select(HttpBridgeSessionAlias.id)
                .join(
                    HttpBridgeSessionRecord,
                    HttpBridgeSessionAlias.session_id == HttpBridgeSessionRecord.id,
                )
                .where(
                    HttpBridgeSessionAlias.alias_kind == HttpBridgeRetryCircuit.session_key_kind,
                    HttpBridgeSessionAlias.alias_hash == HttpBridgeRetryCircuit.session_key_hash,
                    HttpBridgeSessionAlias.api_key_scope == HttpBridgeRetryCircuit.api_key_scope,
                    (HttpBridgeSessionRecord.latest_response_id.is_not(None))
                    | (HttpBridgeSessionRecord.latest_turn_state.is_not(None)),
                )
                .exists()
            )
            live_continuity_exists = session_continuity_exists | alias_continuity_exists
            stale_predicate = stale_predicate | (
                (HttpBridgeRetryCircuit.last_detail == _RETRY_CIRCUIT_ABANDONED_TOMBSTONE_DETAIL)
                & (HttpBridgeRetryCircuit.updated_at_epoch < tombstone_cutoff_epoch)
                & ~live_continuity_exists
            )
        deleted_count = 0
        while True:
            result = await self._session.execute(
                select(
                    HttpBridgeRetryCircuit.session_key_kind,
                    HttpBridgeRetryCircuit.session_key_hash,
                    HttpBridgeRetryCircuit.api_key_scope,
                    HttpBridgeRetryCircuit.updated_at_epoch,
                    HttpBridgeRetryCircuit.admission_generation,
                    HttpBridgeRetryCircuit.consecutive_failures,
                    HttpBridgeRetryCircuit.last_detail,
                )
                .where(stale_predicate)
                .limit(batch_size)
            )
            keys = [tuple(row) for row in result.fetchall()]
            if not keys:
                return deleted_count
            batch_deleted_count = 0
            async with sqlite_writer_section():
                for (
                    session_key_kind,
                    session_key_hash,
                    api_key_scope,
                    updated_at_epoch,
                    admission_generation,
                    consecutive_failures,
                    last_detail,
                ) in keys:
                    deleted = await self._session.execute(
                        delete(HttpBridgeRetryCircuit)
                        .where(HttpBridgeRetryCircuit.session_key_kind == session_key_kind)
                        .where(HttpBridgeRetryCircuit.session_key_hash == session_key_hash)
                        .where(HttpBridgeRetryCircuit.api_key_scope == api_key_scope)
                        .where(HttpBridgeRetryCircuit.updated_at_epoch == updated_at_epoch)
                        .where(HttpBridgeRetryCircuit.admission_generation == admission_generation)
                        .where(HttpBridgeRetryCircuit.consecutive_failures == consecutive_failures)
                        .where(HttpBridgeRetryCircuit.last_detail.is_not_distinct_from(last_detail))
                        .where(stale_predicate)
                        .returning(HttpBridgeRetryCircuit.session_key_hash)
                    )
                    batch_deleted_count += len(deleted.scalars().all())
                await self._session.commit()
            deleted_count += batch_deleted_count
            if batch_deleted_count != len(keys):
                # A changed row belongs to a later pass. Recapturing it here
                # would let this pass delete the generation it just spared.
                return deleted_count

    async def upsert_alias(
        self,
        *,
        session_id: str,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
    ) -> None:
        async with sqlite_writer_section():
            await self._execute_alias_upsert(
                session_id=session_id,
                alias_kind=alias_kind,
                alias_value=alias_value,
                api_key_scope=api_key_scope,
            )
            await self._session.commit()

    async def register_owned_alias(
        self,
        *,
        session_id: str,
        api_key_scope: str,
        instance_id: str,
        owner_epoch: int,
        alias_kind: str,
        alias_value: str,
        lease_ttl_seconds: float,
        latest_turn_state: str | None = None,
        latest_response_id: str | None = None,
        latest_input_item_count: int | None = None,
        latest_input_full_fingerprint: str | None = None,
        latest_pending_tool_calls: Mapping[str, str] | None = None,
    ) -> DurableBridgeAliasRegistration:
        """Register continuity only while the caller still owns the durable row."""

        async with sqlite_writer_section():
            now = utcnow()
            session_values: dict[str, object] = {
                "lease_expires_at": now + timedelta(seconds=max(1.0, lease_ttl_seconds)),
                "last_seen_at": now,
            }
            if latest_turn_state is not None:
                session_values["latest_turn_state"] = latest_turn_state
            if latest_response_id is not None:
                session_values["latest_response_id"] = latest_response_id
                session_values["latest_input_item_count"] = latest_input_item_count
                session_values["latest_input_full_fingerprint"] = latest_input_full_fingerprint
                session_values["latest_pending_tool_calls_json"] = _encode_pending_tool_calls(
                    latest_response_id,
                    latest_pending_tool_calls,
                )
            elif latest_input_item_count is not None and latest_input_full_fingerprint is not None:
                session_values["latest_input_item_count"] = latest_input_item_count
                session_values["latest_input_full_fingerprint"] = latest_input_full_fingerprint

            fenced_update = await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .values(**session_values)
                .returning(
                    HttpBridgeSessionRecord.id,
                    HttpBridgeSessionRecord.session_key_kind,
                    HttpBridgeSessionRecord.session_key_value,
                )
            )
            target = fenced_update.one_or_none()
            if target is None:
                return DurableBridgeAliasRegistration.OWNER_FENCED

            registered = await self._execute_alias_upsert(
                session_id=session_id,
                alias_kind=alias_kind,
                alias_value=alias_value,
                api_key_scope=api_key_scope,
                target_account_neutral_replay=is_http_bridge_account_neutral_replay(
                    kind=target.session_key_kind,
                    key=target.session_key_value,
                ),
            )
            if not registered:
                await self._session.rollback()
                return DurableBridgeAliasRegistration.ALIAS_PROTECTED
            await self._session.commit()
        return DurableBridgeAliasRegistration.REGISTERED

    async def register_reversible_turn_state_alias(
        self,
        *,
        session_id: str,
        api_key_scope: str,
        instance_id: str,
        owner_epoch: int,
        turn_state: str,
        lease_ttl_seconds: float,
    ) -> DurableBridgeAliasRegistrationReceipt:
        """Publish a pre-dispatch turn alias with enough state for exact rollback."""

        alias_kind = "turn_state"
        async with sqlite_writer_section():
            now = utcnow()
            # The first UPDATE both fences ownership and acquires the target-row
            # lock (and SQLite's writer lock) before prior alias state is read.
            fenced_lock = await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == session_id,
                    HttpBridgeSessionRecord.api_key_scope == api_key_scope,
                    HttpBridgeSessionRecord.owner_instance_id == instance_id,
                    HttpBridgeSessionRecord.owner_epoch == owner_epoch,
                )
                .values(
                    lease_expires_at=now + timedelta(seconds=max(1.0, lease_ttl_seconds)),
                    last_seen_at=now,
                )
                .returning(
                    HttpBridgeSessionRecord.id,
                    HttpBridgeSessionRecord.session_key_kind,
                    HttpBridgeSessionRecord.session_key_value,
                    HttpBridgeSessionRecord.latest_turn_state,
                )
            )
            target = fenced_lock.one_or_none()
            if target is None:
                await self._session.rollback()
                return DurableBridgeAliasRegistrationReceipt(
                    status=DurableBridgeAliasRegistration.OWNER_FENCED,
                    session_id=session_id,
                    api_key_scope=api_key_scope,
                    alias_kind=alias_kind,
                    alias_value=turn_state,
                    instance_id=instance_id,
                    owner_epoch=owner_epoch,
                    previous_alias_session_id=None,
                    previous_alias_owner_epoch=None,
                    previous_alias_account_id=None,
                    previous_latest_turn_state=None,
                )

            previous_latest_turn_state = target.latest_turn_state
            previous_alias_session_id = await self._session.scalar(
                select(HttpBridgeSessionAlias.session_id)
                .where(
                    HttpBridgeSessionAlias.alias_kind == alias_kind,
                    HttpBridgeSessionAlias.alias_hash == durable_bridge_hash(turn_state),
                    HttpBridgeSessionAlias.alias_value == turn_state,
                    HttpBridgeSessionAlias.api_key_scope == api_key_scope,
                )
                .with_for_update()
            )
            previous_alias_owner_epoch = None
            previous_alias_account_id = None
            if previous_alias_session_id is not None:
                previous_alias_owner = (
                    await self._session.execute(
                        select(
                            HttpBridgeSessionRecord.owner_epoch,
                            HttpBridgeSessionRecord.account_id,
                        ).where(HttpBridgeSessionRecord.id == previous_alias_session_id)
                    )
                ).one_or_none()
                if previous_alias_owner is not None:
                    previous_alias_owner_epoch = previous_alias_owner.owner_epoch
                    previous_alias_account_id = previous_alias_owner.account_id
            await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(HttpBridgeSessionRecord.id == session_id)
                .values(latest_turn_state=turn_state)
            )
            registered = await self._execute_alias_upsert(
                session_id=session_id,
                alias_kind=alias_kind,
                alias_value=turn_state,
                api_key_scope=api_key_scope,
                target_account_neutral_replay=is_http_bridge_account_neutral_replay(
                    kind=target.session_key_kind,
                    key=target.session_key_value,
                ),
            )
            if not registered:
                await self._session.rollback()
                return DurableBridgeAliasRegistrationReceipt(
                    status=DurableBridgeAliasRegistration.ALIAS_PROTECTED,
                    session_id=session_id,
                    api_key_scope=api_key_scope,
                    alias_kind=alias_kind,
                    alias_value=turn_state,
                    instance_id=instance_id,
                    owner_epoch=owner_epoch,
                    previous_alias_session_id=previous_alias_session_id,
                    previous_alias_owner_epoch=previous_alias_owner_epoch,
                    previous_alias_account_id=previous_alias_account_id,
                    previous_latest_turn_state=previous_latest_turn_state,
                )
            await self._session.commit()

        return DurableBridgeAliasRegistrationReceipt(
            status=DurableBridgeAliasRegistration.REGISTERED,
            session_id=session_id,
            api_key_scope=api_key_scope,
            alias_kind=alias_kind,
            alias_value=turn_state,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            previous_alias_session_id=previous_alias_session_id,
            previous_alias_owner_epoch=previous_alias_owner_epoch,
            previous_alias_account_id=previous_alias_account_id,
            previous_latest_turn_state=previous_latest_turn_state,
        )

    async def rollback_reversible_turn_state_alias(
        self,
        *,
        receipt: DurableBridgeAliasRegistrationReceipt,
    ) -> bool:
        """Undo a registered pre-dispatch alias while the same owner is fenced in."""

        if receipt.status != DurableBridgeAliasRegistration.REGISTERED:
            return False

        async with sqlite_writer_section():
            previous_session_valid = False
            dialect = self._session.get_bind().dialect.name
            if dialect == "postgresql":
                session_ids = {receipt.session_id}
                if receipt.previous_alias_session_id is not None:
                    session_ids.add(receipt.previous_alias_session_id)
                locked_records = (
                    (
                        await self._session.execute(
                            select(HttpBridgeSessionRecord)
                            .where(HttpBridgeSessionRecord.id.in_(session_ids))
                            .order_by(HttpBridgeSessionRecord.id)
                            .with_for_update()
                        )
                    )
                    .scalars()
                    .all()
                )
                records_by_id = {record.id: record for record in locked_records}
                target_record = records_by_id.get(receipt.session_id)
                if (
                    target_record is None
                    or target_record.api_key_scope != receipt.api_key_scope
                    or target_record.owner_instance_id != receipt.instance_id
                    or target_record.owner_epoch != receipt.owner_epoch
                ):
                    await self._session.rollback()
                    return False
                previous_record = (
                    records_by_id.get(receipt.previous_alias_session_id)
                    if receipt.previous_alias_session_id is not None
                    else None
                )
                previous_session_valid = previous_record is not None and (
                    previous_record.owner_epoch == receipt.previous_alias_owner_epoch
                    and previous_record.account_id == receipt.previous_alias_account_id
                )

            fenced_restore = await self._session.execute(
                update(HttpBridgeSessionRecord)
                .where(
                    HttpBridgeSessionRecord.id == receipt.session_id,
                    HttpBridgeSessionRecord.api_key_scope == receipt.api_key_scope,
                    HttpBridgeSessionRecord.owner_instance_id == receipt.instance_id,
                    HttpBridgeSessionRecord.owner_epoch == receipt.owner_epoch,
                )
                .values(
                    latest_turn_state=case(
                        (
                            HttpBridgeSessionRecord.latest_turn_state == receipt.alias_value,
                            receipt.previous_latest_turn_state,
                        ),
                        else_=HttpBridgeSessionRecord.latest_turn_state,
                    )
                )
                .returning(HttpBridgeSessionRecord.id)
            )
            if fenced_restore.scalar_one_or_none() is None:
                await self._session.rollback()
                return False

            if dialect != "postgresql" and receipt.previous_alias_session_id is not None:
                previous_record = (
                    await self._session.execute(
                        select(
                            HttpBridgeSessionRecord.owner_epoch,
                            HttpBridgeSessionRecord.account_id,
                        ).where(HttpBridgeSessionRecord.id == receipt.previous_alias_session_id)
                    )
                ).one_or_none()
                previous_session_valid = previous_record is not None and (
                    previous_record.owner_epoch == receipt.previous_alias_owner_epoch
                    and previous_record.account_id == receipt.previous_alias_account_id
                )

            alias_predicate = (
                HttpBridgeSessionAlias.session_id == receipt.session_id,
                HttpBridgeSessionAlias.alias_kind == receipt.alias_kind,
                HttpBridgeSessionAlias.alias_hash == durable_bridge_hash(receipt.alias_value),
                HttpBridgeSessionAlias.alias_value == receipt.alias_value,
                HttpBridgeSessionAlias.api_key_scope == receipt.api_key_scope,
            )
            current_alias_session_id = await self._session.scalar(
                select(HttpBridgeSessionAlias.session_id).where(*alias_predicate).with_for_update()
            )
            if current_alias_session_id == receipt.session_id:
                previous_session_id = receipt.previous_alias_session_id
                if previous_session_id is None:
                    await self._session.execute(delete(HttpBridgeSessionAlias).where(*alias_predicate))
                elif previous_session_id != receipt.session_id:
                    if not previous_session_valid:
                        await self._session.execute(delete(HttpBridgeSessionAlias).where(*alias_predicate))
                    else:
                        await self._session.execute(
                            update(HttpBridgeSessionAlias)
                            .where(*alias_predicate)
                            .values(session_id=previous_session_id, updated_at=utcnow())
                        )
            await self._session.commit()
        return True

    async def _execute_alias_upsert(
        self,
        *,
        session_id: str,
        alias_kind: str,
        alias_value: str,
        api_key_scope: str,
        target_account_neutral_replay: bool | None = None,
    ) -> bool:
        dialect = self._session.get_bind().dialect.name
        now = utcnow()
        values = {
            "session_id": session_id,
            "alias_kind": alias_kind,
            "alias_value": alias_value,
            "alias_hash": durable_bridge_hash(alias_value),
            "api_key_scope": api_key_scope,
        }
        existing_target_is_account_neutral_replay = HttpBridgeSessionAlias.session_id.in_(
            select(HttpBridgeSessionRecord.id).where(
                HttpBridgeSessionRecord.session_key_kind == HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KIND,
                HttpBridgeSessionRecord.session_key_value.like(f"{HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KEY_PREFIX}%"),
                HttpBridgeSessionRecord.session_key_value != HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KEY_PREFIX,
            )
        )
        existing_target_is_rebindable = HttpBridgeSessionAlias.session_id.in_(
            select(HttpBridgeSessionRecord.id).where(
                HttpBridgeSessionRecord.session_key_kind.in_(HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_REBINDABLE_KINDS),
            )
        )
        existing_target_is_replaceable_recovery = HttpBridgeSessionAlias.session_id.in_(
            select(HttpBridgeSessionRecord.id).where(
                HttpBridgeSessionRecord.session_key_kind == HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KIND,
                HttpBridgeSessionRecord.session_key_value.like(f"{HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KEY_PREFIX}%"),
                HttpBridgeSessionRecord.session_key_value != HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_KEY_PREFIX,
                or_(
                    HttpBridgeSessionRecord.owner_instance_id.is_(None),
                    HttpBridgeSessionRecord.lease_expires_at.is_(None),
                    HttpBridgeSessionRecord.lease_expires_at <= now,
                ),
            )
        )
        conflict_where = None
        if target_account_neutral_replay is True:
            conflict_where = or_(
                HttpBridgeSessionAlias.session_id == session_id,
                existing_target_is_replaceable_recovery,
                existing_target_is_rebindable,
            )
        elif target_account_neutral_replay is False:
            conflict_where = or_(
                HttpBridgeSessionAlias.session_id == session_id,
                ~existing_target_is_account_neutral_replay,
            )
        if dialect == "postgresql":
            statement = (
                pg_insert(HttpBridgeSessionAlias)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        HttpBridgeSessionAlias.alias_kind,
                        HttpBridgeSessionAlias.alias_hash,
                        HttpBridgeSessionAlias.api_key_scope,
                    ],
                    set_={
                        "session_id": session_id,
                        "alias_value": alias_value,
                        "updated_at": now,
                    },
                    where=conflict_where,
                )
                .returning(HttpBridgeSessionAlias.session_id)
            )
        elif dialect == "sqlite":
            statement = (
                sqlite_insert(HttpBridgeSessionAlias)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=[
                        HttpBridgeSessionAlias.alias_kind,
                        HttpBridgeSessionAlias.alias_hash,
                        HttpBridgeSessionAlias.api_key_scope,
                    ],
                    set_={
                        "session_id": session_id,
                        "alias_value": alias_value,
                        "updated_at": now,
                    },
                    where=conflict_where,
                )
                .returning(HttpBridgeSessionAlias.session_id)
            )
        else:
            raise RuntimeError(f"DurableBridgeRepository alias upsert unsupported for dialect={dialect!r}")
        result = await self._session.execute(statement)
        return result.scalar_one_or_none() is not None

    async def _clear_aliases_for_session(
        self,
        session_id: str,
        *,
        preserve_synthesized_turn_states: bool = False,
    ) -> None:
        if not preserve_synthesized_turn_states:
            await self._session.execute(
                delete(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.session_id == session_id)
            )
            return
        await self._session.execute(
            delete(HttpBridgeSessionAlias).where(
                HttpBridgeSessionAlias.session_id == session_id,
                HttpBridgeSessionAlias.alias_kind != "turn_state",
            )
        )
        turn_state_rows = (
            await self._session.execute(
                select(HttpBridgeSessionAlias.id, HttpBridgeSessionAlias.alias_value).where(
                    HttpBridgeSessionAlias.session_id == session_id,
                    HttpBridgeSessionAlias.alias_kind == "turn_state",
                )
            )
        ).all()
        non_synthesized_ids = [
            row_id for row_id, alias_value in turn_state_rows if not _is_synthesized_turn_state(alias_value)
        ]
        if non_synthesized_ids:
            await self._session.execute(
                delete(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.id.in_(non_synthesized_ids))
            )


async def missing_durable_bridge_tables(session: AsyncSession) -> tuple[str, ...]:
    dialect = session.get_bind().dialect.name
    expected = set(REQUIRED_DURABLE_BRIDGE_TABLES)
    if dialect == "sqlite":
        result = await session.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' "
                "AND name IN ('http_bridge_sessions', 'http_bridge_session_aliases', 'http_bridge_retry_circuits', "
                "'http_bridge_recovery_attempts', 'http_bridge_operations', 'http_bridge_operation_events', "
                "'http_bridge_operation_event_chunks')"
            )
        )
    else:
        result = await session.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' "
                "AND table_name IN ("
                "'http_bridge_sessions', 'http_bridge_session_aliases', 'http_bridge_retry_circuits', "
                "'http_bridge_recovery_attempts', 'http_bridge_operations', 'http_bridge_operation_events', "
                "'http_bridge_operation_event_chunks'"
                ")"
            )
        )
    present = {str(row[0]) for row in result.fetchall()}
    return tuple(sorted(expected - present))


_SNAPSHOT_COLUMNS = (
    HttpBridgeSessionRecord.id,
    HttpBridgeSessionRecord.session_key_kind,
    HttpBridgeSessionRecord.session_key_value,
    HttpBridgeSessionRecord.session_key_hash,
    HttpBridgeSessionRecord.api_key_scope,
    HttpBridgeSessionRecord.owner_instance_id,
    HttpBridgeSessionRecord.owner_process_epoch,
    HttpBridgeSessionRecord.owner_epoch,
    HttpBridgeSessionRecord.lease_expires_at,
    HttpBridgeSessionRecord.state,
    HttpBridgeSessionRecord.account_id,
    HttpBridgeSessionRecord.model,
    HttpBridgeSessionRecord.service_tier,
    HttpBridgeSessionRecord.latest_turn_state,
    HttpBridgeSessionRecord.latest_response_id,
    HttpBridgeSessionRecord.latest_input_item_count,
    HttpBridgeSessionRecord.latest_input_full_fingerprint,
    HttpBridgeSessionRecord.latest_pending_tool_calls_json,
    HttpBridgeSessionRecord.last_seen_at,
    HttpBridgeSessionRecord.closed_at,
    HttpBridgeSessionRecord.continuity_abandoned_at,
    HttpBridgeSessionRecord.continuity_abandonment_scope,
)


def _returned_row_to_snapshot(row: Row) -> DurableBridgeSessionSnapshot:
    mapping = row._mapping
    continuity_abandoned = _bridge_continuity_is_abandoned(
        mapping[HttpBridgeSessionRecord.continuity_abandoned_at],
        mapping[HttpBridgeSessionRecord.continuity_abandonment_scope],
    )
    return DurableBridgeSessionSnapshot(
        id=mapping[HttpBridgeSessionRecord.id],
        session_key_kind=mapping[HttpBridgeSessionRecord.session_key_kind],
        session_key_value=mapping[HttpBridgeSessionRecord.session_key_value],
        session_key_hash=mapping[HttpBridgeSessionRecord.session_key_hash],
        api_key_scope=mapping[HttpBridgeSessionRecord.api_key_scope],
        owner_instance_id=mapping[HttpBridgeSessionRecord.owner_instance_id],
        owner_process_epoch=mapping[HttpBridgeSessionRecord.owner_process_epoch],
        owner_epoch=mapping[HttpBridgeSessionRecord.owner_epoch],
        lease_expires_at=mapping[HttpBridgeSessionRecord.lease_expires_at],
        state=mapping[HttpBridgeSessionRecord.state],
        account_id=mapping[HttpBridgeSessionRecord.account_id],
        model=mapping[HttpBridgeSessionRecord.model],
        service_tier=mapping[HttpBridgeSessionRecord.service_tier],
        latest_turn_state=mapping[HttpBridgeSessionRecord.latest_turn_state],
        latest_response_id=mapping[HttpBridgeSessionRecord.latest_response_id],
        latest_input_item_count=mapping[HttpBridgeSessionRecord.latest_input_item_count],
        latest_input_full_fingerprint=mapping[HttpBridgeSessionRecord.latest_input_full_fingerprint],
        latest_pending_tool_calls=_decode_pending_tool_calls(
            mapping[HttpBridgeSessionRecord.latest_response_id],
            mapping[HttpBridgeSessionRecord.latest_pending_tool_calls_json],
        ),
        last_seen_at=mapping[HttpBridgeSessionRecord.last_seen_at],
        closed_at=mapping[HttpBridgeSessionRecord.closed_at],
        continuity_abandoned=continuity_abandoned,
        abandoned_account_id=(mapping[HttpBridgeSessionRecord.account_id] if continuity_abandoned else None),
    )


def _bridge_continuity_is_abandoned(
    abandoned_at: datetime | None,
    abandonment_scope: str | None,
) -> bool:
    """Return whether a writer retired this row's continuity owner.

    Mirrors ``sticky_repository._continuity_is_abandoned_for_source``. The
    bridge has one continuity source, so any scope marker retires the owner;
    the legacy-timestamp form retires it globally. Scope is written alone so a
    pre-migration replica, which knows neither column, keeps treating
    ``account_id`` as hard ownership through a rolling deploy.
    """
    return abandonment_scope is not None or abandoned_at is not None


def _to_snapshot(row: HttpBridgeSessionRecord | None) -> DurableBridgeSessionSnapshot | None:
    if row is None:
        return None
    continuity_abandoned = _bridge_continuity_is_abandoned(
        row.continuity_abandoned_at,
        row.continuity_abandonment_scope,
    )
    return DurableBridgeSessionSnapshot(
        id=row.id,
        session_key_kind=row.session_key_kind,
        session_key_value=row.session_key_value,
        session_key_hash=row.session_key_hash,
        api_key_scope=row.api_key_scope,
        owner_instance_id=row.owner_instance_id,
        owner_process_epoch=row.owner_process_epoch,
        owner_epoch=row.owner_epoch,
        lease_expires_at=row.lease_expires_at,
        state=row.state,
        account_id=row.account_id,
        model=row.model,
        service_tier=row.service_tier,
        latest_turn_state=row.latest_turn_state,
        latest_response_id=row.latest_response_id,
        latest_input_item_count=row.latest_input_item_count,
        latest_input_full_fingerprint=row.latest_input_full_fingerprint,
        latest_pending_tool_calls=_decode_pending_tool_calls(
            row.latest_response_id,
            row.latest_pending_tool_calls_json,
        ),
        last_seen_at=row.last_seen_at,
        closed_at=row.closed_at,
        continuity_abandoned=continuity_abandoned,
        abandoned_account_id=row.account_id if continuity_abandoned else None,
    )


def _to_snapshot_required(row: HttpBridgeSessionRecord) -> DurableBridgeSessionSnapshot:
    snapshot = _to_snapshot(row)
    if snapshot is None:
        raise RuntimeError("Expected durable bridge session snapshot")
    return snapshot


def _to_recovery_attempt_snapshot(
    row: HttpBridgeRecoveryAttemptRecord,
) -> DurableBridgeRecoveryAttemptSnapshot:
    return DurableBridgeRecoveryAttemptSnapshot(
        session_id=row.session_id,
        request_fingerprint=row.request_fingerprint,
        request_id=row.request_id,
        account_id=row.account_id,
        model=row.model,
        replay_safe=bool(row.replay_safe),
        state=row.state,
        response_id=row.response_id,
    )


def _to_operation_snapshot(
    row: HttpBridgeOperationRecord,
    *,
    created: bool = False,
    rebound: bool = False,
    rebound_from_session_id: str | None = None,
    rebound_from_account_id: str | None = None,
    rebound_from_model: str | None = None,
    rebound_from_parent_response_id: str | None = None,
    rebound_from_request_text: str | None = None,
) -> DurableBridgeOperationSnapshot:
    return DurableBridgeOperationSnapshot(
        operation_id=row.operation_id,
        session_id=row.session_id,
        request_fingerprint=row.request_fingerprint,
        account_id=row.account_id,
        model=row.model,
        parent_response_id=row.parent_response_id,
        state=row.state,
        response_id=row.response_id,
        recovery_dispatch_count=row.recovery_dispatch_count,
        rebind_claim_id=getattr(row, "rebind_claim_id", None),
        request_text=row.request_text,
        event_spool_complete=bool(row.event_spool_complete),
        transcript_version=int(row.transcript_version or 0),
        response_output_items_json=row.response_output_items_json,
        response_output_items_complete=bool(row.response_output_items_complete),
        response_replay_input_json=row.response_replay_input_json,
        response_replay_input_complete=bool(row.response_replay_input_complete),
        response_replay_input_turn_count=int(getattr(row, "response_replay_input_turn_count", 0) or 0),
        created=created,
        rebound=rebound,
        rebound_from_session_id=rebound_from_session_id,
        rebound_from_account_id=rebound_from_account_id,
        rebound_from_model=rebound_from_model,
        rebound_from_parent_response_id=rebound_from_parent_response_id,
        rebound_from_request_text=rebound_from_request_text,
    )


def _to_retry_circuit_snapshot(row: HttpBridgeRetryCircuit | None) -> DurableBridgeRetryCircuitSnapshot | None:
    if row is None:
        return None
    return DurableBridgeRetryCircuitSnapshot(
        session_key_kind=row.session_key_kind,
        session_key_hash=row.session_key_hash,
        api_key_scope=row.api_key_scope,
        consecutive_failures=row.consecutive_failures,
        cooldown_until_epoch=row.cooldown_until_epoch,
        last_detail=row.last_detail,
        updated_at_epoch=row.updated_at_epoch,
        admission_generation=row.admission_generation,
    )
