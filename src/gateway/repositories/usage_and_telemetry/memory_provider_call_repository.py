"""Data access for ``memory_provider_calls``: the calls Otari made to memory providers it does not run."""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Never

from sqlalchemy import and_, case, func, select

from gateway.core.sql import WorkspaceIds, in_workspaces
from gateway.core.unit_of_work import UnitOfWork
from gateway.models.memory import MEMORY_PROVIDER_BILLED_OUTCOMES
from gateway.models.usage import MemoryProviderCall
from gateway.repositories.base_repository import BaseRepository


@dataclass(frozen=True)
class ProviderCallGroup:
    """The window's calls that share a provider, an operation and an outcome, totaled.

    ``cost`` sums the priced calls and is None where none was priced; ``unpriced`` counts the calls the provider
    answered that had no rate.
    """

    provider_id: uuid.UUID | None
    provider_name: str
    provider_type: str
    operation: str
    outcome: str
    calls: int
    total_latency_ms: int
    max_latency_ms: int
    cost: Decimal | None
    priced: int
    unpriced: int


@dataclass(frozen=True)
class SessionProviderCalls:
    """One session's calls to memory providers in the window: how many, what the priced ones cost, and how many
    the provider answered with no rate."""

    session_id: str
    calls: int
    cost: Decimal
    unpriced: int


def _unpriced() -> Any:
    billed = MemoryProviderCall.outcome.in_(MEMORY_PROVIDER_BILLED_OUTCOMES)
    return func.sum(case((and_(billed, MemoryProviderCall.cost.is_(None)), 1), else_=0))


class MemoryProviderCallRepository(BaseRepository[MemoryProviderCall, Never, Never]):
    """Write the calls in batches, and total them over a window of some workspaces."""

    def __init__(self, uow: UnitOfWork) -> None:
        super().__init__(uow, MemoryProviderCall)

    async def add_many(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Stage one row per mapping of its columns, together, in the open block."""
        if not rows:
            return
        self.db.add_all([MemoryProviderCall(**row) for row in rows])
        await self.db.flush()

    async def groups(
        self, workspaces: WorkspaceIds | None, *, since: datetime, until: datetime
    ) -> list[ProviderCallGroup]:
        """The window's calls in ``workspaces`` (None: every workspace) by provider, operation and outcome."""
        conditions = [MemoryProviderCall.created_at >= since, MemoryProviderCall.created_at < until]
        if workspaces is not None:
            conditions.append(in_workspaces(MemoryProviderCall.workspace_id, workspaces))
        result = await self.db.execute(
            select(
                MemoryProviderCall.provider_id,
                MemoryProviderCall.provider_name,
                MemoryProviderCall.provider_type,
                MemoryProviderCall.operation,
                MemoryProviderCall.outcome,
                func.count(),
                func.sum(MemoryProviderCall.latency_ms),
                func.max(MemoryProviderCall.latency_ms),
                func.sum(MemoryProviderCall.cost),
                func.count(MemoryProviderCall.cost),
                _unpriced(),
            )
            .where(*conditions)
            .group_by(
                MemoryProviderCall.provider_id,
                MemoryProviderCall.provider_name,
                MemoryProviderCall.provider_type,
                MemoryProviderCall.operation,
                MemoryProviderCall.outcome,
            )
        )
        return [
            ProviderCallGroup(
                provider_id=provider_id,
                provider_name=name,
                provider_type=provider_type,
                operation=operation,
                outcome=outcome,
                calls=int(calls),
                total_latency_ms=int(total or 0),
                max_latency_ms=int(slowest or 0),
                cost=Decimal(str(cost)) if cost is not None else None,
                priced=int(priced or 0),
                unpriced=int(unpriced or 0),
            )
            for provider_id, name, provider_type, operation, outcome, calls, total, slowest, cost, priced, unpriced in (
                result.all()
            )
        ]

    async def by_session(
        self, workspace_id: uuid.UUID, *, since: datetime, until: datetime
    ) -> list[SessionProviderCalls]:
        """Each session's calls in the workspace in the window; calls that named no session are left out."""
        result = await self.db.execute(
            select(
                MemoryProviderCall.session_id,
                func.count(),
                func.coalesce(func.sum(MemoryProviderCall.cost), 0),
                _unpriced(),
            )
            .where(
                MemoryProviderCall.workspace_id == workspace_id,
                MemoryProviderCall.created_at >= since,
                MemoryProviderCall.created_at < until,
                MemoryProviderCall.session_id.is_not(None),
            )
            .group_by(MemoryProviderCall.session_id)
        )
        return [
            SessionProviderCalls(
                session_id=session, calls=int(calls), cost=Decimal(str(cost)), unpriced=int(unpriced or 0)
            )
            for session, calls, cost, unpriced in result.all()
        ]
