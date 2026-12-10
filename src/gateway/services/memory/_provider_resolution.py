"""Which memory provider a workspace runs on, from what the deployment, its organization and it chose. Pure.

The one place the levels meet:

1. The deployment offers Otari's own memory, always, and the providers its operator stored; one of them may be
   the default, which every level that inherits uses. With none, the default is Otari's own.
2. An organization uses the deployment's default, Otari's own, or one stored provider: the deployment's, or one it
   connected itself, which no other organization is shown. It may keep its workspaces
   to providers that declare certain localities, and it decides whether a workspace may choose for itself.
3. A workspace inherits its organization's provider, or, where the organization lets it, picks one the
   organization allows. A workspace pinned when a change above it would have moved it keeps its provider whatever
   its organization lets it choose.

A provider that is selected and cannot serve (removed, switched off, of a type this build cannot build, or of a
locality the organization does not allow) leaves the workspace with no memory rather than moving it to another
store: what it already holds stays where it was written, and the dashboard says why.

What a change above a workspace does to it is computed here too, by resolving before and after
(:func:`moves`), so the impact a change is confirmed against is the one it has.
"""

import uuid
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from gateway.models.memory import MemoryProviderMode
from gateway.ports.memory_backend_port import MemoryCapability
from gateway.services.memory._provider_types import BUILTIN_ONLY_SWITCHES, MemoryProviderType, SettingValue

ProviderKind = Literal["builtin", "external"]
ProviderSource = Literal["deployment", "organization", "workspace"]
UnavailableReason = Literal[
    "provider_removed",
    "provider_disabled",
    "locality_not_allowed",
    "type_not_installed",
    "credential_unreadable",
    "not_allowed",
]

BUILTIN_NAME: Final = "Otari"
# Otari's own memory does everything the port names.
BUILTIN_CAPABILITIES: Final = frozenset(MemoryCapability)


@dataclass(frozen=True)
class StoredProvider:
    """A stored provider as resolution reads it: no address, no key.

    ``organization_id`` is the organization that connected it, None for the deployment's. Resolution is handed only
    the providers the level it resolves may see, so another organization's is never among them.
    """

    id: uuid.UUID
    name: str
    type: str
    routing_locality: str
    enabled: bool
    is_default: bool
    capabilities: frozenset[MemoryCapability]
    organization_id: uuid.UUID | None = None


@dataclass(frozen=True)
class OrganizationProviderChoice:
    """What an organization chose. The defaults are an organization that never chose anything."""

    mode: MemoryProviderMode = "inherit"
    provider_id: uuid.UUID | None = None
    workspaces_choose: bool = False
    # None allows every locality.
    allowed_localities: frozenset[str] | None = None


@dataclass(frozen=True)
class WorkspaceProviderChoice:
    """What a workspace chose, and its settings for each stored provider, by provider id.

    ``pinned`` is a choice made for the workspace when a change above it would have moved it: it holds whether or
    not its organization lets workspaces choose, until the workspace's managers choose again.
    """

    mode: MemoryProviderMode = "inherit"
    provider_id: uuid.UUID | None = None
    settings: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    pinned: bool = False


@dataclass(frozen=True)
class EffectiveMemoryProvider:
    """The provider a level ends up on, which level chose it, and why it cannot serve, where it cannot.

    ``workspace_choice_ignored`` is a workspace that chose a provider of its own while its organization no longer
    lets it: the choice is kept and does nothing until the organization lets workspaces choose again.
    """

    kind: ProviderKind
    source: ProviderSource
    provider: StoredProvider | None = None
    provider_id: uuid.UUID | None = None
    unavailable: UnavailableReason | None = None
    workspace_choice_ignored: bool = False

    @property
    def available(self) -> bool:
        return self.unavailable is None

    @property
    def backend(self) -> uuid.UUID | None:
        """Which store keeps the memory: the stored provider's id, or None for Otari's own."""
        return self.provider_id if self.kind == "external" else None

    @property
    def name(self) -> str:
        if self.kind == "builtin":
            return BUILTIN_NAME
        return self.provider.name if self.provider is not None else "A removed provider"

    @property
    def type(self) -> str | None:
        return self.provider.type if self.provider is not None else None

    @property
    def routing_locality(self) -> str | None:
        return self.provider.routing_locality if self.provider is not None else None

    @property
    def capabilities(self) -> frozenset[MemoryCapability]:
        if self.kind == "builtin":
            return BUILTIN_CAPABILITIES
        return self.provider.capabilities if self.provider is not None else frozenset()


def locality_allowed(provider: StoredProvider, allowed_localities: frozenset[str] | None) -> bool:
    """Whether the organization's localities admit ``provider``. Otari's own memory is never a stored provider."""
    return allowed_localities is None or provider.routing_locality in allowed_localities


def deployment_default(providers: Mapping[uuid.UUID, StoredProvider]) -> StoredProvider | None:
    """The stored provider every inheriting level uses, or None for Otari's own."""
    return next((provider for provider in providers.values() if provider.is_default), None)


def _external(
    providers: Mapping[uuid.UUID, StoredProvider],
    provider_id: uuid.UUID,
    source: ProviderSource,
    organization: OrganizationProviderChoice,
    installed_types: Container[str],
) -> EffectiveMemoryProvider:
    provider = providers.get(provider_id)
    reason: UnavailableReason | None = None
    if provider is None:
        reason = "provider_removed"
    elif not provider.enabled:
        reason = "provider_disabled"
    elif provider.type not in installed_types:
        reason = "type_not_installed"
    elif not locality_allowed(provider, organization.allowed_localities):
        reason = "locality_not_allowed"
    return EffectiveMemoryProvider(
        kind="external", source=source, provider=provider, provider_id=provider_id, unavailable=reason
    )


