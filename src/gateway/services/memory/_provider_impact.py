"""What a change to the deployment's default or an organization's provider does, and how it is applied.

A change is resolved before and after over every workspace that set up memory (``_provider_resolution.moves``),
then each workspace that would switch store is asked whether it already holds memory. Applied with
``keep_existing``, those are pinned to the store they use now and only the rest move.
"""

import uuid
from collections import Counter
from collections.abc import Collection, Container, Sequence
from dataclasses import dataclass

from gateway.models.memory import MemoryOrganizationSettings, MemoryWorkspaceSettings
from gateway.repositories.memory import MemoryRepositories
from gateway.schemas.memory import MemoryProviderImpactPublic, MemoryProviderMoveGroupPublic
from gateway.services.memory._provider_resolution import (
    KnownWorkspace,
    Levels,
    OrganizationProviderChoice,
    StoredProvider,
    WorkspaceMove,
    WorkspaceProviderChoice,
    moved_organizations,
    moves,
)


def organization_choice(row: MemoryOrganizationSettings | None) -> OrganizationProviderChoice:
    """An organization's stored choice as resolution reads it; no row is every default."""
    if row is None:
        return OrganizationProviderChoice()
    return OrganizationProviderChoice(
        mode=row.provider_mode,
        provider_id=row.provider_id,
        workspaces_choose=row.workspaces_choose_provider,
        allowed_localities=frozenset(row.allowed_localities) if row.allowed_localities is not None else None,
    )


def workspace_choice(row: MemoryWorkspaceSettings | None) -> WorkspaceProviderChoice:
    """A workspace's stored choice as resolution reads it; no row is every default."""
    if row is None:
        return WorkspaceProviderChoice()
    settings = row.provider_settings if isinstance(row.provider_settings, dict) else {}
    return WorkspaceProviderChoice(
        mode=row.provider_mode,
        provider_id=row.provider_id,
        settings={key: value for key, value in settings.items() if isinstance(value, dict)},
        pinned=row.provider_pinned,
    )


@dataclass(frozen=True)
class Impact:
    """The workspaces a change moves or stops, which of them hold memory, and the organizations it reaches."""

    moved: tuple[WorkspaceMove, ...]
    holding: frozenset[uuid.UUID]
    organizations: frozenset[uuid.UUID]

    @property
    def switching(self) -> list[WorkspaceMove]:
        """The workspaces that would switch to another store."""
        return [move for move in self.moved if move.changes_backend]

    @property
    def needs_confirmation(self) -> bool:
        return bool(self.switching) or bool(self.organizations)

    def public(self) -> MemoryProviderImpactPublic:
        switching = self.switching
        groups: Counter[tuple[str, uuid.UUID | None, str, uuid.UUID | None, bool]] = Counter()
        holding: Counter[tuple[str, uuid.UUID | None, str, uuid.UUID | None, bool]] = Counter()
        for move in self.moved:
            key = (move.before.name, move.before.backend, move.after.name, move.after.backend, not move.after.available)
            groups[key] += 1
            if move.workspace_id in self.holding:
                holding[key] += 1
        reached = self.organizations | {move.organization_id for move in switching}
        return MemoryProviderImpactPublic(
            organizations=len(reached),
            organizations_with_memory=len(
                {move.organization_id for move in switching if move.workspace_id in self.holding}
            ),
            workspaces=len(switching),
            workspaces_with_memory=sum(1 for move in switching if move.workspace_id in self.holding),
            workspaces_stopping=sum(1 for move in self.moved if move.before.available and not move.after.available),
            groups=[
                MemoryProviderMoveGroupPublic(
                    from_name=from_name,
                    from_provider_id=from_id,
                    to_name=to_name,
                    to_provider_id=to_id,
                    stops=stops,
                    workspaces=count,
                    workspaces_with_memory=holding[(from_name, from_id, to_name, to_id, stops)],
                )
                for (from_name, from_id, to_name, to_id, stops), count in sorted(
                    groups.items(), key=lambda item: (-item[1], item[0][0], item[0][2])
                )
            ],
            requires_confirmation=self.needs_confirmation,
        )


class ProviderMoves:
    """Reads the levels a change is resolved over, measures what it does, and pins what it must not move."""

    def __init__(self, repos: MemoryRepositories, types: Container[str]) -> None:
        self._repos = repos
        self._types = types

    async def levels(
        self, providers: dict[uuid.UUID, StoredProvider], organization_id: uuid.UUID | None = None
    ) -> tuple[Levels, dict[uuid.UUID, MemoryWorkspaceSettings]]:
        """Every workspace that set up memory, deployment-wide or in one organization, and what each level chose."""
        organization_rows: Sequence[MemoryOrganizationSettings]
        if organization_id is None:
            organization_rows = await self._repos.organizations.all()
            workspace_rows = await self._repos.settings.all()
        else:
            row = await self._repos.organizations.of_organization(organization_id)
            organization_rows = [row] if row is not None else []
            workspace_rows = await self._repos.settings.of_organization(organization_id)
        levels = Levels(
            providers=providers,
            organizations={row.organization_id: organization_choice(row) for row in organization_rows},
            workspaces=tuple(
                KnownWorkspace(row.workspace_id, row.organization_id, workspace_choice(row)) for row in workspace_rows
            ),
        )
        return levels, {row.workspace_id: row for row in workspace_rows}

    async def measure(
        self,
        before: Levels,
        after: Levels,
        rows: dict[uuid.UUID, MemoryWorkspaceSettings],
        organization_ids: Collection[uuid.UUID],
    ) -> Impact:
        """What going from ``before`` to ``after`` does. Runs in the caller's block."""
        moved = tuple(moves(before, after, self._types))
        holding = frozenset(
            [move.workspace_id for move in moved if move.changes_backend and await self._holds(move, rows)]
        )
        organizations = frozenset(moved_organizations(before, after, organization_ids, self._types))
        return Impact(moved, holding, organizations)

    async def keep_existing(self, impact: Impact) -> int:
        """Pin each workspace the change would move that already holds memory to the store it uses now."""
        pinned = 0
        for move in impact.switching:
            if move.workspace_id not in impact.holding:
                continue
            if move.before.kind == "builtin":
                await self._repos.settings.pin_provider(move.workspace_id, mode="builtin", provider_id=None)
            else:
                await self._repos.settings.pin_provider(
                    move.workspace_id, mode="external", provider_id=move.before.provider_id
                )
            pinned += 1
        return pinned

    async def _holds(self, move: WorkspaceMove, rows: dict[uuid.UUID, MemoryWorkspaceSettings]) -> bool:
        """Whether the workspace already holds memory where it is now.

        Otari's own store is counted. What another provider keeps is the provider's, so a workspace on one counts
        as holding memory while its memory is on: a confirmation that over-counts is the safe side.
        """
        counts = await self._repos.entries.count_by_status(move.workspace_id)
        if any(counts.values()):
            return True
        row = rows.get(move.workspace_id)
        return move.before.kind == "external" and row is not None and row.enabled

