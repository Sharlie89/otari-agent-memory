"""Which memory provider a workspace runs on, from what the deployment, its organization and it chose. Pure.

The one place the levels meet:

1. The deployment offers Otari's own memory, always, and the providers its operator stored; one of them may be
   the default, which every level that inherits uses. With none, the default is Otari's own.
2. An organization uses the deployment's default, Otari's own, or one stored provider. It may keep its workspaces
   to providers that declare certain localities, and it decides whether a workspace may choose for itself.
3. A workspace inherits its organization's provider, or, where the organization lets it, picks one the
   organization allows.

A provider that is selected and cannot serve (removed, switched off, of a type this build cannot build, or of a
locality the organization does not allow) leaves the workspace with no memory rather than moving it to another
store: what it already holds stays where it was written, and the dashboard says why.
"""

import uuid
from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from gateway.models.memory import MemoryProviderMode
from gateway.ports.memory_backend_port import MemoryCapability
from gateway.services.memory._provider_types import BACKEND_SWITCHES, MemoryProviderType, SettingValue

ProviderKind = Literal["builtin", "external"]
ProviderSource = Literal["deployment", "organization", "workspace"]
UnavailableReason = Literal[
    "provider_removed", "provider_disabled", "locality_not_allowed", "type_not_installed", "credential_unreadable"
]

BUILTIN_NAME: Final = "Otari"
# Otari's own memory does everything the port names.
BUILTIN_CAPABILITIES: Final = frozenset(MemoryCapability)

@dataclass(frozen=True)
class StoredProvider:
    """A provider the operator stored, as resolution reads it: no address, no key."""

    id: uuid.UUID
    name: str
    type: str
    routing_locality: str
    enabled: bool
    is_default: bool
    capabilities: frozenset[MemoryCapability]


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
    """What a workspace chose, and its settings for each stored provider, by provider id."""

    mode: MemoryProviderMode = "inherit"
    provider_id: uuid.UUID | None = None
    settings: Mapping[str, Mapping[str, object]] = field(default_factory=dict)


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
    """The provider a workspace runs on: its own choice where its organization lets it, else its organization's."""
    inherited = resolve_organization_provider(providers, organization, installed_types)
    if workspace.mode == "inherit":
        return inherited
    if not organization.workspaces_choose:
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
    """Each provider-dependent switch, and whether the provider takes it."""
    return {
        switch: effective.kind == "builtin" or (needs is not None and needs in effective.capabilities)
        for switch, needs in BACKEND_SWITCHES.items()
    }


def unsupported_changes(
    effective: EffectiveMemoryProvider, before: Mapping[str, object], after: Mapping[str, object]
) -> list[str]:
    """The provider-dependent switches ``after`` changes from ``before`` that the provider does not take.

    A switch sent back as it was is no change, so a client may send every switch as it read them.
    """
    supported = supported_switches(effective)
    return [
        switch
        for switch in BACKEND_SWITCHES
        if not supported[switch] and switch in after and after[switch] != before.get(switch)
    ]


def backend_settings(
    effective: EffectiveMemoryProvider,
    provider_type: MemoryProviderType | None,
    workspace: WorkspaceProviderChoice,
    switches: Mapping[str, object],
) -> dict[str, SettingValue | None]:
    """What a stored provider's backend gets in ``MemoryContext.settings``: its own settings, then the switches it takes.

    Empty for Otari's own memory, which reads its switches itself.
    """
    if effective.kind == "builtin" or effective.provider_id is None or provider_type is None:
        return {}
    chosen = workspace.settings.get(str(effective.provider_id), {})
    settings: dict[str, SettingValue | None] = dict(provider_type.settings_with_defaults(chosen))
    supported = supported_switches(effective)
    for switch in BACKEND_SWITCHES:
        value = switches.get(switch)
        if supported[switch] and switch in switches and (value is None or isinstance(value, str | int | float)):
            settings[switch] = value
    return settings
