"""Agent memory's own model calls as usage rows, and the usage its savings experiment reads.

The experiment also reads what each session's calls to a memory provider Otari does not run cost.

Memory names what it needs as ``MemoryMeter`` and ``UsageLedger``; the usage rows are this domain's, so these
implement both on its repository.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from gateway.core.metered_pricing import calculate_token_cost
from gateway.core.unit_of_work import UnitOfWork
from gateway.repositories.usage_and_telemetry import MemoryProviderCallRepository, UsageLogRepository
from gateway.services.memory import MemoryCallUsage, MemoryModels, ModelUse, ProviderCallCost, SessionUsage
from gateway.services.pricing_service import find_model_pricing


class MemoryUsageMeter:
    """Memory's model calls as usage rows of their workspace, staged in the memory service's own block."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._usage = UsageLogRepository(uow)

    async def record(self, workspace_id: uuid.UUID, api_key_id: str | None, use: ModelUse) -> None:
        await self._usage.record_side_call(
            workspace_id=workspace_id,
            api_key_id=api_key_id,
            model=use.model,
            provider=use.provider,
            endpoint=use.endpoint,
            succeeded=use.succeeded,
            prompt_tokens=use.prompt_tokens,
            completion_tokens=use.completion_tokens,
            latency_ms=use.latency_ms,
        )


class MemoryUsageLedger:
    """A workspace's usage rows, as memory's savings experiment reads them, each read in a block of its own."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow
        self._usage = UsageLogRepository(uow)
        self._provider_calls = MemoryProviderCallRepository(uow)

    async def sessions(self, workspace_id: uuid.UUID, since: datetime, until: datetime) -> dict[str, SessionUsage]:
        async with self._uow:
            totals = await self._usage.session_totals(
                workspace_id, since=since, until=until, excluding_endpoints=MemoryModels.ENDPOINT_PREFIX
            )
        return {
            row.session: SessionUsage(
                requests=row.requests,
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cache_read_tokens=row.cache_read_tokens,
                cost=float(row.cost) if row.cost is not None else None,
            )
            for row in totals
        }

    async def memory_calls(
        self, workspace_id: uuid.UUID, since: datetime, until: datetime
    ) -> dict[str, MemoryCallUsage]:
        """Memory's own model calls in the window, by endpoint, priced where their model has a rate.

        The usage rows of these calls carry no cost of their own, so each (endpoint, model, provider) group is priced
        here at the rate in force when the window ends, the way any request is. An endpoint's cost is None where one
        of its groups has no rate, since a partial sum would read as a smaller bill.
        """
        async with self._uow:
            totals = await self._usage.endpoint_totals(
                workspace_id, since=since, until=until, endpoints=MemoryModels.ENDPOINT_PREFIX
            )
            costs: dict[str, Decimal | None] = {}
            for row in totals:
                rate = await find_model_pricing(self._usage.db, row.provider, row.model, as_of=until)
                cost = (
                    None
                    if rate is None
                    else calculate_token_cost(
                        rate,
                        input_tokens=row.input_tokens,
                        output_tokens=row.output_tokens,
                        cache_tokens_included=True,
                        quantize=False,
                    )
                )
                known = costs.get(row.endpoint, Decimal(0))
                costs[row.endpoint] = None if cost is None or known is None else known + cost
        calls: dict[str, MemoryCallUsage] = {}
        for row in totals:
            before = calls.get(row.endpoint)
            cost = costs[row.endpoint]
            calls[row.endpoint] = MemoryCallUsage(
                calls=(before.calls if before else 0) + row.calls,
                input_tokens=(before.input_tokens if before else 0) + row.input_tokens,
                output_tokens=(before.output_tokens if before else 0) + row.output_tokens,
                cost=float(cost) if cost is not None else None,
            )
        return calls

    async def provider_calls(
        self, workspace_id: uuid.UUID, since: datetime, until: datetime
    ) -> dict[str, ProviderCallCost]:
        """Each session's calls to memory providers Otari does not run, in the window, by its trace id.

        Priced when each call was made, at the provider's rate then; a call with no rate adds no cost and is counted
        as unpriced.
        """
        async with self._uow:
            sessions = await self._provider_calls.by_session(workspace_id, since=since, until=until)
        return {
            row.session_id: ProviderCallCost(calls=row.calls, cost=float(row.cost), unpriced=row.unpriced)
            for row in sessions
        }
