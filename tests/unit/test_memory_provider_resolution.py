"""Which memory provider a workspace runs on, from what the deployment, its organization and it chose.

Resolution is pure, so every case here is a table of stored providers and choices, and what comes out of it:
inheritance at each level, the organization's lock and localities, a provider removed, switched off or of a type
this build lacks, and which switches the provider that comes out takes.
"""

import uuid
from collections.abc import Mapping, Sequence
from typing import cast

import pytest

from gateway.adapters.memory_backend_adapter import OtariMemoryBackend
from gateway.ports.memory_backend_port import MemoryBackend, MemoryBackendError, MemoryCapability, MemoryContext
from gateway.services.memory import (
    EffectiveMemoryProvider,
    ExternalProviderConfig,
    MemoryBackendFactory,
    MemoryProviderType,
    MemoryProviderTypes,
    OrganizationProviderChoice,
    ProviderSettingField,
    SelectedMemoryProvider,
    StoredProvider,
    WorkspaceProviderChoice,
)
from gateway.services.memory._provider_resolution import (
    BUILTIN_CAPABILITIES,
    KnownWorkspace,
    Levels,
    backend_settings,
    moved_organizations,
    moves,
    resolve_organization_provider,
    resolve_workspace_provider,
    supported_switches,
    unsupported_changes,
)
from gateway.services.memory._provider_service import MemoryProviderUnavailableError, masked_api_base

CLOUD_ID = uuid.UUID("00000000-0000-0000-0000-00000000c10d")
LOCAL_ID = uuid.UUID("00000000-0000-0000-0000-0000000010ca")
GONE_ID = uuid.UUID("00000000-0000-0000-0000-000000000901")


class _Backend:
    """Stands in for a provider's backend: what it was built from, and the context each recall was handed."""

    def __init__(self, config: ExternalProviderConfig, settings: Mapping[str, object] | None = None) -> None:
        self.config = config
        self.settings = dict(settings or {})
        self.name = config.type
        self.capabilities = config.capabilities
        self.recalled: list[MemoryContext] = []

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[object]:
        self.recalled.append(ctx)
        return []


async def _probe(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
    return config.capabilities


def _type(name: str = "fake", settings: Sequence[ProviderSettingField] = ()) -> MemoryProviderType:
    return MemoryProviderType(
        type=name,
        label=name.title(),
        build=_Backend,  # type: ignore[arg-type]
        probe=_probe,
        settings=tuple(settings),
    )


TOP_K = ProviderSettingField(name="top_k", label="Results", kind="integer", default=5, minimum=1, maximum=50)
NAMESPACE = ProviderSettingField(name="namespace", label="Namespace", kind="string", default="")
TYPES = MemoryProviderTypes([_type(settings=(TOP_K, NAMESPACE))])


def _provider(
    provider_id: uuid.UUID,
    *,
    locality: str = "cloud",
    enabled: bool = True,
    is_default: bool = False,
    type_: str = "fake",
    capabilities: frozenset[MemoryCapability] = frozenset(),
) -> StoredProvider:
    return StoredProvider(
        id=provider_id,
        name=f"provider-{provider_id.hex[-4:]}",
        type=type_,
        routing_locality=locality,
        enabled=enabled,
        is_default=is_default,
        capabilities=capabilities,
    )


def _providers(*providers: StoredProvider) -> dict[uuid.UUID, StoredProvider]:
    return {provider.id: provider for provider in providers}


def _summary(effective: EffectiveMemoryProvider) -> tuple[str, str, uuid.UUID | None, str | None]:
    return effective.kind, effective.source, effective.provider_id, effective.unavailable


# -- Inheritance --------------------------------------------------------------


def test_with_nothing_chosen_anywhere_every_workspace_runs_on_otaris_own_memory() -> None:
    effective = resolve_workspace_provider({}, OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES)

    assert _summary(effective) == ("builtin", "deployment", None, None)
    assert effective.name == "Otari"
    assert effective.capabilities == frozenset(MemoryCapability)


def test_the_deployment_default_reaches_every_level_that_inherits() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True), _provider(LOCAL_ID, locality="local"))

    effective = resolve_workspace_provider(providers, OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES)

    assert _summary(effective) == ("external", "deployment", CLOUD_ID, None)


def test_an_organization_that_chose_otaris_own_memory_overrides_the_deployment_default() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True))

    effective = resolve_workspace_provider(
        providers, OrganizationProviderChoice(mode="builtin"), WorkspaceProviderChoice(), TYPES
    )

    assert _summary(effective) == ("builtin", "organization", None, None)