def resolve_organization_provider(
    providers: Mapping[uuid.UUID, StoredProvider],
    organization: OrganizationProviderChoice,
    installed_types: Container[str],
) -> EffectiveMemoryProvider:
    """The provider an organization's workspaces inherit."""
    if organization.mode == "builtin":
        return EffectiveMemoryProvider(kind="builtin", source="organization")
    if organization.mode == "external" and organization.provider_id is not None:
        return _external(providers, organization.provider_id, "organization", organization, installed_types)
    default = deployment_default(providers)
    if default is None:
        return EffectiveMemoryProvider(kind="builtin", source="deployment")
    return _external(providers, default.id, "deployment", organization, installed_types)


def resolve_workspace_provider(
    providers: Mapping[uuid.UUID, StoredProvider],
    organization: OrganizationProviderChoice,
    workspace: WorkspaceProviderChoice,
    installed_types: Container[str],
) -> EffectiveMemoryProvider:
    """The provider a workspace runs on: its own choice where its organization lets it or it is pinned, else its
    organization's."""
    inherited = resolve_organization_provider(providers, organization, installed_types)
    if workspace.mode == "inherit":
        return inherited
    if not organization.workspaces_choose and not workspace.pinned:
        return EffectiveMemoryProvider(
            kind=inherited.kind,
            source=inherited.source,
            provider=inherited.provider,
            provider_id=inherited.provider_id,
            unavailable=inherited.unavailable,
            workspace_choice_ignored=True,
        )
    if workspace.mode == "builtin":
        return EffectiveMemoryProvider(kind="builtin", source="workspace")
    if workspace.provider_id is None:
        return inherited
    return _external(providers, workspace.provider_id, "workspace", organization, installed_types)


def supported_switches(effective: EffectiveMemoryProvider) -> dict[str, bool]:
    """Each provider-dependent switch, and whether the provider takes it: only Otari's own memory takes them."""
    return dict.fromkeys(BUILTIN_ONLY_SWITCHES, effective.kind == "builtin")


def unsupported_changes(
    effective: EffectiveMemoryProvider, before: Mapping[str, object], after: Mapping[str, object]
) -> list[str]:
    """The provider-dependent switches ``after`` changes from ``before`` that the provider does not take.

    A switch sent back as it was is no change, so a client may send every switch as it read them.
    """
    supported = supported_switches(effective)
    return [
        switch
        for switch in BUILTIN_ONLY_SWITCHES
        if not supported[switch] and switch in after and after[switch] != before.get(switch)
    ]


def backend_settings(
    effective: EffectiveMemoryProvider, provider_type: MemoryProviderType | None, workspace: WorkspaceProviderChoice
) -> dict[str, SettingValue]:
    """What a stored provider's backend gets in ``MemoryContext.settings``: its own settings, defaults filled in.

    Empty for Otari's own memory, which reads its switches itself.
    """
    if effective.kind == "builtin" or effective.provider_id is None or provider_type is None:
        return {}
    return provider_type.settings_with_defaults(workspace.settings.get(str(effective.provider_id), {}))


# -- What a change above a workspace does to it ------------------------------------------


@dataclass(frozen=True)
class KnownWorkspace:
    """A workspace that set up memory, as a move is computed over it."""

    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    choice: WorkspaceProviderChoice


@dataclass(frozen=True)
class Levels:
    """Everything resolution reads: the stored providers, each organization's choice, and each workspace's."""

    providers: Mapping[uuid.UUID, StoredProvider]
    organizations: Mapping[uuid.UUID, OrganizationProviderChoice]
    workspaces: tuple[KnownWorkspace, ...]

    def organization(self, organization_id: uuid.UUID) -> OrganizationProviderChoice:
        return self.organizations.get(organization_id, OrganizationProviderChoice())


@dataclass(frozen=True)
class WorkspaceMove:
    """A workspace a change moves to another store, or whose memory it stops."""

    workspace_id: uuid.UUID
    organization_id: uuid.UUID
    before: EffectiveMemoryProvider
    after: EffectiveMemoryProvider

    @property
    def changes_backend(self) -> bool:
        return self.before.backend != self.after.backend or self.before.kind != self.after.kind


def moves(before: Levels, after: Levels, installed_types: Container[str]) -> list[WorkspaceMove]:
    """Each workspace whose store changes between ``before`` and ``after``, or whose memory stops.

    Both sides must hold the same workspaces; ``after`` differs only in what the change would write.
    """
    changed: list[WorkspaceMove] = []
    for known in after.workspaces:
        then = resolve_workspace_provider(
            before.providers, before.organization(known.organization_id), known.choice, installed_types
        )
        now = resolve_workspace_provider(
            after.providers, after.organization(known.organization_id), known.choice, installed_types
        )
        stops = then.available and not now.available
        if then.backend != now.backend or then.kind != now.kind or stops:
            changed.append(WorkspaceMove(known.workspace_id, known.organization_id, then, now))
    return changed


def moved_organizations(
    before: Levels, after: Levels, organization_ids: Iterable[uuid.UUID], installed_types: Container[str]
) -> set[uuid.UUID]:
    """The organizations among ``organization_ids`` whose own provider, the one their workspaces inherit, changes."""
    moved: set[uuid.UUID] = set()
    for organization_id in organization_ids:
        then = resolve_organization_provider(before.providers, before.organization(organization_id), installed_types)
        now = resolve_organization_provider(after.providers, after.organization(organization_id), installed_types)
        if then.backend != now.backend or then.kind != now.kind:
            moved.add(organization_id)
    return moved
