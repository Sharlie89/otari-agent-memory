"""Memory providers: the ones the operator connects, the one each organization and workspace chooses, and the
selection the request path builds a backend from.

Every level's choice meets in :mod:`._provider_resolution`; this module reads the rows, checks each change, and
asks a provider what it can do. A provider is never called inside a Unit of Work block.
"""

import asyncio
import dataclasses
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from gateway.core.unit_of_work import UnitOfWork
from gateway.exceptions.memory_exceptions import (
    InvalidMemoryProviderError,
    MemoryProviderChoiceLockedError,
    MemoryProviderInUseError,
    MemoryProviderMovesUnconfirmedError,
    MemoryProviderNotFoundError,
    MemorySwitchesUnsupportedError,
)
from gateway.exceptions.shared_exceptions import SecretBoxUnavailableTenancyError
from gateway.log_config import logger
from gateway.models.memory import MemoryProvider
from gateway.models.tenancy import User
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
    MemoryBackendSetupError,
    MemoryCapability,
    MemoryContext,
    MemoryFlagReason,
    MemoryItem,
    MemoryItemWithHistory,
    MemoryWrite,
    SearchFilters,
    WriteReceipt,
)
from gateway.ports.memory_backend_resolver_port import MemoryBackendChoices, MemoryBackendOption
from gateway.repositories.memory import MemoryRepositories
from gateway.schemas.memory import (
    EffectiveMemoryProviderPublic,
    MemoryProviderCreate,
    MemoryProviderImpactPublic,
    MemoryProviderMoves,
    MemoryProviderOptionPublic,
    MemoryProviderPricing,
    MemoryProviderPublic,
    MemoryProviderSettingFieldPublic,
    MemoryProvidersPublic,
    MemoryProviderTestPublic,
    MemoryProviderTypePublic,
    MemoryProviderUpdate,
    OrganizationMemoryProviderPublic,
    OrganizationMemoryProviderUpdate,
    WorkspaceMemoryProviderPublic,
    WorkspaceMemoryProviderUpdate,
)
from gateway.services.memory._provider_impact import (
    Impact,
    ProviderMoves,
    organization_choice,
    workspace_choice,
)
from gateway.services.memory._provider_resolution import (
    BUILTIN_CAPABILITIES,
    BUILTIN_NAME,
    EffectiveMemoryProvider,
    OrganizationProviderChoice,
    StoredProvider,
    WorkspaceProviderChoice,
    backend_settings,
    deployment_default,
    locality_allowed,
    resolve_organization_provider,
    resolve_workspace_provider,
    supported_switches,
    unsupported_changes,
)
from gateway.services.memory._provider_types import (
    ExternalProviderConfig,
    MemoryProviderType,
    MemoryProviderTypes,
    ProviderSettingField,
    SettingValue,
)
from gateway.services.memory._provider_usage import (
    MeteredMemoryBackend,
    MeteredProvider,
    ProviderCallMeter,
    ProviderCallPricing,
)
from gateway.services.memory._service import MemoryService
from gateway.services.secret_box import (
    SecretBoxUnavailableError,
    SecretDecryptionError,
    decrypt_secret,
    encrypt_secret,
)
from gateway.services.url_safety import UnsafeURLError, validate_provider_api_base

# How long a connection test waits for a provider to say what it can do.
PROBE_SECONDS = 10.0
_STORED = "the memory provider's key"


class WorkspaceManagerChecks(Protocol):
    """Who may choose a provider: an organization's owners and admins, and a workspace's."""

    async def require_manager(self, user: User, workspace_id: uuid.UUID) -> uuid.UUID: ...

    async def require_organization_manager(self, user: User) -> uuid.UUID: ...


@dataclass(frozen=True)
class SelectedMemoryProvider:
    """The provider a workspace's memory runs on now, with what its backend needs to be built and called.

    ``config`` is the stored provider with its key decrypted, None for Otari's own memory and for a provider that
    cannot serve. ``settings`` is what goes into ``MemoryContext.settings``, and ``pricing`` what its calls cost.
    """

    effective: EffectiveMemoryProvider
    config: ExternalProviderConfig | None = None
    settings: Mapping[str, SettingValue | None] = dataclasses.field(default_factory=dict)
    pricing: ProviderCallPricing = dataclasses.field(default_factory=ProviderCallPricing)

    @property
    def available(self) -> bool:
        return self.effective.available

    @property
    def is_builtin(self) -> bool:
        return self.effective.kind == "builtin"


class MemoryProviderUnavailableError(MemoryBackendError):
    """The workspace's selected memory provider cannot serve. ``reason`` is the one its pages show.

    Every path that meets a backend error already answers that memory is unavailable; this one says why in logs.
    """

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(f"The memory provider {provider} cannot serve: {reason}")
        self.provider = provider
        self.reason = reason


