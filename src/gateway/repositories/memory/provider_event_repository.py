"""Data access for ``memory_provider_events``. Flushes, never commits."""

import uuid
from datetime import datetime

from sqlalchemy import case, delete, func, select

from gateway.core.unit_of_work import UnitOfWork
from gateway.models.memory import MemoryProviderEvent
from gateway.repositories.memory.fenced_repository import FencedRepository


class ProviderEventRepository(FencedRepository[MemoryProviderEvent]):
    """Record what a session's memory provider answered during an experiment, and total it per arm."""

    def __init__(self, uow: UnitOfWork) -> None:
        super().__init__(uow, MemoryProviderEvent)

    async def record(
        self,
        workspace_id: uuid.UUID,
        *,
        arm: str,
        provider: str,
        operation: str,
        outcome: str,
        results: int | None,
        write_state: str | None,
        latency_ms: int,
    ) -> None:
        """Stage one event."""
        await self._fence(workspace_id)
        self.db.add(
            MemoryProviderEvent(
                workspace_id=workspace_id,
                arm=arm,
                provider=provider,
                operation=operation,
                outcome=outcome,
                results=results,
                write_state=write_state,
                latency_ms=latency_ms,
            )
        )
        await self.db.flush()

    async def totals(
        self, workspace_id: uuid.UUID, *, since: datetime, until: datetime
    ) -> list[tuple[str, str, str, str, str | None, int, int, int, int]]:
        """The window's events grouped by arm, provider, operation, outcome and write state.

        Each row is those five, then how many calls, how many returned something, their total latency in
        milliseconds and the slowest one.
        """
        await self._fence(workspace_id)
        result = await self.db.execute(
            select(
                MemoryProviderEvent.arm,
                MemoryProviderEvent.provider,
                MemoryProviderEvent.operation,
                MemoryProviderEvent.outcome,
                MemoryProviderEvent.write_state,
                func.count(),
                func.sum(case((MemoryProviderEvent.results > 0, 1), else_=0)),
                func.sum(MemoryProviderEvent.latency_ms),
                func.max(MemoryProviderEvent.latency_ms),
            )
            .where(
                MemoryProviderEvent.workspace_id == workspace_id,
                MemoryProviderEvent.created_at >= since,
                MemoryProviderEvent.created_at < until,
            )
            .group_by(
                MemoryProviderEvent.arm,
                MemoryProviderEvent.provider,
                MemoryProviderEvent.operation,
                MemoryProviderEvent.outcome,
                MemoryProviderEvent.write_state,
            )
        )
        return [
            (arm, provider, operation, outcome, state, int(calls), int(found or 0), int(total or 0), int(slowest or 0))
            for arm, provider, operation, outcome, state, calls, found, total, slowest in result.all()
        ]

    async def delete_older(self, workspace_id: uuid.UUID, *, created_before: datetime) -> int:
        """Delete the workspace's events recorded before ``created_before``."""
        await self._fence(workspace_id)
        result = await self.db.execute(
            delete(MemoryProviderEvent)
            .where(MemoryProviderEvent.workspace_id == workspace_id, MemoryProviderEvent.created_at < created_before)
            .returning(MemoryProviderEvent.id)
        )
        return len(result.scalars().all())

    async def delete_all(self, workspace_id: uuid.UUID) -> int:
        """Delete every event of the workspace."""
        await self._fence(workspace_id)
        result = await self.db.execute(
            delete(MemoryProviderEvent)
            .where(MemoryProviderEvent.workspace_id == workspace_id)
            .returning(MemoryProviderEvent.id)
        )
        return len(result.scalars().all())
