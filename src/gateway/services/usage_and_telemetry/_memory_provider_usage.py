"""Calls to memory providers Otari does not run, as usage: written in batches off the request path, and totaled.

Memory names what it needs as ``ProviderCallMeter``; the rows are this domain's, so this implements it. A call is
queued the moment it ends and written with the others on the metering pool, about once a second, so automatic
recall never waits on a database write of its own. The queue is bounded: a full one drops the row and logs it
rather than hold a request up.

A priced call is charged to the budgets of the key, member and workspace that caused it in the transaction that
writes its row, so the record and the charge never drift apart: a batch that fails leaves neither. A charge that
leaves a budget used up marks its caller, and :meth:`MemoryProviderUsageWriter.over_budget` refuses that caller's
next priced call until the budget's window starts again, or for ``recheck`` at most, after which one more call is
let through and charged to find out again. A budget can therefore be overshot by the calls already in flight and
queued when it ran out, and by one call per ``recheck`` per gateway after that.
"""

import asyncio
import contextlib
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from gateway.core.database import DATA_ERRORS, DATABASE_ERRORS, describe_database_error
from gateway.core.sql import utc_iso
from gateway.core.unit_of_work import create_log_unit_of_work_with_session
from gateway.log_config import logger
from gateway.models.memory import (
    MEMORY_PROVIDER_BILLED_OUTCOMES,
    SOURCE_MAX_LENGTH,
    MemoryProviderCallOutcome,
    MemoryProviderOperation,
)
from gateway.repositories.usage_and_telemetry import MemoryProviderCallRepository, ProviderCallGroup
from gateway.schemas.usage_and_telemetry import (
    MemoryProviderCallCounts,
    MemoryProviderOperationUsage,
    MemoryProviderUsage,
    MemoryProviderUsageRow,
)
from gateway.services.budgets import ChargedSubject, UnreservedCharge, UnreservedSpend
from gateway.services.memory import ProviderCall

_Subject = tuple[uuid.UUID, str | None, str | None]


