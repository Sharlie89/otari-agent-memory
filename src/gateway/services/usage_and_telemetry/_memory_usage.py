"""Agent memory's own model calls as usage rows.

Memory names what it needs as ``MemoryMeter``; the usage rows are this domain's, so this implements it on its
repository.
"""

import uuid

from gateway.core.unit_of_work import UnitOfWork
from gateway.repositories.usage_and_telemetry import UsageLogRepository
from gateway.services.memory import ModelUse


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