class _WithSettings(MemoryBackend):
    """A stored provider's backend that hands every call the workspace's settings for it in ``MemoryContext``."""

    def __init__(self, backend: MemoryBackend, settings: Mapping[str, SettingValue]) -> None:
        self._backend = backend
        self._settings = dict(settings)

    @property
    def name(self) -> str:
        return self._backend.name

    @property
    def capabilities(self) -> frozenset[MemoryCapability]:
        return self._backend.capabilities

    def _ctx(self, ctx: MemoryContext) -> MemoryContext:
        return dataclasses.replace(ctx, settings=self._settings)

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        return await self._backend.recall(self._ctx(ctx), turn, context, limit=limit)

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        return await self._backend.search(self._ctx(ctx), query, limit=limit, filters=filters)

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        return await self._backend.get(self._ctx(ctx), item_id)

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        return await self._backend.add(self._ctx(ctx), write)

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        return await self._backend.forget(self._ctx(ctx), item_id)

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt | None:
        return await self._backend.confirm(self._ctx(ctx), item_id)

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        return await self._backend.flag(self._ctx(ctx), item_id, reason)

    async def erase(self, workspace_id: uuid.UUID) -> None:
        await self._backend.erase(workspace_id)


class MemoryBackendFactory:
    """Builds the backend a selection names: Otari's own through ``builtin``, a stored provider through its type.

    A stored provider's backend is built from what was stored, its declared capabilities included, so building one
    makes no call to the provider. Where ``meter`` is given, every call to it is metered there, at its rate.
    """

    def __init__(self, types: MemoryProviderTypes, meter: ProviderCallMeter | None = None) -> None:
        self._types = types
        self._meter = meter

    def build(self, selected: SelectedMemoryProvider, builtin: Callable[[], MemoryBackend]) -> MemoryBackend:
        """The backend to call for ``selected``; ``builtin`` builds Otari's own.

        Raises:
            MemoryProviderUnavailableError: the selected provider cannot serve, so memory is unavailable.
        """
        effective = selected.effective
        if effective.unavailable is not None:
            raise MemoryProviderUnavailableError(effective.name, effective.unavailable)
        if selected.is_builtin:
            return builtin()
        provider_type = self._types.get(selected.config.type) if selected.config is not None else None
        if selected.config is None or provider_type is None:
            raise MemoryProviderUnavailableError(effective.name, "type_not_installed")
        settings = {key: value for key, value in selected.settings.items() if value is not None}
        backend = provider_type.build(selected.config, settings)
        # Otari decides by this name which writes its own consolidator checks; another provider never takes it.
        if backend.name == MemoryService.BACKEND_NAME:
            raise MemoryProviderUnavailableError(effective.name, "reserved_name")
        configured = _WithSettings(backend, settings)
        if self._meter is None:
            return configured
        config = selected.config
        metered = MeteredProvider(config.provider_id, config.name, config.type, selected.pricing)
        return MeteredMemoryBackend(configured, metered, self._meter)


def _stored(row: MemoryProvider) -> StoredProvider:
    return StoredProvider(
        id=row.id,
        name=row.name,
        type=row.type,
        routing_locality=row.routing_locality,
        enabled=row.enabled,
        is_default=row.is_default,
        capabilities=_capabilities(row.capabilities),
    )


def _capabilities(values: Sequence[str] | None) -> frozenset[MemoryCapability]:
    """What a row declares, leaving out a name this build does not know."""
    known = {capability.value for capability in MemoryCapability}
    return frozenset(MemoryCapability(value) for value in values or () if value in known)


def _sorted_capabilities(capabilities: frozenset[MemoryCapability]) -> list[MemoryCapability]:
    return sorted(capabilities, key=lambda capability: capability.value)


def masked_api_base(api_base: str | None) -> str | None:
    """An address as the API shows it: no userinfo, query or fragment, where a credential could ride."""
    if api_base is None:
        return None
    try:
        parts = urlsplit(api_base)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port is not None else ""
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    return urlunsplit((parts.scheme, f"{host}{port}", parts.path, "", ""))


def _backend_option(effective: EffectiveMemoryProvider) -> MemoryBackendOption:
    return MemoryBackendOption(
        provider_id=effective.backend,
        name=effective.name,
        routing_locality=effective.routing_locality,
        capabilities=effective.capabilities,
        available=effective.available,
    )


def _effective_public(effective: EffectiveMemoryProvider) -> EffectiveMemoryProviderPublic:
    return EffectiveMemoryProviderPublic(
        kind=effective.kind,
        provider_id=effective.provider_id,
        name=effective.name,
        type=effective.type,
        routing_locality=effective.routing_locality,  # type: ignore[arg-type]
        capabilities=_sorted_capabilities(effective.capabilities),
        source=effective.source,
        available=effective.available,
        unavailable_reason=effective.unavailable,
        workspace_choice_ignored=effective.workspace_choice_ignored,
    )


def _builtin_option() -> MemoryProviderOptionPublic:
    return MemoryProviderOptionPublic(
        kind="builtin",
        provider_id=None,
        name=BUILTIN_NAME,
        type=None,
        routing_locality=None,
        capabilities=_sorted_capabilities(BUILTIN_CAPABILITIES),
        allowed=True,
    )


def _option(provider: StoredProvider, allowed_localities: frozenset[str] | None) -> MemoryProviderOptionPublic:
    return MemoryProviderOptionPublic(
        kind="external",
        provider_id=provider.id,
        name=provider.name,
        type=provider.type,
        routing_locality=provider.routing_locality,  # type: ignore[arg-type]
        capabilities=_sorted_capabilities(provider.capabilities),
        allowed=locality_allowed(provider, allowed_localities),
    )