class MemoryProviderUsageWriter:
    """Queue calls to memory providers and write them in batches, one block per batch, on the metering pool.

    A batch the database refuses for its contents is written row by row, so one bad row does not take the rest;
    one the database cannot take at all is dropped, as waiting would only back the queue up.
    """

    def __init__(
        self,
        *,
        enforce: bool = True,
        recheck: timedelta = timedelta(seconds=60),
        max_batch: int = 200,
        flush_interval: float = 1.0,
        max_queue: int = 10_000,
        stop_timeout: float = 10.0,
        retries: int = 2,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """``enforce`` false (a deployment whose budget strategy is disabled) still charges and never refuses."""
        self._enforce = enforce
        self._recheck = recheck
        self._retries = retries
        self._now = now
        # Each caller a charge left over budget, and until when its priced calls are refused.
        self._over_budget: dict[_Subject, datetime] = {}
        self._queue: asyncio.Queue[ProviderCall] = asyncio.Queue(maxsize=max_queue)
        self._max_batch = max_batch
        self._flush_interval = flush_interval
        self._stop_timeout = stop_timeout
        self._task: asyncio.Task[None] | None = None
        # Taken off the queue for the next batch while it gathers, so a stop then still writes it.
        self._held: list[ProviderCall] = []
        self._writing = False
        self._stopping = False
        # One batch at a time, so a flush returns only once what was queued before it is written.
        self._lock = asyncio.Lock()
        self.dropped = 0

    def record(self, call: ProviderCall) -> None:
        """Queue one call; a full queue drops it."""
        try:
            self._queue.put_nowait(call)
        except asyncio.QueueFull:
            self.dropped += 1
            logger.warning("The memory provider usage queue is full; a call to %s was not kept", call.provider_type)

    def over_budget(self, workspace_id: uuid.UUID, member_id: uuid.UUID | None, api_key_id: str | None) -> bool:
        """Whether a charge left a budget of this caller used up, and its window has not started again since."""
        if not self._enforce:
            return False
        subject = (workspace_id, None if member_id is None else str(member_id), api_key_id)
        until = self._over_budget.get(subject)
        if until is None:
            return False
        if self._now() >= until:
            del self._over_budget[subject]
            return False
        return True

    async def start(self) -> None:
        self._stopping = False
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Finish a batch being written, write what is still queued, and stop; give up after ``stop_timeout``."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._drain(), timeout=self._stop_timeout)
        left = self._queue.qsize() + len(self._held)
        if left:
            self.dropped += left
            logger.error("%d memory provider calls were not written before shutdown", left)

    async def flush(self) -> None:
        """Write everything queued now, and wait for a batch already being written."""
        async with self._lock:
            held, self._held = self._held, []
            batch = [*held, *self._take(self._max_batch - len(held))]
            while batch:
                await self._write(batch)
                batch = self._take(self._max_batch)

    async def _drain(self) -> None:
        self._stopping = True
        if self._task is not None:
            # Idle or gathering, the loop is cancelled; writing, it is let finish its batch.
            if not self._writing:
                self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()

    async def _run(self) -> None:
        while not self._stopping:
            self._held = [await self._queue.get()]
            # Gather for a moment, so a burst of recalls is one insert rather than many.
            await asyncio.sleep(self._flush_interval)
            async with self._lock:
                batch = [*self._held, *self._take(self._max_batch - len(self._held))]
                self._held = []
                self._writing = True
                try:
                    await self._write(batch)
                except Exception as exc:  # pragma: no cover - keeps the loop alive for the next batch
                    self.dropped += len(batch)
                    logger.error("%d memory provider calls were not kept: %s", len(batch), type(exc).__name__)
                finally:
                    self._writing = False

    def _take(self, most: int) -> list[ProviderCall]:
        batch: list[ProviderCall] = []
        while len(batch) < most:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return batch

    async def _write(self, batch: list[ProviderCall]) -> None:
        if not batch:
            return
        try:
            await self._insert_retrying(batch)
        except DATA_ERRORS as exc:
            logger.warning(
                "A batch of memory provider calls was refused; writing it row by row: %s", describe_database_error(exc)
            )
            for call in batch:
                try:
                    await self._insert([call])
                except DATABASE_ERRORS as row_exc:
                    self.dropped += 1
                    logger.warning("A memory provider call was not kept: %s", describe_database_error(row_exc))
        except DATABASE_ERRORS as exc:
            self.dropped += len(batch)
            logger.warning("%d memory provider calls were not kept: %s", len(batch), describe_database_error(exc))

    async def _insert_retrying(self, batch: list[ProviderCall]) -> None:
        """Write a batch, trying again on a failure the database may not repeat, such as a deadlock."""
        for attempt in range(self._retries + 1):
            try:
                await self._insert(batch)
                return
            except DATA_ERRORS:
                raise
            except DATABASE_ERRORS:
                if attempt == self._retries:
                    raise
                await asyncio.sleep(0.2 * 2**attempt)

    async def _insert(self, batch: list[ProviderCall]) -> None:
        """Write the rows and charge their costs in one transaction."""
        now = self._now()
        charges = [
            UnreservedCharge(
                workspace_id=call.workspace_id,
                user_id=None if call.member_id is None else str(call.member_id),
                api_key_id=call.api_key_id,
                cost=call.cost,
            )
            for call in batch
            if call.cost is not None and call.counts_toward_budget
        ]
        async with create_log_unit_of_work_with_session() as (session, uow), uow:
            await MemoryProviderCallRepository(uow).add_many([_row(call) for call in batch])
            charged = await UnreservedSpend(session).charge(charges, now=now)
        self._mark(charged, now)

    def _mark(self, charged: dict[_Subject, ChargedSubject], now: datetime) -> None:
        for subject, outcome in charged.items():
            if not outcome.exhausted:
                self._over_budget.pop(subject, None)
                continue
            latest = now + self._recheck
            until = outcome.until
            if until is not None and until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            self._over_budget[subject] = latest if until is None else min(until, latest)


def _row(call: ProviderCall) -> dict[str, Any]:
    return {
        "workspace_id": call.workspace_id,
        "provider_id": call.provider_id,
        "provider_name": call.provider_name,
        "provider_type": call.provider_type,
        "operation": call.operation,
        "outcome": call.outcome,
        "latency_ms": call.latency_ms,
        "results": call.results,
        "api_key_id": call.api_key_id,
        "member_id": call.member_id,
        "session_id": call.session_id[:SOURCE_MAX_LENGTH] if call.session_id else None,
        "cost": call.cost,
        "counts_toward_budget": call.counts_toward_budget,
        "created_at": call.at,
    }


_FAILED: frozenset[str] = frozenset({"unsupported", "timeout", "error", "cancelled", "over_budget"})
_BILLED: frozenset[str] = frozenset(MEMORY_PROVIDER_BILLED_OUTCOMES)


def _counts(groups: Iterable[ProviderCallGroup]) -> MemoryProviderCallCounts:
    groups = list(groups)
    calls = sum(group.calls for group in groups)
    outcomes: dict[MemoryProviderCallOutcome, int] = defaultdict(int)
    for group in groups:
        outcomes[cast(MemoryProviderCallOutcome, group.outcome)] += group.calls
    priced = sum(group.priced for group in groups)
    cost = sum((group.cost for group in groups if group.cost is not None), Decimal(0))
    return MemoryProviderCallCounts(
        calls=calls,
        outcomes=dict(outcomes),
        failures=sum(count for outcome, count in outcomes.items() if outcome in _FAILED),
        mean_latency_ms=sum(group.total_latency_ms for group in groups) / calls if calls else None,
        max_latency_ms=max((group.max_latency_ms for group in groups), default=None),
        cost=float(cost) if priced else None,
        priced_calls=priced,
        unpriced_calls=sum(group.unpriced for group in groups),
    )


def provider_usage_report(groups: list[ProviderCallGroup], *, start: datetime, end: datetime) -> MemoryProviderUsage:
    """The window's calls totaled, by provider and by each provider's operation; the most called first.

    A provider is keyed by its id, so a rename is one provider; one that was removed by the name it had.
    """
    by_provider: dict[str, list[ProviderCallGroup]] = defaultdict(list)
    for group in groups:
        key = str(group.provider_id) if group.provider_id is not None else f"removed:{group.provider_name}"
        by_provider[key].append(group)
    rows: list[MemoryProviderUsageRow] = []
    for mine in by_provider.values():
        by_operation: dict[str, list[ProviderCallGroup]] = defaultdict(list)
        for group in mine:
            by_operation[group.operation].append(group)
        operations = [
            MemoryProviderOperationUsage(
                operation=cast(MemoryProviderOperation, operation), **_counts(each).model_dump()
            )
            for operation, each in by_operation.items()
        ]
        operations.sort(key=lambda usage: (-usage.calls, usage.operation))
        first = mine[0]
        rows.append(
            MemoryProviderUsageRow(
                provider_id=first.provider_id,
                provider_name=first.provider_name,
                provider_type=first.provider_type,
                operations=operations,
                **_counts(mine).model_dump(),
            )
        )
    rows.sort(key=lambda row: (-row.calls, row.provider_name))
    return MemoryProviderUsage(start_date=utc_iso(start), end_date=utc_iso(end), totals=_counts(groups), providers=rows)


__all__ = ["MemoryProviderUsageWriter", "provider_usage_report"]