def test_an_organization_that_chose_a_provider_hands_it_to_its_workspaces() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True), _provider(LOCAL_ID, locality="local"))
    organization = OrganizationProviderChoice(mode="external", provider_id=LOCAL_ID)

    assert _summary(resolve_organization_provider(providers, organization, TYPES)) == (
        "external",
        "organization",
        LOCAL_ID,
        None,
    )
    assert _summary(resolve_workspace_provider(providers, organization, WorkspaceProviderChoice(), TYPES)) == (
        "external",
        "organization",
        LOCAL_ID,
        None,
    )


def test_a_workspace_chooses_for_itself_where_its_organization_lets_it() -> None:
    providers = _providers(_provider(CLOUD_ID), _provider(LOCAL_ID, locality="local"))
    organization = OrganizationProviderChoice(mode="external", provider_id=CLOUD_ID, workspaces_choose=True)

    own = resolve_workspace_provider(
        providers, organization, WorkspaceProviderChoice(mode="external", provider_id=LOCAL_ID), TYPES
    )
    builtin = resolve_workspace_provider(providers, organization, WorkspaceProviderChoice(mode="builtin"), TYPES)

    assert _summary(own) == ("external", "workspace", LOCAL_ID, None)
    assert _summary(builtin) == ("builtin", "workspace", None, None)


def test_a_workspace_choice_the_organization_no_longer_lets_it_make_is_kept_and_does_nothing() -> None:
    providers = _providers(_provider(CLOUD_ID), _provider(LOCAL_ID, locality="local"))
    organization = OrganizationProviderChoice(mode="external", provider_id=CLOUD_ID, workspaces_choose=False)

    effective = resolve_workspace_provider(
        providers, organization, WorkspaceProviderChoice(mode="external", provider_id=LOCAL_ID), TYPES
    )

    assert _summary(effective) == ("external", "organization", CLOUD_ID, None)
    assert effective.workspace_choice_ignored is True


# -- A provider that cannot serve --------------------------------------------------


def test_a_provider_outside_the_organizations_localities_leaves_memory_unavailable_rather_than_moving_it() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True))
    organization = OrganizationProviderChoice(allowed_localities=frozenset({"local", "private"}))

    effective = resolve_workspace_provider(providers, organization, WorkspaceProviderChoice(), TYPES)

    assert _summary(effective) == ("external", "deployment", CLOUD_ID, "locality_not_allowed")
    assert effective.available is False


def test_a_workspace_cannot_reach_past_its_organizations_localities_by_choosing() -> None:
    providers = _providers(_provider(CLOUD_ID), _provider(LOCAL_ID, locality="local"))
    organization = OrganizationProviderChoice(workspaces_choose=True, allowed_localities=frozenset({"local"}))

    effective = resolve_workspace_provider(
        providers, organization, WorkspaceProviderChoice(mode="external", provider_id=CLOUD_ID), TYPES
    )

    assert effective.unavailable == "locality_not_allowed"


def test_otaris_own_memory_is_never_held_to_a_locality() -> None:
    organization = OrganizationProviderChoice(mode="builtin", allowed_localities=frozenset({"local"}))

    assert resolve_workspace_provider({}, organization, WorkspaceProviderChoice(), TYPES).available is True


@pytest.mark.parametrize(
    ("providers", "reason"),
    [
        (_providers(_provider(CLOUD_ID, enabled=False)), "provider_disabled"),
        (_providers(_provider(CLOUD_ID, type_="not-installed")), "type_not_installed"),
        ({}, "provider_removed"),
    ],
)
def test_a_selected_provider_that_cannot_serve_says_why_and_nothing_falls_back(
    providers: dict[uuid.UUID, StoredProvider], reason: str
) -> None:
    organization = OrganizationProviderChoice(mode="external", provider_id=CLOUD_ID)

    effective = resolve_workspace_provider(providers, organization, WorkspaceProviderChoice(), TYPES)

    assert _summary(effective) == ("external", "organization", CLOUD_ID, reason)


def test_a_switched_off_default_leaves_every_inheriting_workspace_without_memory() -> None:
    providers = _providers(_provider(CLOUD_ID, enabled=False, is_default=True))

    effective = resolve_workspace_provider(providers, OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES)

    assert _summary(effective) == ("external", "deployment", CLOUD_ID, "provider_disabled")


# -- Capability gating ------------------------------------------------------------


def test_otaris_own_memory_takes_every_switch() -> None:
    builtin = resolve_workspace_provider({}, OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES)

    assert all(supported_switches(builtin).values())


def test_another_provider_takes_none_of_the_switches_that_tune_otaris_own_memory_whatever_it_declares() -> None:
    every_capability = _provider(CLOUD_ID, is_default=True, capabilities=frozenset(MemoryCapability))
    effective = resolve_workspace_provider(
        _providers(every_capability), OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES
    )

    switches = supported_switches(effective)

    assert set(switches) == {
        "retention_days",
        "recall_min_similarity",
        "recall_rerank",
        "recall_min_relevance",
        "recall_rerank_skip_similarity",
    }
    assert not any(switches.values())