def _field_public(setting: ProviderSettingField) -> MemoryProviderSettingFieldPublic:
    return MemoryProviderSettingFieldPublic(
        name=setting.name,
        label=setting.label,
        kind=setting.kind,
        default=setting.default,
        description=setting.description,
        minimum=setting.minimum,
        maximum=setting.maximum,
        choices=list(setting.choices),
    )


def _type_public(provider_type: MemoryProviderType) -> MemoryProviderTypePublic:
    return MemoryProviderTypePublic(
        type=provider_type.type,
        label=provider_type.label,
        description=provider_type.description,
        default_capabilities=_sorted_capabilities(provider_type.default_capabilities),
        settings=[_field_public(setting) for setting in provider_type.settings],
        requires_api_base=provider_type.requires_api_base,
        requires_api_key=provider_type.requires_api_key,
        takes_options=provider_type.check_options is not None,
    )


def _checked_options(provider_type: MemoryProviderType, values: Mapping[str, Any] | None) -> dict[str, Any] | None:
    try:
        return provider_type.options_of(values)
    except ValueError as exc:
        raise InvalidMemoryProviderError(str(exc)) from None


def _checked_pricing(body: MemoryProviderPricing | None) -> ProviderCallPricing:
    """What an operator sent as a provider's rate, checked; None or an empty one is no rate.

    Raises:
        InvalidMemoryProviderError: a rate out of bounds.
    """
    if body is None:
        return ProviderCallPricing()
    try:
        return ProviderCallPricing.checked(body.per_call, body.per_operation)
    except ValueError as exc:
        raise InvalidMemoryProviderError(str(exc)) from None


def _pricing_public(pricing: ProviderCallPricing) -> MemoryProviderPricing | None:
    if not pricing.is_set:
        return None
    return MemoryProviderPricing(
        per_call=None if pricing.per_call is None else float(pricing.per_call),
        per_operation={operation: float(rate) for operation, rate in pricing.per_operation.items()},
    )


def _require_own_name(name: str) -> None:
    """Refuse a name that reads as Otari's own memory, which no connected provider may present itself as."""
    if name.strip().casefold() in {MemoryService.BACKEND_NAME, BUILTIN_NAME.casefold(), "builtin", "otari memory"}:
        raise InvalidMemoryProviderError("That name is Otari's own memory's. Give the provider a name of its own.")


def _normalized_base(api_base: str | None) -> str | None:
    if api_base is None:
        return None
    trimmed = api_base.strip()
    return trimmed or None


def _last4(api_key: str) -> str | None:
    return api_key[-4:] if len(api_key) > 4 else None


