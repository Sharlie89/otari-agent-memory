"""The memory provider types this build connects: ``everos`` and ``otari-protocol``, through ``any_memory``.

Each builds its backend with :func:`build_external_memory_backend`, from a stored provider and the workspace's
settings for it, taking the capabilities the provider declared when it was last asked as given, so building one
makes no call. Its probe is the provider's own capability discovery, asked fresh on every connection test.

Every backend sends through one ``httpx.AsyncClient`` the process shares, which never follows a redirect (the
library sends nothing that way) and is never closed by a backend.
"""

from collections.abc import Awaitable, Callable, Mapping

import httpx

from gateway.adapters.external_memory_adapter import build_external_memory_backend
from gateway.ports.memory_backend_port import MemoryBackend, MemoryBackendError, MemoryCapability
from gateway.services.memory import (
    ExternalProviderConfig,
    MemoryProviderType,
    MemoryProviderTypes,
    ProviderSettingField,
)

# What a workspace may set for EverOS: how it searches, one of the methods its API takes.
_EVEROS_SEARCH = ProviderSettingField(
    name="search_method",
    label="Search method",
    kind="string",
    default="hybrid",
    description="How EverOS searches.",
    choices=("keyword", "vector", "hybrid", "agentic", "llm_multiround"),
)
# The settings each type's constructor takes, of those a workspace sets; the rest travel in MemoryContext.settings.
_CONSTRUCTOR_SETTINGS: Mapping[str, frozenset[str]] = {"everos": frozenset({"search_method"})}

ClientFactory = Callable[[], httpx.AsyncClient]


def _shared_client() -> ClientFactory:
    """One client for every memory provider call this process makes, opened on first use."""
    client: httpx.AsyncClient | None = None

    def get() -> httpx.AsyncClient:
        nonlocal client
        if client is None or client.is_closed:
            client = httpx.AsyncClient(follow_redirects=False)
        return client

    return get


def _builder(
    provider_type: str, client: ClientFactory
) -> Callable[[ExternalProviderConfig, Mapping[str, object]], MemoryBackend]:
    own = _CONSTRUCTOR_SETTINGS.get(provider_type, frozenset())

    def build(config: ExternalProviderConfig, settings: Mapping[str, object]) -> MemoryBackend:
        if config.api_base is None:
            raise MemoryBackendError(f"The {provider_type} memory provider has no address")
        try:
            return build_external_memory_backend(
                provider_type,
                config.api_base,
                config.api_key,
                {
                    "capabilities": sorted(capability.value for capability in config.capabilities),
                    **{name: value for name, value in settings.items() if name in own},
                },
                client=client(),
            )
        except ValueError as exc:
            raise MemoryBackendError(f"The {provider_type} memory provider could not be built") from exc

    return build


def _prober(
    provider_type: str, client: ClientFactory
) -> Callable[[ExternalProviderConfig], Awaitable[frozenset[MemoryCapability]]]:
    async def probe(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
        if config.api_base is None:
            raise MemoryBackendError(f"The {provider_type} memory provider has no address")
        try:
            backend = build_external_memory_backend(provider_type, config.api_base, config.api_key, {}, client=client())
        except ValueError as exc:
            raise MemoryBackendError(f"The {provider_type} memory provider could not be built") from exc
        try:
            return await backend.probe()
        finally:
            await backend.aclose()

    return probe


def external_memory_provider_types(client: ClientFactory | None = None) -> MemoryProviderTypes:
    """The registry of the provider types this build connects, sending through ``client`` (one shared by default)."""
    shared = client or _shared_client()
    return MemoryProviderTypes(
        [
            MemoryProviderType(
                type="otari-protocol",
                label="Otari memory protocol",
                description="Any service that implements the open memory provider protocol.",
                build=_builder("otari-protocol", shared),
                probe=_prober("otari-protocol", shared),
            ),
            MemoryProviderType(
                type="everos",
                label="EverOS",
                description="EverOS, through its REST API. It keeps members' memories and the workspace's apart.",
                build=_builder("everos", shared),
                probe=_prober("everos", shared),
                default_capabilities=frozenset({MemoryCapability.MEMBER_SCOPE}),
                settings=(_EVEROS_SEARCH,),
            ),
        ]
    )
