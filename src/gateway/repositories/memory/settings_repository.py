"""Data access for ``memory_workspace_settings``. Flushes, never commits.

Not fenced: the table holds switches, never content, and the sweeps read it across workspaces.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Never

from sqlalchemy import func, select

from gateway.core.unit_of_work import UnitOfWork
from gateway.models.memory import MemoryProviderMode, MemoryWorkspaceSettings, MemoryWritePolicy
from gateway.repositories.base_repository import BaseRepository


class SettingsRepository(BaseRepository[MemoryWorkspaceSettings, Never, Never]):
    """Read and change a workspace's memory switches."""

    def __init__(self, uow: UnitOfWork) -> None:
        super().__init__(uow, MemoryWorkspaceSettings)

    async def of_workspace(self, workspace_id: uuid.UUID) -> MemoryWorkspaceSettings | None:
        """The workspace's switches, or None while it has never set them, which is memory off."""
        return await self.db.get(MemoryWorkspaceSettings, workspace_id)

    async def put(
        self,
        workspace_id: uuid.UUID,
        *,
        organization_id: uuid.UUID,
        enabled: bool,
        workspace_scope_enabled: bool,
        write_policy: MemoryWritePolicy,
        offer_to_every_request: bool,
        hide_external: bool,
        retention_days: int | None,
        auto_recall: bool,
        recall_min_similarity: float,
        recall_max_entries: int,
        rerank: tuple[bool, float, float | None],
        experiment: tuple[int, datetime | None, datetime | None],
        experiment_providers: tuple[str | None, str | None] = (None, None),
        tombstone_days: int,
    ) -> MemoryWorkspaceSettings:
        """Stage the workspace's switches, creating its row the first time.

        ``rerank`` is whether recall checks relevance, the score an entry must reach, and the similarity past
        which the check is skipped (None: never). ``experiment`` is the
        savings experiment's holdout, start and end, and ``experiment_providers`` the provider ids arm A and arm B of
        a provider comparison are served by (both None for any other experiment).
        """
        row = await self.of_workspace(workspace_id)
        if row is None:
            row = MemoryWorkspaceSettings(workspace_id=workspace_id, organization_id=organization_id)
            self.db.add(row)
        row.organization_id = organization_id
        row.enabled = enabled
        row.workspace_scope_enabled = workspace_scope_enabled
        row.write_policy = write_policy
        row.offer_to_every_request = offer_to_every_request
        row.hide_external = hide_external
        row.retention_days = retention_days
        row.auto_recall = auto_recall
        row.recall_min_similarity = recall_min_similarity
        row.recall_max_entries = recall_max_entries
        row.recall_rerank, row.recall_min_relevance, row.recall_rerank_skip_similarity = rerank
        row.experiment_holdout_percent, row.experiment_started_at, row.experiment_ended_at = experiment
        row.experiment_baseline_provider, row.experiment_challenger_provider = experiment_providers
        row.tombstone_days = tombstone_days
        await self.db.flush()
        return row

    async def set_experiment(
        self,
        workspace_id: uuid.UUID,
        *,
        organization_id: uuid.UUID,
        experiment: tuple[int, datetime | None, datetime | None],
        experiment_providers: tuple[str | None, str | None],
    ) -> MemoryWorkspaceSettings:
        """Stage the savings experiment alone, leaving every other switch as it is.

        Creates the workspace's row with the defaults the first time, which is memory off.
        """
        row = await self.of_workspace(workspace_id)
        if row is None:
            row = MemoryWorkspaceSettings(workspace_id=workspace_id, organization_id=organization_id)
            self.db.add(row)
        row.experiment_holdout_percent, row.experiment_started_at, row.experiment_ended_at = experiment
        row.experiment_baseline_provider, row.experiment_challenger_provider = experiment_providers
        await self.db.flush()
        return row

    async def enabled_workspaces(self) -> Sequence[tuple[uuid.UUID, uuid.UUID]]:
        """Every workspace that has memory on itself, with its organization, whose own switch the caller checks."""
        result = await self.db.execute(
            select(MemoryWorkspaceSettings.workspace_id, MemoryWorkspaceSettings.organization_id)
            .where(MemoryWorkspaceSettings.enabled.is_(True))
            .order_by(MemoryWorkspaceSettings.workspace_id)
        )
        return [(workspace_id, organization_id) for workspace_id, organization_id in result.all()]

    async def all(self) -> Sequence[MemoryWorkspaceSettings]:
        """Every workspace that has set its switches, on or off: retention runs for both."""
        result = await self.db.execute(select(MemoryWorkspaceSettings).order_by(MemoryWorkspaceSettings.workspace_id))
        return result.scalars().all()

    async def put_provider(
        self,
        workspace_id: uuid.UUID,
        *,
        organization_id: uuid.UUID,
        mode: MemoryProviderMode,
        provider_id: uuid.UUID | None,
        provider_settings: dict[str, Any] | None,
        pinned: bool = False,
    ) -> MemoryWorkspaceSettings:
        """Stage the workspace's provider choice, creating its row, memory off, the first time."""
        row = await self.of_workspace(workspace_id)
        if row is None:
            row = MemoryWorkspaceSettings(workspace_id=workspace_id, organization_id=organization_id, enabled=False)
            self.db.add(row)
        row.organization_id = organization_id
        row.provider_mode = mode
        row.provider_id = provider_id
        row.provider_settings = provider_settings
        row.provider_pinned = pinned
        await self.db.flush()
        return row

    async def pin_provider(
        self, workspace_id: uuid.UUID, *, mode: MemoryProviderMode, provider_id: uuid.UUID | None
    ) -> None:
        """Keep a workspace that has set up memory on the provider it uses now, its settings kept."""
        row = await self.of_workspace(workspace_id)
        if row is None:
            return
        row.provider_mode = mode
        row.provider_id = provider_id
        row.provider_pinned = True
        await self.db.flush()

    async def of_organization(self, organization_id: uuid.UUID) -> Sequence[MemoryWorkspaceSettings]:
        """Every workspace of the organization that has set up memory."""
        result = await self.db.execute(
            select(MemoryWorkspaceSettings)
            .where(MemoryWorkspaceSettings.organization_id == organization_id)
            .order_by(MemoryWorkspaceSettings.workspace_id)
        )
        return result.scalars().all()

    async def count_choosing(self, provider_id: uuid.UUID) -> int:
        """How many workspaces chose this stored provider."""
        result = await self.db.execute(
            select(func.count())
            .select_from(MemoryWorkspaceSettings)
            .where(MemoryWorkspaceSettings.provider_id == provider_id)
        )
        return int(result.scalar_one())
