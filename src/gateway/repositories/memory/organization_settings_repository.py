"""Data access for ``memory_organization_settings``. Flushes, never commits.

Not fenced: the table holds one switch per organization, never content.
"""

import uuid
from collections.abc import Collection, Sequence
from typing import Never

from sqlalchemy import func, select

from gateway.core.unit_of_work import UnitOfWork
from gateway.models.memory import MemoryOrganizationSettings, MemoryProviderMode
from gateway.repositories.base_repository import BaseRepository


class OrganizationSettingsRepository(BaseRepository[MemoryOrganizationSettings, Never, Never]):
    """Read and change an organization's memory switch, and the memory provider its workspaces use."""

    def __init__(self, uow: UnitOfWork) -> None:
        super().__init__(uow, MemoryOrganizationSettings)

    async def enabled(self, organization_id: uuid.UUID) -> bool:
        """Whether the organization has memory on. No row is off."""
        row = await self.db.get(MemoryOrganizationSettings, organization_id)
        return row is not None and row.enabled

    async def enabled_among(self, organization_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
        """The organizations among ``organization_ids`` that have memory on."""
        if not organization_ids:
            return set()
        result = await self.db.execute(
            select(MemoryOrganizationSettings.organization_id).where(
                MemoryOrganizationSettings.organization_id.in_(list(organization_ids)),
                MemoryOrganizationSettings.enabled.is_(True),
            )
        )
        return set(result.scalars().all())

    async def put(self, organization_id: uuid.UUID, *, enabled: bool) -> MemoryOrganizationSettings:
        """Stage the organization's switch, creating its row the first time."""
        row = await self.db.get(MemoryOrganizationSettings, organization_id)
        if row is None:
            row = MemoryOrganizationSettings(organization_id=organization_id)
            self.db.add(row)
        row.enabled = enabled
        await self.db.flush()
        return row

    async def of_organization(self, organization_id: uuid.UUID) -> MemoryOrganizationSettings | None:
        """The organization's row, or None while it has never set anything, which is memory off and every default."""
        return await self.db.get(MemoryOrganizationSettings, organization_id)

    async def put_provider(
        self,
        organization_id: uuid.UUID,
        *,
        mode: MemoryProviderMode,
        provider_id: uuid.UUID | None,
        workspaces_choose: bool,
        allowed_localities: Collection[str] | None,
    ) -> MemoryOrganizationSettings:
        """Stage the organization's provider choice, creating its row, memory off, the first time."""
        row = await self.db.get(MemoryOrganizationSettings, organization_id)
        if row is None:
            row = MemoryOrganizationSettings(organization_id=organization_id, enabled=False)
            self.db.add(row)
        row.provider_mode = mode
        row.provider_id = provider_id
        row.workspaces_choose_provider = workspaces_choose
        row.allowed_localities = sorted(allowed_localities) if allowed_localities is not None else None
        await self.db.flush()
        return row

    async def all(self) -> Sequence[MemoryOrganizationSettings]:
        """Every organization that has set anything about memory."""
        result = await self.db.execute(
            select(MemoryOrganizationSettings).order_by(MemoryOrganizationSettings.organization_id)
        )
        return result.scalars().all()

    async def count_choosing(self, provider_id: uuid.UUID) -> int:
        """How many organizations chose this stored provider."""
        result = await self.db.execute(
            select(func.count())
            .select_from(MemoryOrganizationSettings)
            .where(MemoryOrganizationSettings.provider_id == provider_id)
        )
        return int(result.scalar_one())