def test_only_a_change_to_a_switch_the_provider_does_not_take_is_refused_and_tombstone_days_never_is() -> None:
    effective = resolve_workspace_provider(
        _providers(_provider(CLOUD_ID, is_default=True)), OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES
    )
    before = {"tombstone_days": 90, "recall_min_similarity": 0.65, "retention_days": None}

    assert unsupported_changes(effective, before, dict(before)) == []
    assert unsupported_changes(effective, before, {**before, "recall_min_similarity": 0.7, "tombstone_days": 30}) == [
        "recall_min_similarity"
    ]


def test_a_providers_backend_gets_its_own_settings_with_defaults() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True))
    workspace = WorkspaceProviderChoice(settings={str(CLOUD_ID): {"top_k": 12}, str(LOCAL_ID): {"top_k": 3}})
    effective = resolve_workspace_provider(providers, OrganizationProviderChoice(), workspace, TYPES)

    assert backend_settings(effective, TYPES.get("fake"), workspace) == {"top_k": 12, "namespace": ""}


def test_otaris_own_memory_gets_no_backend_settings() -> None:
    effective = resolve_workspace_provider({}, OrganizationProviderChoice(), WorkspaceProviderChoice(), TYPES)

    assert backend_settings(effective, None, WorkspaceProviderChoice()) == {}


# -- Pins and moves ---------------------------------------------------------------------

ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
WS_INHERITS = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
WS_PINNED = uuid.UUID("00000000-0000-0000-0000-0000000000b2")


def test_a_pinned_workspace_keeps_its_provider_though_its_organization_lets_no_workspace_choose() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True))
    pinned = WorkspaceProviderChoice(mode="builtin", pinned=True)

    effective = resolve_workspace_provider(providers, OrganizationProviderChoice(), pinned, TYPES)

    assert _summary(effective) == ("builtin", "workspace", None, None)
    assert effective.workspace_choice_ignored is False


def _levels(providers: dict[uuid.UUID, StoredProvider], organization: OrganizationProviderChoice) -> Levels:
    return Levels(
        providers=providers,
        organizations={ORG_ID: organization},
        workspaces=(
            KnownWorkspace(WS_INHERITS, ORG_ID, WorkspaceProviderChoice()),
            KnownWorkspace(WS_PINNED, ORG_ID, WorkspaceProviderChoice(mode="builtin", pinned=True)),
        ),
    )


def test_a_new_deployment_default_moves_the_inheriting_workspaces_and_not_the_pinned_ones() -> None:
    before = _levels(_providers(_provider(CLOUD_ID)), OrganizationProviderChoice())
    after = _levels(_providers(_provider(CLOUD_ID, is_default=True)), OrganizationProviderChoice())

    [move] = moves(before, after, TYPES)

    assert move.workspace_id == WS_INHERITS
    assert (move.before.kind, move.after.backend, move.changes_backend) == ("builtin", CLOUD_ID, True)
    assert moved_organizations(before, after, [ORG_ID], TYPES) == {ORG_ID}


def test_an_organization_that_chose_its_own_provider_is_not_moved_by_the_default() -> None:
    organization = OrganizationProviderChoice(mode="builtin")
    before = _levels(_providers(_provider(CLOUD_ID)), organization)
    after = _levels(_providers(_provider(CLOUD_ID, is_default=True)), organization)

    assert moves(before, after, TYPES) == []
    assert moved_organizations(before, after, [ORG_ID], TYPES) == set()


def test_a_change_that_stops_memory_without_moving_it_is_reported_as_a_stop() -> None:
    providers = _providers(_provider(CLOUD_ID, is_default=True))
    before = _levels(providers, OrganizationProviderChoice())
    after = _levels(providers, OrganizationProviderChoice(allowed_localities=frozenset({"local"})))

    [move] = moves(before, after, TYPES)

    assert (move.changes_backend, move.after.unavailable) == (False, "locality_not_allowed")


# -- Provider types ------------------------------------------------------------------


@pytest.mark.parametrize("name", ["otari", "builtin", "Bad Name", ""])
def test_a_type_cannot_take_a_reserved_or_malformed_name(name: str) -> None:
    with pytest.raises(ValueError, match="cannot name"):
        MemoryProviderTypes([_type(name)])


def test_a_type_cannot_be_registered_twice() -> None:
    types = MemoryProviderTypes([_type()])

    with pytest.raises(ValueError, match="registered already"):
        types.register(_type())