class MemoryProviderService:
    """Connect memory providers, let each organization and workspace choose one, and select it for a call."""

    def __init__(
        self,
        uow: UnitOfWork,
        repos: MemoryRepositories,
        types: MemoryProviderTypes,
        managers: WorkspaceManagerChecks | None,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._uow = uow
        self._repos = repos
        self._types = types
        self._managers = managers
        self._now = now
        self._moves = ProviderMoves(repos, types)

    # -- What the request path calls ------------------------------------------

    async def select(self, organization_id: uuid.UUID | None, workspace_id: uuid.UUID) -> SelectedMemoryProvider:
        """The provider the workspace's memory runs on, its key decrypted, and the settings its backend gets.

        ``organization_id`` may be None, as a call about a whole workspace names none: the workspace's row says.
        """
        async with self._uow:
            levels = await self._levels_of(organization_id, workspace_id)
            providers, organization, choice = levels
            effective = resolve_workspace_provider(providers, organization, choice, self._types)
            stored = await self._stored_if_serving(effective)
        return self._selected(effective, stored, choice)

    async def select_provider(
        self, organization_id: uuid.UUID | None, workspace_id: uuid.UUID, provider_id: uuid.UUID | None
    ) -> SelectedMemoryProvider:
        """A provider other than the workspace's own, for a session that compares it: one it could choose.

        ``provider_id`` None is Otari's own memory. A provider the workspace could not choose (its organization
        does not let it, or the provider is off, not in the build, or of a locality the organization leaves out)
        is selected as unavailable, as the workspace's own would be.
        """
        async with self._uow:
            providers, organization, choice = await self._levels_of(organization_id, workspace_id)
            current = resolve_workspace_provider(providers, organization, choice, self._types)
            effective = self._challenger(providers, organization, current, provider_id)
            stored = await self._stored_if_serving(effective)
        return self._selected(effective, stored, choice)

    async def choices(self, organization_id: uuid.UUID | None, workspace_id: uuid.UUID) -> MemoryBackendChoices:
        """The provider the workspace runs on, and the others it could compare it with."""
        async with self._uow:
            providers, organization, choice = await self._levels_of(organization_id, workspace_id)
        current = resolve_workspace_provider(providers, organization, choice, self._types)
        candidates: list[uuid.UUID | None] = [None, *providers]
        challengers = [
            effective
            for candidate in candidates
            if (effective := self._challenger(providers, organization, current, candidate)).available
            and (effective.kind, effective.backend) != (current.kind, current.backend)
        ]
        return MemoryBackendChoices(
            current=_backend_option(current), challengers=tuple(_backend_option(each) for each in challengers)
        )

    def _challenger(
        self,
        providers: Mapping[uuid.UUID, StoredProvider],
        organization: OrganizationProviderChoice,
        current: EffectiveMemoryProvider,
        provider_id: uuid.UUID | None,
    ) -> EffectiveMemoryProvider:
        """``provider_id`` as the workspace would get it by choosing it; unavailable where it could not choose it."""
        as_chosen = WorkspaceProviderChoice(
            mode="builtin" if provider_id is None else "external", provider_id=provider_id, pinned=True
        )
        effective = resolve_workspace_provider(providers, organization, as_chosen, self._types)
        is_current = (effective.kind, effective.backend) == (current.kind, current.backend)
        if not organization.workspaces_choose and not is_current and effective.available:
            return dataclasses.replace(effective, unavailable="not_allowed")
        return effective

    async def _levels_of(
        self, organization_id: uuid.UUID | None, workspace_id: uuid.UUID
    ) -> tuple[dict[uuid.UUID, StoredProvider], OrganizationProviderChoice, WorkspaceProviderChoice]:
        providers = await self._providers()
        row = await self._repos.settings.of_workspace(workspace_id)
        organization_id = organization_id or (row.organization_id if row is not None else None)
        organization = await self._repos.organizations.of_organization(organization_id) if organization_id else None
        return providers, organization_choice(organization), workspace_choice(row)

    async def _stored_if_serving(self, effective: EffectiveMemoryProvider) -> MemoryProvider | None:
        if effective.kind == "external" and effective.available and effective.provider_id is not None:
            return await self._repos.providers.get(effective.provider_id)
        return None

    def _selected(
        self, effective: EffectiveMemoryProvider, stored: MemoryProvider | None, choice: WorkspaceProviderChoice
    ) -> SelectedMemoryProvider:
        if effective.kind == "builtin" or not effective.available or stored is None:
            return SelectedMemoryProvider(effective)
        try:
            api_key = decrypt_secret(stored.encrypted_api_key) if stored.encrypted_api_key is not None else None
        except (SecretBoxUnavailableError, SecretDecryptionError):
            logger.warning("Memory provider %s has a key this deployment cannot decrypt", stored.id)
            return SelectedMemoryProvider(dataclasses.replace(effective, unavailable="credential_unreadable"))
        config = ExternalProviderConfig(
            provider_id=stored.id,
            name=stored.name,
            type=stored.type,
            api_base=stored.api_base,
            api_key=api_key,
            routing_locality=stored.routing_locality,
            capabilities=effective.capabilities,
            options=stored.options or {},
        )
        settings = backend_settings(effective, self._types.get(stored.type), choice)
        return SelectedMemoryProvider(effective, config, settings, ProviderCallPricing.from_stored(stored.call_pricing))

    async def check_switches(
        self,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        before: Mapping[str, object],
        after: Mapping[str, object],
    ) -> None:
        """Refuse a change to a switch the workspace's provider does not take. Runs in the caller's block.

        Raises:
            MemorySwitchesUnsupportedError: names each such switch.
        """
        providers = await self._providers()
        organization = await self._repos.organizations.of_organization(organization_id)
        row = await self._repos.settings.of_workspace(workspace_id)
        effective = resolve_workspace_provider(
            providers, organization_choice(organization), workspace_choice(row), self._types
        )
        refused = unsupported_changes(effective, before, after)
        if refused:
            raise MemorySwitchesUnsupportedError(effective.name, refused)

    # -- What the operator calls ------------------------------------------------

    async def list_providers(self) -> MemoryProvidersPublic:
        """Every stored provider, oldest first, with how many levels chose each, and the types this build has."""
        async with self._uow:
            rows = await self._repos.providers.list_all()
            data = [await self._public(row) for row in rows]
        return MemoryProvidersPublic(data=data, types=[_type_public(t) for t in self._types.all()])

    async def create_provider(self, body: MemoryProviderCreate) -> MemoryProviderPublic:
        """Connect a provider and ask it what it can do; one that does not answer starts on its type's defaults.

        Raises:
            InvalidMemoryProviderError: the type is not installed, or the address, key or default is wrong.
            MemoryProviderConflictError: the name is taken.
            MemoryProviderMovesUnconfirmedError: making it the default moves workspaces and ``moves`` is unset.
            SecretBoxUnavailableTenancyError: no usable ``OTARI_SECRET_KEY``.
        """
        provider_type = self._type_or_fail(body.type)
        _require_own_name(body.name)
        api_base = _normalized_base(body.api_base)
        await self._check_address(provider_type, api_base, has_key=body.api_key is not None)
        if body.is_default and not body.enabled:
            raise InvalidMemoryProviderError("A provider that is off cannot be the default.")
        options = _checked_options(provider_type, body.options)
        pricing = _checked_pricing(body.pricing)
        encrypted = self._encrypt(body.api_key)
        capabilities, checked_at, _ = await self._probe(
            provider_type,
            ExternalProviderConfig(
                provider_id=uuid.uuid4(),
                name=body.name,
                type=body.type,
                api_base=api_base,
                api_key=body.api_key,
                routing_locality=body.routing_locality,
                capabilities=provider_type.default_capabilities,
                options=options or {},
            ),
        )
        async with self._uow:
            row = await self._repos.providers.insert(
                name=body.name,
                type=body.type,
                api_base=api_base,
                encrypted_api_key=encrypted,
                api_key_last4=_last4(body.api_key) if body.api_key is not None else None,
                routing_locality=body.routing_locality,
                options=options,
                call_pricing=pricing.stored(),
                enabled=body.enabled,
                is_default=False,
                capabilities=[capability.value for capability in _sorted_capabilities(capabilities)],
                capabilities_checked_at=checked_at,
            )
            if body.is_default:
                await self._confirm_default(row.id, body.moves)
                await self._repos.providers.clear_default_but(row.id)
                row.is_default = True
                row = await self._repos.providers.save(row)
            public = await self._public(row)
        logger.info("Memory provider %s of type %s was connected", row.id, row.type)
        return public

    async def update_provider(self, provider_id: uuid.UUID, patch: MemoryProviderUpdate) -> MemoryProviderPublic:
        """Change a provider. A new address, key or options ask it again what it can do.

        The stored key is kept when none is sent and the address stays the same: the key goes to that address.

        Raises:
            MemoryProviderNotFoundError: no provider has this id.
            InvalidMemoryProviderError: the address, key or default is wrong.
            MemoryProviderConflictError: the name is taken.
            MemoryProviderMovesUnconfirmedError: the default changes, which moves workspaces, and ``moves`` is unset.
            SecretBoxUnavailableTenancyError: no usable ``OTARI_SECRET_KEY``.
        """
        async with self._uow:
            row = await self._get(provider_id)
        provider_type = self._types.get(row.type)
        api_base = _normalized_base(patch.api_base) if "api_base" in patch.model_fields_set else row.api_base
        keeps_key = patch.api_key is None and not patch.clear_api_key and api_base == row.api_base
        new_key = None if keeps_key else patch.api_key
        has_key = new_key is not None or (keeps_key and row.encrypted_api_key is not None)
        if provider_type is not None:
            await self._check_address(provider_type, api_base, has_key=has_key)
        options = row.options
        if "options" in patch.model_fields_set:
            if provider_type is None:
                raise InvalidMemoryProviderError("This build cannot check options for a provider of this type.")
            options = _checked_options(provider_type, patch.options)
        pricing = _checked_pricing(patch.pricing) if "pricing" in patch.model_fields_set else None
        enabled = row.enabled if patch.enabled is None else patch.enabled
        is_default = row.is_default if patch.is_default is None else patch.is_default
        if is_default and not enabled and patch.is_default:
            raise InvalidMemoryProviderError("A provider that is off cannot be the default.")
        encrypted = row.encrypted_api_key if keeps_key else self._encrypt(new_key)
        reprobe = provider_type is not None and (api_base != row.api_base or not keeps_key or options != row.options)
        capabilities: frozenset[MemoryCapability] | None = None
        checked_at: datetime | None = None
        if reprobe and provider_type is not None:
            key = new_key if not keeps_key else self._decrypt_or_none(row.encrypted_api_key)
            capabilities, checked_at, _ = await self._probe(
                provider_type, self._config(row, api_base=api_base, api_key=key, options=options)
            )
        async with self._uow:
            row = await self._get(provider_id)
            if is_default != row.is_default:
                # Making it the default moves every inheriting level to it; ending it, back to Otari's own memory.
                await self._confirm_default(row.id if is_default else None, patch.moves)
            if patch.name is not None:
                _require_own_name(patch.name)
                row.name = patch.name.strip() or row.name
            row.api_base = api_base
            row.options = options
            if pricing is not None:
                row.call_pricing = pricing.stored()
            if not keeps_key:
                row.encrypted_api_key = encrypted
                row.api_key_last4 = _last4(new_key) if new_key is not None else None
            if patch.routing_locality is not None:
                row.routing_locality = patch.routing_locality
            row.enabled = enabled
            if capabilities is not None:
                row.capabilities = [capability.value for capability in _sorted_capabilities(capabilities)]
                row.capabilities_checked_at = checked_at
            if patch.is_default:
                await self._repos.providers.clear_default_but(row.id)
            row.is_default = is_default
            row = await self._repos.providers.save(row)
            public = await self._public(row)
        logger.info("Memory provider %s was changed", row.id)
        return public

    async def default_impact(self, provider_id: uuid.UUID | None) -> MemoryProviderImpactPublic:
        """What making ``provider_id`` the default, or Otari's own memory where None, would do. Changes nothing.

        Raises:
            MemoryProviderNotFoundError: no provider has this id.
        """
        async with self._uow:
            if provider_id is not None:
                await self._get(provider_id)
            return (await self._default_impact(provider_id)).public()

    async def delete_provider(self, provider_id: uuid.UUID) -> None:
        """Remove a provider and its key, once no level chose it and it is not the default.

        Raises:
            MemoryProviderNotFoundError: no provider has this id.
            MemoryProviderInUseError: it is the default, or an organization or workspace chose it.
        """
        async with self._uow:
            row = await self._get(provider_id)
            if row.is_default:
                raise MemoryProviderInUseError(row.name, is_default=True)
            organizations = await self._repos.organizations.count_choosing(row.id)
            workspaces = await self._repos.settings.count_choosing(row.id)
            if organizations or workspaces:
                raise MemoryProviderInUseError(row.name, organizations=organizations, workspaces=workspaces)
            await self._repos.providers.delete_row(row)
        logger.info("Memory provider %s was removed", provider_id)

    async def test_provider(self, provider_id: uuid.UUID) -> MemoryProviderTestPublic:
        """Ask a provider what it can do, and store the answer where it gives one.

        Raises:
            MemoryProviderNotFoundError: no provider has this id.
        """
        async with self._uow:
            row = await self._get(provider_id)
        provider_type = self._types.get(row.type)
        if provider_type is None:
            return MemoryProviderTestPublic(
                ok=False,
                capabilities=_sorted_capabilities(_capabilities(row.capabilities)),
                message="This build cannot reach a provider of this type.",
            )
        if row.api_base is not None:
            try:
                await validate_provider_api_base(row.api_base)
            except UnsafeURLError:
                return MemoryProviderTestPublic(
                    ok=False,
                    capabilities=_sorted_capabilities(_capabilities(row.capabilities)),
                    message="The gateway refuses to reach this address.",
                )
        capabilities, checked_at, failure = await self._probe(
            provider_type,
            self._config(
                row,
                api_base=row.api_base,
                api_key=self._decrypt_or_none(row.encrypted_api_key),
                options=row.options,
            ),
        )
        if failure is not None:
            return MemoryProviderTestPublic(
                ok=False, capabilities=_sorted_capabilities(_capabilities(row.capabilities)), message=failure
            )
        async with self._uow:
            row = await self._get(provider_id)
            row.capabilities = [capability.value for capability in _sorted_capabilities(capabilities)]
            row.capabilities_checked_at = checked_at
            await self._repos.providers.save(row)
        return MemoryProviderTestPublic(ok=True, capabilities=_sorted_capabilities(capabilities), message=None)

    # -- What an organization's managers call -----------------------------------

    async def organization_provider(self, user: User) -> OrganizationMemoryProviderPublic:
        """The provider the caller's organization uses and how far its workspaces may choose. Its owners and admins."""
        organization_id = await self._managers_or_fail().require_organization_manager(user)
        async with self._uow:
            return await self._organization_public(organization_id)

    async def change_organization_provider(
        self, user: User, change: OrganizationMemoryProviderUpdate
    ) -> OrganizationMemoryProviderPublic:
        """Choose the provider the organization's workspaces use, and how far they may choose for themselves.

        Raises:
            InvalidMemoryProviderError: the provider is not one the organization can use.
            MemoryProviderMovesUnconfirmedError: the change moves workspaces and ``moves`` is unset.
        """
        organization_id = await self._managers_or_fail().require_organization_manager(user)
        allowed = sorted(set(change.allowed_localities)) if change.allowed_localities is not None else None
        async with self._uow:
            impact = await self._organization_impact(organization_id, change)
            self._require_confirmed(impact, change.moves)
            if change.moves == "keep_existing":
                await self._moves.keep_existing(impact)
            await self._repos.organizations.put_provider(
                organization_id,
                mode=change.mode,
                provider_id=change.provider_id if change.mode == "external" else None,
                workspaces_choose=change.workspaces_choose_provider,
                allowed_localities=allowed,
            )
            public = await self._organization_public(organization_id)
        logger.info("Organization %s chose memory provider mode %s", organization_id, change.mode)
        return public

    async def organization_impact(
        self, user: User, change: OrganizationMemoryProviderUpdate
    ) -> MemoryProviderImpactPublic:
        """What choosing ``change`` would do to the organization's workspaces. Changes nothing.

        Raises:
            InvalidMemoryProviderError: the provider is not one the organization can use.
        """
        organization_id = await self._managers_or_fail().require_organization_manager(user)
        async with self._uow:
            return (await self._organization_impact(organization_id, change)).public()

    # -- What a workspace's managers call ---------------------------------------

    async def workspace_provider(self, user: User, workspace_id: uuid.UUID) -> WorkspaceMemoryProviderPublic:
        """The provider the workspace runs on, what it may choose among, and its settings for it."""
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            return await self._workspace_public(organization_id, workspace_id)

    async def change_workspace_provider(
        self, user: User, workspace_id: uuid.UUID, change: WorkspaceMemoryProviderUpdate
    ) -> WorkspaceMemoryProviderPublic:
        """Choose the workspace's provider, or inherit its organization's, and set that provider's own settings.

        Raises:
            MemoryProviderChoiceLockedError: the organization does not let its workspaces choose.
            InvalidMemoryProviderError: the provider is not one the workspace can use, or a setting is wrong.
        """
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            providers = await self._providers()
            organization = organization_choice(await self._repos.organizations.of_organization(organization_id))
            row = await self._repos.settings.of_workspace(workspace_id)
            current = workspace_choice(row)
            provider_id = change.provider_id if change.mode == "external" else None
            # Sending a pinned choice back as it is, with new settings say, keeps the pin.
            keeps_pin = current.pinned and change.mode == current.mode and provider_id == current.provider_id
            if change.mode != "inherit" and not organization.workspaces_choose and not keeps_pin:
                raise MemoryProviderChoiceLockedError
            if provider_id is not None and not keeps_pin:
                self._require_choosable(providers, provider_id, organization.allowed_localities)
            after = WorkspaceProviderChoice(
                mode=change.mode, provider_id=provider_id, settings=current.settings, pinned=keeps_pin
            )
            effective = resolve_workspace_provider(providers, organization, after, self._types)
            stored_settings = {key: dict(value) for key, value in current.settings.items()}
            if change.settings:
                provider_type = self._types.get(effective.type) if effective.type is not None else None
                if effective.kind == "builtin" or effective.provider_id is None or provider_type is None:
                    raise InvalidMemoryProviderError(
                        f"{effective.name} takes no provider settings; its switches are the workspace's own."
                    )
                try:
                    checked = provider_type.check_settings(change.settings)
                except ValueError as exc:
                    raise InvalidMemoryProviderError(str(exc)) from None
                stored_settings[str(effective.provider_id)] = dict(checked)
            await self._repos.settings.put_provider(
                workspace_id,
                organization_id=organization_id,
                mode=change.mode,
                provider_id=provider_id,
                provider_settings=stored_settings or None,
                pinned=keeps_pin,
            )
            public = await self._workspace_public(organization_id, workspace_id)
        logger.info("Workspace %s chose memory provider mode %s", workspace_id, change.mode)
        return public

    # -- Helpers ------------------------------------------------------------------

    async def _default_impact(self, provider_id: uuid.UUID | None) -> Impact:
        """What making ``provider_id`` the deployment's default, None for Otari's own memory, does to every level."""
        providers = await self._providers()
        before, rows = await self._moves.levels(providers)
        after = dataclasses.replace(
            before,
            providers={
                key: dataclasses.replace(provider, is_default=key == provider_id) for key, provider in providers.items()
            },
        )
        organization_ids = set(before.organizations) | {known.organization_id for known in before.workspaces}
        return await self._moves.measure(before, after, rows, organization_ids)

    async def _confirm_default(self, provider_id: uuid.UUID | None, moves_choice: MemoryProviderMoves | None) -> None:
        """Refuse a default change that moves workspaces unless ``moves_choice`` says how, then apply that."""
        impact = await self._default_impact(provider_id)
        self._require_confirmed(impact, moves_choice)
        if moves_choice == "keep_existing":
            pinned = await self._moves.keep_existing(impact)
            logger.info("A memory default change pinned %s workspaces to the provider they use", pinned)

    async def _organization_impact(
        self, organization_id: uuid.UUID, change: OrganizationMemoryProviderUpdate
    ) -> Impact:
        providers = await self._providers()
        allowed = frozenset(change.allowed_localities) if change.allowed_localities is not None else None
        if change.mode == "external" and change.provider_id is not None:
            self._require_choosable(providers, change.provider_id, allowed)
        before, rows = await self._moves.levels(providers, organization_id)
        current = before.organization(organization_id)
        chosen = dataclasses.replace(
            current,
            mode=change.mode,
            provider_id=change.provider_id if change.mode == "external" else None,
            workspaces_choose=change.workspaces_choose_provider,
            allowed_localities=allowed,
        )
        after = dataclasses.replace(before, organizations={**before.organizations, organization_id: chosen})
        return await self._moves.measure(before, after, rows, [organization_id])

    @staticmethod
    def _require_confirmed(impact: Impact, moves_choice: MemoryProviderMoves | None) -> None:
        if impact.needs_confirmation and moves_choice is None:
            raise MemoryProviderMovesUnconfirmedError(len(impact.switching), len(impact.holding))

    def _managers_or_fail(self) -> WorkspaceManagerChecks:
        if self._managers is None:
            msg = "this memory provider service was built without management checks"
            raise RuntimeError(msg)
        return self._managers

    async def _providers(self) -> dict[uuid.UUID, StoredProvider]:
        return {row.id: _stored(row) for row in await self._repos.providers.list_all()}

    async def _get(self, provider_id: uuid.UUID) -> MemoryProvider:
        row = await self._repos.providers.get(provider_id)
        if row is None:
            raise MemoryProviderNotFoundError
        return row

    async def _public(self, row: MemoryProvider) -> MemoryProviderPublic:
        return MemoryProviderPublic(
            id=row.id,
            name=row.name,
            type=row.type,
            type_installed=row.type in self._types,
            api_base=masked_api_base(row.api_base),
            api_key_last4=row.api_key_last4,
            has_api_key=row.encrypted_api_key is not None,
            routing_locality=row.routing_locality,
            enabled=row.enabled,
            is_default=row.is_default,
            capabilities=_sorted_capabilities(_capabilities(row.capabilities)),
            capabilities_checked_at=row.capabilities_checked_at,
            options=row.options,
            pricing=_pricing_public(ProviderCallPricing.from_stored(row.call_pricing)),
            organizations=await self._repos.organizations.count_choosing(row.id),
            workspaces=await self._repos.settings.count_choosing(row.id),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    def _options(
        self, providers: Mapping[uuid.UUID, StoredProvider], allowed_localities: frozenset[str] | None
    ) -> list[MemoryProviderOptionPublic]:
        return [_builtin_option()] + [
            _option(provider, allowed_localities)
            for provider in providers.values()
            if provider.enabled and provider.type in self._types
        ]

    async def _organization_public(self, organization_id: uuid.UUID) -> OrganizationMemoryProviderPublic:
        providers = await self._providers()
        row = await self._repos.organizations.of_organization(organization_id)
        choice = organization_choice(row)
        default = deployment_default(providers)
        return OrganizationMemoryProviderPublic(
            organization_id=organization_id,
            mode=choice.mode,
            provider_id=choice.provider_id,
            workspaces_choose_provider=choice.workspaces_choose,
            allowed_localities=sorted(choice.allowed_localities) if choice.allowed_localities is not None else None,  # type: ignore[arg-type]
            deployment_default=(
                _option(default, choice.allowed_localities) if default is not None else _builtin_option()
            ),
            options=self._options(providers, choice.allowed_localities),
            effective=_effective_public(resolve_organization_provider(providers, choice, self._types)),
        )

    async def _workspace_public(
        self, organization_id: uuid.UUID, workspace_id: uuid.UUID
    ) -> WorkspaceMemoryProviderPublic:
        providers = await self._providers()
        organization = organization_choice(await self._repos.organizations.of_organization(organization_id))
        row = await self._repos.settings.of_workspace(workspace_id)
        choice = workspace_choice(row)
        effective = resolve_workspace_provider(providers, organization, choice, self._types)
        provider_type = self._types.get(effective.type) if effective.type is not None else None
        settings = backend_settings(effective, provider_type, choice)
        return WorkspaceMemoryProviderPublic(
            workspace_id=workspace_id,
            mode=choice.mode,
            provider_id=choice.provider_id,
            may_choose=organization.workspaces_choose,
            pinned=choice.pinned,
            organization_provider=_effective_public(
                resolve_organization_provider(providers, organization, self._types)
            ),
            options=self._options(providers, organization.allowed_localities),
            effective=_effective_public(effective),
            settings=settings,
            settings_fields=(
                [_field_public(setting) for setting in provider_type.settings]
                if provider_type is not None and effective.kind == "external"
                else []
            ),
            supported_switches=supported_switches(effective),
        )

    def _require_choosable(
        self,
        providers: Mapping[uuid.UUID, StoredProvider],
        provider_id: uuid.UUID,
        allowed_localities: frozenset[str] | None,
    ) -> StoredProvider:
        provider = providers.get(provider_id)
        if provider is None:
            raise InvalidMemoryProviderError("No memory provider with that id.")
        if not provider.enabled:
            raise InvalidMemoryProviderError(f"{provider.name} is switched off.")
        if provider.type not in self._types:
            raise InvalidMemoryProviderError(f"This build cannot reach {provider.name}.")
        if not locality_allowed(provider, allowed_localities):
            raise InvalidMemoryProviderError(
                f"{provider.name} keeps memory {provider.routing_locality}, which the organization does not allow."
            )
        return provider

    def _type_or_fail(self, name: str) -> MemoryProviderType:
        provider_type = self._types.get(name)
        if provider_type is None:
            installed = ", ".join(t.type for t in self._types.all()) or "none"
            raise InvalidMemoryProviderError(f"No memory provider type {name!r} in this build. Installed: {installed}.")
        return provider_type

    async def _check_address(self, provider_type: MemoryProviderType, api_base: str | None, *, has_key: bool) -> None:
        if provider_type.requires_api_base and api_base is None:
            raise InvalidMemoryProviderError(f"{provider_type.label} needs an address.")
        if provider_type.requires_api_key and not has_key:
            raise InvalidMemoryProviderError(f"{provider_type.label} needs a key.")
        if api_base is None:
            return
        parts = urlsplit(api_base)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise InvalidMemoryProviderError("The address must be an http(s) URL.")
        try:
            await validate_provider_api_base(api_base)
        except UnsafeURLError as exc:
            raise InvalidMemoryProviderError(str(exc)) from None

    async def _probe(
        self, provider_type: MemoryProviderType, config: ExternalProviderConfig
    ) -> tuple[frozenset[MemoryCapability], datetime | None, str | None]:
        """What the provider declares, when it answered, and why it did not; its type's defaults where it did not."""
        try:
            capabilities = await asyncio.wait_for(provider_type.probe(config), timeout=PROBE_SECONDS)
        except TimeoutError:
            logger.warning("Memory provider %s did not answer its connection test in time", config.provider_id)
            return provider_type.default_capabilities, None, "The provider did not answer in time."
        except MemoryBackendSetupError as exc:
            return provider_type.default_capabilities, None, str(exc)
        except MemoryBackendError as exc:
            logger.warning("Memory provider %s failed its connection test: %s", config.provider_id, type(exc).__name__)
            return provider_type.default_capabilities, None, "The provider refused the connection test."
        return frozenset(capabilities), self._now(), None

    def _config(
        self,
        row: MemoryProvider,
        *,
        api_base: str | None,
        api_key: str | None,
        options: Mapping[str, Any] | None,
    ) -> ExternalProviderConfig:
        return ExternalProviderConfig(
            provider_id=row.id,
            name=row.name,
            type=row.type,
            api_base=api_base,
            api_key=api_key,
            routing_locality=row.routing_locality,
            capabilities=_capabilities(row.capabilities),
            options=options or {},
        )

    @staticmethod
    def _decrypt_or_none(ciphertext: str | None) -> str | None:
        if ciphertext is None:
            return None
        try:
            return decrypt_secret(ciphertext)
        except (SecretBoxUnavailableError, SecretDecryptionError):
            return None

    @staticmethod
    def _encrypt(api_key: str | None) -> str | None:
        if api_key is None:
            return None
        try:
            return encrypt_secret(api_key)
        except SecretBoxUnavailableError:
            raise SecretBoxUnavailableTenancyError(_STORED) from None
