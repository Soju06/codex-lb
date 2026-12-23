from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from app.core.config.settings import get_settings
from app.db.models import HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2, HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1
from app.modules.proxy.durable_bridge_repository import DurableBridgeOperationEventInput

logger = logging.getLogger("app.modules.proxy.http_bridge_event_batcher")

_TERMINAL_APPEND_TIMEOUT_SECONDS = 1.0
_MAX_ADVANCED_SESSION_EPOCHS = 4096


@dataclass(frozen=True, slots=True)
class _PendingOperationEvent:
    operation_id: str
    session_id: str
    instance_id: str
    owner_epoch: int
    event_text: str


@dataclass(frozen=True, slots=True)
class TerminalOperationEventAppendResult:
    persisted: bool
    settlement_required: bool = False
    owner_epoch: int | None = field(default=None, compare=False)
    dropped: bool = field(default=False, compare=False)

    def __bool__(self) -> bool:
        return self.persisted


class HttpBridgeOperationEventBatcher:
    """Best-effort in-memory event buffer for the HTTP bridge.

    Normal stream handling only appends to memory. A short-lived flusher
    commits groups of events in one transaction. A terminal event drains its
    operation synchronously once, so a completed operation is marked
    replayable only after all queued events were persisted. A process crash or
    queue overflow therefore loses optional transcript data, never upstream
    work safety.
    """

    @classmethod
    def from_settings(cls, durable_bridge: Any, settings: Any | None = None) -> "HttpBridgeOperationEventBatcher":
        """Build the event spooler from the operator-facing settings surface."""
        settings = settings or get_settings()
        return cls(
            durable_bridge,
            max_bytes=int(
                getattr(settings, "http_responses_session_bridge_operation_event_spool_max_bytes", 2 * 1024 * 1024)
            ),
            batch_size=int(getattr(settings, "http_responses_session_bridge_operation_event_spool_batch_size", 32)),
            flush_interval_seconds=float(
                getattr(settings, "http_responses_session_bridge_operation_event_spool_flush_interval_seconds", 0.1)
            ),
            max_pending_events=int(
                getattr(settings, "http_responses_session_bridge_operation_event_spool_max_pending_events", 2048)
            ),
            max_pending_bytes=int(
                getattr(
                    settings, "http_responses_session_bridge_operation_event_spool_max_pending_bytes", 32 * 1024 * 1024
                )
            ),
            spool_format=str(
                getattr(
                    settings,
                    "http_responses_session_bridge_operation_spool_format",
                    HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
                )
            ),
        )

    def __init__(
        self,
        durable_bridge: Any,
        *,
        max_bytes: int,
        batch_size: int = 32,
        flush_interval_seconds: float = 0.1,
        max_pending_events: int = 2048,
        max_pending_bytes: int = 32 * 1024 * 1024,
        spool_format: str = HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1,
        terminal_append_timeout_seconds: float = _TERMINAL_APPEND_TIMEOUT_SECONDS,
    ) -> None:
        if spool_format not in {HTTP_BRIDGE_SPOOL_FORMAT_ROWS_V1, HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2}:
            raise ValueError("unsupported durable bridge operation spool format")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        self._durable_bridge = durable_bridge
        self._max_bytes = max_bytes
        self._batch_size = batch_size
        self._flush_interval_seconds = flush_interval_seconds
        self._max_pending_events = max_pending_events
        self._max_pending_bytes = max_pending_bytes
        self._spool_format = spool_format
        self._terminal_append_timeout_seconds = terminal_append_timeout_seconds
        self._pending: dict[str, list[_PendingOperationEvent]] = {}
        self._contexts: dict[str, _PendingOperationEvent] = {}
        self._advanced_session_epochs: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._active_session_refs: dict[tuple[str, str], int] = {}
        self._dropped_operations: set[str] = set()
        self._closing_operations: set[str] = set()
        # Attempt token per operation. A terminal append that outlived its
        # bound still runs its own cleanup when the durable layer finally
        # releases it; by then a later attempt may own the in-memory state for
        # the same operation id, so cleanup is fenced on the attempt that
        # registered it instead of clearing whatever is there now.
        self._operation_attempts: dict[str, int] = {}
        self._attempt_counter = 0
        self._pending_count = 0
        self._pending_bytes = 0
        self._lock = asyncio.Lock()
        # SQLite already serializes writers; this also prevents a background
        # flush racing a terminal drain and final marker for one operation.
        self._flush_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._terminal_append_tasks: set[asyncio.Task[TerminalOperationEventAppendResult]] = set()
        self._terminal_finalize_tasks: set[asyncio.Task[None]] = set()

    async def enqueue(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        event_text: str,
        terminal: bool = False,
    ) -> None:
        self._ensure_task()
        async with self._lock:
            effective_epoch = max(
                owner_epoch,
                self._advanced_session_epochs.get((session_id, instance_id), owner_epoch),
            )
            pending = _PendingOperationEvent(
                operation_id=operation_id,
                session_id=session_id,
                instance_id=instance_id,
                owner_epoch=effective_epoch,
                event_text=event_text,
            )
            self._contexts.setdefault(operation_id, pending)
            if terminal:
                self._closing_operations.add(operation_id)
            if operation_id not in self._dropped_operations:
                event_bytes = len(event_text.encode("utf-8"))
                if (
                    self._pending_count >= self._max_pending_events
                    or self._pending_bytes + event_bytes > self._max_pending_bytes
                ):
                    self._dropped_operations.add(operation_id)
                    dropped = self._pending.pop(operation_id, [])
                    self._pending_count -= len(dropped)
                    self._pending_bytes -= sum(len(item.event_text.encode("utf-8")) for item in dropped)
                    logger.info(
                        "Dropping HTTP bridge transcript events after queue overflow operation_id=%s",
                        operation_id,
                    )
                else:
                    self._pending.setdefault(operation_id, []).append(pending)
                    self._pending_count += 1
                    self._pending_bytes += event_bytes
        self._wake.set()
        if terminal:
            await self.flush_operation(operation_id=operation_id)

    async def advance_session_owner_epoch(
        self,
        *,
        session_id: str,
        instance_id: str,
        previous_owner_epoch: int,
        new_owner_epoch: int,
    ) -> None:
        """Advance buffered operation owner_epoch after same-instance successor claim."""
        if new_owner_epoch <= previous_owner_epoch:
            return
        async with self._lock:
            key = (session_id, instance_id)
            existing = self._advanced_session_epochs.get(key)
            self._advanced_session_epochs[key] = (
                max(existing, new_owner_epoch) if existing is not None else new_owner_epoch
            )
            self._advanced_session_epochs.move_to_end(key)
            while len(self._advanced_session_epochs) > _MAX_ADVANCED_SESSION_EPOCHS:
                self._advanced_session_epochs.popitem(last=False)
            for op_id, ctx in list(self._contexts.items()):
                if (
                    ctx.session_id == session_id
                    and ctx.instance_id == instance_id
                    and ctx.owner_epoch <= previous_owner_epoch
                ):
                    self._contexts[op_id] = replace(ctx, owner_epoch=new_owner_epoch)
            for op_id, items in self._pending.items():
                for idx, item in enumerate(items):
                    if (
                        item.session_id == session_id
                        and item.instance_id == instance_id
                        and item.owner_epoch <= previous_owner_epoch
                    ):
                        items[idx] = replace(item, owner_epoch=new_owner_epoch)

    async def forget_session_owner_epoch(
        self,
        *,
        session_id: str,
        instance_id: str,
        max_owner_epoch: int,
    ) -> None:
        """Reclaim a remembered epoch advance once no writers or finalizers still reference it."""
        key = (session_id, instance_id)
        async with self._lock:
            if self._active_session_refs.get(key, 0) > 0:
                return
            if any(ctx.session_id == session_id and ctx.instance_id == instance_id for ctx in self._contexts.values()):
                return
            if any(
                item.session_id == session_id and item.instance_id == instance_id
                for items in self._pending.values()
                for item in items
            ):
                return
            stored = self._advanced_session_epochs.get(key)
            if stored is not None and stored <= max_owner_epoch:
                self._advanced_session_epochs.pop(key, None)

    def _ensure_task(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="http-bridge-operation-event-flusher")

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._flush_interval_seconds)
            except TimeoutError:
                pass
            self._wake.clear()
            operation_ids = await self._operation_ids_to_flush()
            for operation_id in operation_ids:
                await self._flush_one(operation_id)
            if await self._operation_ids_to_flush():
                self._wake.set()

    async def _operation_ids_to_flush(self) -> list[str]:
        async with self._lock:
            return [operation_id for operation_id in self._pending if operation_id not in self._closing_operations]

    async def _take_batch(self, operation_id: str) -> list[_PendingOperationEvent]:
        async with self._lock:
            pending = self._pending.get(operation_id, [])
            batch = pending[: self._batch_size]
            if batch:
                del pending[: len(batch)]
                self._pending_count -= len(batch)
                self._pending_bytes -= sum(len(item.event_text.encode("utf-8")) for item in batch)
            if not pending:
                self._pending.pop(operation_id, None)
            return batch

    async def _flush_one(self, operation_id: str) -> None:
        async with self._flush_lock:
            batch = await self._take_batch(operation_id)
            if not batch:
                return
            async with self._lock:
                if operation_id in self._dropped_operations:
                    return
                current_context = self._contexts.get(operation_id)
            try:
                events = [
                    DurableBridgeOperationEventInput(
                        operation_id=item.operation_id,
                        session_id=item.session_id,
                        instance_id=item.instance_id,
                        owner_epoch=(
                            current_context.owner_epoch
                            if current_context is not None
                            and current_context.session_id == item.session_id
                            and current_context.instance_id == item.instance_id
                            and current_context.owner_epoch > item.owner_epoch
                            else item.owner_epoch
                        ),
                        event_text=item.event_text,
                    )
                    for item in batch
                ]
                if self._spool_format == HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2:
                    persisted = await self._durable_bridge.append_operation_event_chunk(
                        events=events,
                        max_bytes=self._max_bytes,
                    )
                else:
                    persisted = await self._durable_bridge.append_operation_events(
                        events=events,
                        max_bytes=self._max_bytes,
                    )
                if not persisted:
                    async with self._lock:
                        if operation_id in self._contexts:
                            self._dropped_operations.add(operation_id)
                        dropped = self._pending.pop(operation_id, [])
                        self._pending_count -= len(dropped)
                        self._pending_bytes -= sum(len(item.event_text.encode("utf-8")) for item in dropped)
            except Exception:
                async with self._lock:
                    if operation_id in self._contexts:
                        self._dropped_operations.add(operation_id)
                    dropped = self._pending.pop(operation_id, [])
                    self._pending_count -= len(dropped)
                    self._pending_bytes -= sum(len(item.event_text.encode("utf-8")) for item in dropped)
                logger.debug(
                    "Dropping failed HTTP bridge transcript event batch operation_id=%s",
                    operation_id,
                    exc_info=True,
                )

    async def flush_operation(self, *, operation_id: str) -> None:
        await self.flush_pending_operation(operation_id=operation_id)
        async with self._lock:
            dropped = operation_id in self._dropped_operations
            context = self._contexts.get(operation_id)
            self._closing_operations.discard(operation_id)
            self._contexts.pop(operation_id, None)
            self._dropped_operations.discard(operation_id)
        if dropped or context is None:
            return
        # A single final marker is the only synchronous database operation on
        # the terminal path. If it fails, the operation remains ineligible for
        # transcript replay.
        try:
            finalized = await self._durable_bridge.finalize_operation_event_spool(
                operation_id=context.operation_id,
                session_id=context.session_id,
                instance_id=context.instance_id,
                owner_epoch=context.owner_epoch,
            )
            if not finalized:
                logger.debug(
                    "HTTP bridge operation spool finalization was fenced or ineligible operation_id=%s",
                    operation_id,
                )
        except Exception:
            logger.debug(
                "Failed to finalize HTTP bridge operation event spool operation_id=%s",
                operation_id,
                exc_info=True,
            )

    async def append_terminal_event(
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
        await_handoff: Callable[[], Awaitable[None]] | None = None,
        on_spool_finalized: Callable[[int], Awaitable[None]] | None = None,
    ) -> TerminalOperationEventAppendResult:
        """Drain queued events and atomically append the terminal outcome."""
        async with self._lock:
            effective_epoch = max(
                owner_epoch,
                self._advanced_session_epochs.get((session_id, instance_id), owner_epoch),
            )
            existing_context = self._contexts.get(operation_id)
            if (
                existing_context is None
                or existing_context.session_id != session_id
                or existing_context.instance_id != instance_id
                or existing_context.owner_epoch < effective_epoch
            ):
                self._contexts[operation_id] = _PendingOperationEvent(
                    operation_id=operation_id,
                    session_id=session_id,
                    instance_id=instance_id,
                    owner_epoch=effective_epoch,
                    event_text=event_text,
                )
            else:
                effective_epoch = existing_context.owner_epoch
            self._closing_operations.add(operation_id)
            self._attempt_counter += 1
            attempt = self._attempt_counter
            self._operation_attempts[operation_id] = attempt
            session_key = (session_id, instance_id)
            self._active_session_refs[session_key] = self._active_session_refs.get(session_key, 0) + 1
        append_task = asyncio.create_task(
            self._append_terminal_event_unbounded(
                operation_id=operation_id,
                event_text=event_text,
                max_bytes=max_bytes,
                state=state,
                expected_recovery_dispatch_count=expected_recovery_dispatch_count,
                response_id=response_id,
                attempt=attempt,
                session_key=session_key,
            ),
            name=f"http-bridge-terminal-spool-{operation_id}",
        )
        self._terminal_append_tasks.add(append_task)
        append_task.add_done_callback(self._terminal_append_done)
        try:
            done, _ = await asyncio.wait(
                {append_task},
                timeout=max(self._terminal_append_timeout_seconds, 0.0),
            )
        except asyncio.CancelledError:
            await self._clear_operation(operation_id, attempt=attempt)
            raise
        if append_task in done:
            if append_task.cancelled():
                await self._clear_operation(operation_id, attempt=attempt)
                return TerminalOperationEventAppendResult(
                    persisted=False,
                    settlement_required=True,
                )
            append_result = append_task.result()
            if append_result.persisted:
                self._schedule_terminal_spool_finalization(
                    operation_id=operation_id,
                    session_id=session_id,
                    instance_id=instance_id,
                    owner_epoch=(
                        append_result.owner_epoch if append_result.owner_epoch is not None else effective_epoch
                    ),
                    expected_state=state,
                    await_handoff=await_handoff,
                    on_spool_finalized=on_spool_finalized,
                )
            return append_result

        # Leave the append running; ``_terminal_append_tasks`` owns it until it
        # commits or fails under busy_timeout. Cancelling it here lands inside
        # a statement or commit under ``sqlite_writer_section()``: SQLAlchemy
        # invalidates the connection mid-statement and the aiosqlite handle can
        # keep its write transaction open, so every later writer fails with
        # ``database is locked`` (issue #1981). Fallback settlement refuses or
        # overwrites a late commit through ``terminal_append_phase``.
        await self._clear_operation(operation_id, attempt=attempt)
        logger.info(
            "Timed out persisting HTTP bridge terminal transcript operation_id=%s timeout_seconds=%.1f",
            operation_id,
            self._terminal_append_timeout_seconds,
        )
        return TerminalOperationEventAppendResult(
            persisted=False,
            settlement_required=True,
        )

    async def _append_terminal_event_unbounded(
        self,
        *,
        operation_id: str,
        event_text: str,
        max_bytes: int,
        state: str,
        expected_recovery_dispatch_count: int | None,
        response_id: str | None,
        attempt: int,
        session_key: tuple[str, str],
    ) -> TerminalOperationEventAppendResult:
        try:
            async with self._lock:
                if self._operation_attempts.get(operation_id) != attempt:
                    return TerminalOperationEventAppendResult(persisted=False, settlement_required=True)
            await self.flush_pending_operation(operation_id=operation_id)
            async with self._lock:
                if self._operation_attempts.get(operation_id) != attempt:
                    return TerminalOperationEventAppendResult(persisted=False, settlement_required=True)
                context = self._contexts.get(operation_id)
                dropped = operation_id in self._dropped_operations
            if context is None:
                return TerminalOperationEventAppendResult(persisted=False, settlement_required=True, dropped=dropped)
            if dropped:
                return TerminalOperationEventAppendResult(persisted=False, settlement_required=True, dropped=True)
            write_epoch = context.owner_epoch
            if self._spool_format == HTTP_BRIDGE_SPOOL_FORMAT_CHUNKS_V2:
                persisted = await self._durable_bridge.append_terminal_operation_chunk(
                    operation_id=operation_id,
                    session_id=context.session_id,
                    instance_id=context.instance_id,
                    owner_epoch=write_epoch,
                    event_text=event_text,
                    max_bytes=max_bytes,
                    state=state,
                    expected_recovery_dispatch_count=expected_recovery_dispatch_count,
                    response_id=response_id,
                    complete_spool=False,
                )
            else:
                persisted = await self._durable_bridge.append_terminal_operation_event(
                    operation_id=operation_id,
                    session_id=context.session_id,
                    instance_id=context.instance_id,
                    owner_epoch=write_epoch,
                    event_text=event_text,
                    max_bytes=max_bytes,
                    state=state,
                    expected_recovery_dispatch_count=expected_recovery_dispatch_count,
                    response_id=response_id,
                    complete_spool=False,
                )
            async with self._lock:
                dropped = dropped or operation_id in self._dropped_operations
            terminal_persisted = bool(persisted and not dropped)
            return TerminalOperationEventAppendResult(
                persisted=terminal_persisted,
                settlement_required=not terminal_persisted,
                owner_epoch=write_epoch,
                dropped=dropped,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Failed to append terminal HTTP bridge event operation_id=%s",
                operation_id,
                exc_info=True,
            )
            return TerminalOperationEventAppendResult(
                persisted=False,
                settlement_required=True,
            )
        finally:
            await self._clear_operation(operation_id, attempt=attempt)
            async with self._lock:
                remaining = self._active_session_refs.get(session_key, 0) - 1
                if remaining > 0:
                    self._active_session_refs[session_key] = remaining
                else:
                    self._active_session_refs.pop(session_key, None)

    async def _clear_operation(self, operation_id: str, *, attempt: int) -> None:
        async with self._lock:
            if self._operation_attempts.get(operation_id) != attempt:
                # A newer terminal attempt already owns this operation's
                # in-memory state (this attempt timed out, was settled, and the
                # durable layer released it only afterwards). Clearing here
                # would strand the newer attempt with no context, so it would
                # give up its transcript and fall back to settlement.
                return
            self._operation_attempts.pop(operation_id, None)
            pending = self._pending.pop(operation_id, [])
            self._pending_count -= len(pending)
            self._pending_bytes -= sum(len(item.event_text.encode("utf-8")) for item in pending)
            self._closing_operations.discard(operation_id)
            self._contexts.pop(operation_id, None)
            self._dropped_operations.discard(operation_id)

    def _terminal_append_done(self, task: asyncio.Task[TerminalOperationEventAppendResult]) -> None:
        self._terminal_append_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.info(
                "Late HTTP bridge terminal transcript task failed task_name=%s",
                task.get_name(),
                exc_info=True,
            )

    def _schedule_terminal_spool_finalization(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        expected_state: str,
        await_handoff: Callable[[], Awaitable[None]] | None = None,
        on_spool_finalized: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        session_key = (session_id, instance_id)
        self._active_session_refs[session_key] = self._active_session_refs.get(session_key, 0) + 1
        finalize_task = asyncio.create_task(
            self._finalize_terminal_spool(
                operation_id=operation_id,
                session_id=session_id,
                instance_id=instance_id,
                owner_epoch=owner_epoch,
                expected_state=expected_state,
                await_handoff=await_handoff,
                on_spool_finalized=on_spool_finalized,
            ),
            name=f"http-bridge-terminal-spool-finalize-{operation_id}",
        )
        self._terminal_finalize_tasks.add(finalize_task)
        finalize_task.add_done_callback(self._terminal_finalize_done)

    async def _finalize_terminal_spool(
        self,
        *,
        operation_id: str,
        session_id: str,
        instance_id: str,
        owner_epoch: int,
        expected_state: str,
        await_handoff: Callable[[], Awaitable[None]] | None = None,
        on_spool_finalized: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        session_key = (session_id, instance_id)
        finalized_epoch = owner_epoch
        try:
            finalized = await self._durable_bridge.finalize_operation_event_spool(
                operation_id=operation_id,
                session_id=session_id,
                instance_id=instance_id,
                owner_epoch=owner_epoch,
                expected_state=expected_state,
            )
            if not finalized:
                if callable(await_handoff):
                    await await_handoff()
                async with self._lock:
                    advanced_epoch = self._advanced_session_epochs.get(session_key)
                if isinstance(advanced_epoch, int) and advanced_epoch > owner_epoch:
                    finalized_epoch = advanced_epoch
                    finalized = await self._durable_bridge.finalize_operation_event_spool(
                        operation_id=operation_id,
                        session_id=session_id,
                        instance_id=instance_id,
                        owner_epoch=advanced_epoch,
                        expected_state=expected_state,
                    )
            if finalized and callable(on_spool_finalized):
                try:
                    await on_spool_finalized(finalized_epoch)
                except Exception:
                    logger.debug(
                        "Failed post-finalization HTTP bridge callback operation_id=%s",
                        operation_id,
                        exc_info=True,
                    )
            if not finalized:
                logger.debug("Terminal HTTP bridge spool finalization was fenced operation_id=%s", operation_id)
        except Exception:
            logger.debug(
                "Failed to finalize terminal HTTP bridge spool operation_id=%s",
                operation_id,
                exc_info=True,
            )
        finally:
            async with self._lock:
                remaining = self._active_session_refs.get(session_key, 0) - 1
                if remaining > 0:
                    self._active_session_refs[session_key] = remaining
                else:
                    self._active_session_refs.pop(session_key, None)

    def _terminal_finalize_done(self, task: asyncio.Task[None]) -> None:
        self._terminal_finalize_tasks.discard(task)
        if task.cancelled():
            return
        task.result()

    async def settle_terminal_event(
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
    ) -> None:
        """Settle a failed terminal append after its SSE block was queued."""
        try:
            settled = await self._durable_bridge.settle_terminal_append_failure(
                operation_id=operation_id,
                session_id=session_id,
                instance_id=instance_id,
                owner_epoch=owner_epoch,
                state=state,
                expected_response_id=expected_response_id,
                expected_recovery_dispatch_count=expected_recovery_dispatch_count,
                alternate_expected_response_id=alternate_expected_response_id,
                response_id=response_id,
            )
            if not settled:
                logger.warning(
                    "Terminal HTTP bridge operation fallback settlement was fenced operation_id=%s",
                    operation_id,
                )
        except Exception:
            logger.warning(
                "Failed to settle terminal HTTP bridge operation after event append failure operation_id=%s",
                operation_id,
                exc_info=True,
            )

    async def flush_pending_operation(self, *, operation_id: str) -> bool:
        """Drain queued events while retaining the operation context."""
        while True:
            await self._flush_one(operation_id)
            async with self._lock:
                has_pending = bool(self._pending.get(operation_id))
            if not has_pending:
                break
        async with self._lock:
            return operation_id not in self._dropped_operations

    async def pending_operation_ids(self) -> set[str]:
        """Return operation IDs still owned by the in-memory spooler.

        Contexts and closing operations are included because a terminal
        settlement may have drained the event queue while its final durable
        write is still in flight.
        """
        async with self._lock:
            return set(self._pending) | set(self._contexts) | set(self._closing_operations)

    async def discard_operation(self, *, operation_id: str) -> None:
        """Drop an abandoned nonterminal context without finalizing its spool."""
        async with self._flush_lock:
            async with self._lock:
                pending = self._pending.pop(operation_id, [])
                self._pending_count -= len(pending)
                self._pending_bytes -= sum(len(item.event_text.encode("utf-8")) for item in pending)
                self._contexts.pop(operation_id, None)
                self._closing_operations.discard(operation_id)
                self._dropped_operations.discard(operation_id)

    async def close(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._drain_terminal_tasks(tuple(self._terminal_append_tasks), kind="append")
        await self._drain_terminal_tasks(tuple(self._terminal_finalize_tasks), kind="finalize")

    async def _drain_terminal_tasks(self, tasks: tuple[asyncio.Task[Any], ...], *, kind: str) -> None:
        if not tasks:
            return
        if kind == "finalize":
            for task in tasks:
                task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=max(self._terminal_append_timeout_seconds, 0.0))
        if not pending:
            return
        # Keep owning unfinished writes before database teardown. The first wait
        # sets the warning threshold; it does not cancel an in-flight append.
        logger.warning(
            "HTTP bridge terminal %s tasks still pending after close bound; awaiting completion "
            "count=%d timeout_seconds=%.1f task_names=%s",
            kind,
            len(pending),
            self._terminal_append_timeout_seconds,
            sorted(task.get_name() for task in pending),
        )
        await asyncio.wait(pending)