@pytest.mark.parametrize(
    ("values", "problem"),
    [
        ({"top_k": 0}, "between"),
        ({"top_k": 2.5}, "whole number"),
        ({"top_k": True}, "a number"),
        ({"namespace": 3}, "text"),
        ({"unknown": 1}, "no setting named unknown"),
    ],
)
def test_a_workspace_setting_is_checked_against_the_type(values: dict[str, object], problem: str) -> None:
    provider_type = TYPES.get("fake")
    assert provider_type is not None

    with pytest.raises(ValueError, match=problem):
        provider_type.check_settings(values)


def test_a_stored_setting_the_type_no_longer_accepts_falls_back_to_its_default() -> None:
    provider_type = TYPES.get("fake")
    assert provider_type is not None

    assert provider_type.settings_with_defaults({"top_k": 999, "namespace": "team"}) == {
        "top_k": 5,
        "namespace": "team",
    }


# -- Building a backend --------------------------------------------------------------


def _config() -> ExternalProviderConfig:
    return ExternalProviderConfig(
        provider_id=CLOUD_ID,
        name="cloud",
        type="fake",
        api_base="https://memory.example",
        api_key="secret-key",
        routing_locality="cloud",
        capabilities=frozenset(),
    )


def _unbuildable_builtin() -> MemoryBackend:
    raise AssertionError("Otari's own memory was built for a stored provider")


@pytest.mark.asyncio
async def test_the_factory_builds_a_stored_provider_through_its_type_and_hands_every_call_its_settings() -> None:
    built: list[_Backend] = []

    def build(config: ExternalProviderConfig, settings: Mapping[str, object]) -> MemoryBackend:
        built.append(_Backend(config, settings))
        return built[-1]  # type: ignore[return-value]

    types = MemoryProviderTypes([MemoryProviderType(type="fake", label="Fake", build=build, probe=_probe)])
    effective = EffectiveMemoryProvider(kind="external", source="organization", provider_id=CLOUD_ID)
    selected = SelectedMemoryProvider(effective, _config(), {"top_k": 12})

    backend = MemoryBackendFactory(types).build(selected, _unbuildable_builtin)
    await backend.recall(MemoryContext(None, uuid.uuid4(), uuid.uuid4()), "deploy", (), limit=3)

    [inner] = built
    assert (inner.config.api_key, inner.settings, backend.name) == ("secret-key", {"top_k": 12}, "fake")
    assert dict(inner.recalled[0].settings) == {"top_k": 12}


def test_the_factory_refuses_a_selection_that_cannot_serve_with_its_reason() -> None:
    effective = EffectiveMemoryProvider(
        kind="external", source="organization", provider_id=CLOUD_ID, unavailable="provider_disabled"
    )

    with pytest.raises(MemoryProviderUnavailableError, match="provider_disabled") as refused:
        MemoryBackendFactory(TYPES).build(SelectedMemoryProvider(effective), _unbuildable_builtin)

    assert isinstance(refused.value, MemoryBackendError) and refused.value.reason == "provider_disabled"


def test_the_factory_refuses_a_backend_that_presents_itself_as_otaris_own_memory() -> None:
    def build(config: ExternalProviderConfig, settings: Mapping[str, object]) -> MemoryBackend:
        backend = _Backend(config)
        backend.name = "otari"
        return backend  # type: ignore[return-value]

    types = MemoryProviderTypes([MemoryProviderType(type="fake", label="Fake", build=build, probe=_probe)])
    effective = EffectiveMemoryProvider(kind="external", source="organization", provider_id=CLOUD_ID)

    with pytest.raises(MemoryProviderUnavailableError, match="reserved_name"):
        MemoryBackendFactory(types).build(SelectedMemoryProvider(effective, _config()), _unbuildable_builtin)


def test_the_factory_builds_otaris_own_memory_with_the_builtin_builder() -> None:
    own = cast(MemoryBackend, _Backend(_config()))
    selected = SelectedMemoryProvider(EffectiveMemoryProvider(kind="builtin", source="deployment"))

    assert MemoryBackendFactory(TYPES).build(selected, lambda: own) is own


def test_otaris_own_memory_is_resolved_with_what_its_backend_declares() -> None:
    assert BUILTIN_CAPABILITIES == OtariMemoryBackend(None).capabilities  # type: ignore[arg-type]


def test_a_decrypted_key_is_never_in_a_configs_repr() -> None:
    assert "secret-key" not in repr(_config())


@pytest.mark.parametrize(
    ("api_base", "shown"),
    [
        ("https://user:pw@memory.example:8443/v1?token=abc#x", "https://memory.example:8443/v1"),
        ("http://10.0.0.5/memory", "http://10.0.0.5/memory"),
        ("not a url", None),
        (None, None),
    ],
)
def test_an_address_is_shown_without_anything_a_credential_could_ride_in(
    api_base: str | None, shown: str | None
) -> None:
    assert masked_api_base(api_base) == shown
