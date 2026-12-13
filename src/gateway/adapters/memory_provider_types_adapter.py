"""The memory provider types this build connects, through ``any_memory``: ``otari-protocol`` today.

Each builds its backend with :func:`build_external_memory_backend`, from a stored provider and the workspace's
settings for it, taking the capabilities the provider declared when it was last asked as given, so building one
makes no call. Its probe is the provider's own capability discovery, asked fresh on every connection test.

Every backend sends through one ``httpx.AsyncClient`` the process shares, which never follows a redirect (the
library sends nothing that way) and is never closed by a backend. An organization's own provider
(``ExternalProviderConfig.public_only``) sends through a second one whose transport resolves each request's host
itself, refuses it unless every address is public, and dials the address it checked, so a name re-pointed after it
was saved reaches nothing private.
"""

from collections.abc import Awaitable, Callable, Mapping

import httpx

from gateway.adapters.external_memory_adapter import build_external_memory_backend
from gateway.ports.memory_backend_port import MemoryBackend, MemoryBackendError, MemoryCapability
from gateway.services.memory import (
    ExternalProviderConfig,
    MemoryProviderType,
    MemoryProviderTypes,
)
from gateway.services.providers import OwnedEndpointTransport
from gateway.services.web_retrieval_network import NoCookieJar

# The settings each type's constructor takes, of those a workspace sets; the rest travel in MemoryContext.settings.
_CONSTRUCTOR_SETTINGS: Mapping[str, frozenset[str]] = {}

ClientFactory = Callable[[], httpx.AsyncClient]


def _shared_client(*, public_only: bool = False) -> ClientFactory:
    """One client for the memory provider calls this process makes, opened on first use.

    ``public_only`` is the one an organization's own providers send through: pinned to public addresses, and
    keeping no cookie, since one client serves every organization's.
    """
    client: httpx.AsyncClient | None = None

    def get() -> httpx.AsyncClient:
        nonlocal client
        if client is None or client.is_closed:
            client = (
                httpx.AsyncClient(transport=OwnedEndpointTransport(), follow_redirects=False, cookies=NoCookieJar())
                if public_only
                else httpx.AsyncClient(follow_redirects=False)
            )
        return client

    return get


# The client a provider's calls go through, chosen by its config.
ClientFor = Callable[[ExternalProviderConfig], httpx.AsyncClient]


def _client_for(shared: ClientFactory, public_only: ClientFactory) -> ClientFor:
    """``public_only`` for an organization's own provider, ``shared`` for the deployment's."""

    def of(config: ExternalProviderConfig) -> httpx.AsyncClient:
        return public_only() if config.public_only else shared()

    return of


def _builder(
    provider_type: str, client_for: ClientFor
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
                client=client_for(config),
            )
        except ValueError as exc:
            raise MemoryBackendError(f"The {provider_type} memory provider could not be built") from exc

    return build


def _prober(
    provider_type: str, client_for: ClientFor
) -> Callable[[ExternalProviderConfig], Awaitable[frozenset[MemoryCapability]]]:
    async def probe(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
        if config.api_base is None:
            raise MemoryBackendError(f"The {provider_type} memory provider has no address")
        try:
            backend = build_external_memory_backend(
                provider_type, config.api_base, config.api_key, {}, client=client_for(config)
            )
        except ValueError as exc:
            raise MemoryBackendError(f"The {provider_type} memory provider could not be built") from exc
        try:
            return await backend.probe()
        finally:
            await backend.aclose()

    return probe


def external_memory_provider_types(
    client: ClientFactory | None = None, public_client: ClientFactory | None = None
) -> MemoryProviderTypes:
    """The registry of the provider types this build connects.

    A provider sends through ``client``, or an organization's own through ``public_client``; each is one the
    process shares by default.
    """
    shared = _client_for(client or _shared_client(), public_client or _shared_client(public_only=True))
    return MemoryProviderTypes(
        [
            MemoryProviderType(
                type="otari-protocol",
                label="Otari memory protocol",
                description="Any service that implements the open memory provider protocol.",
                build=_builder("otari-protocol", shared),
                probe=_prober("otari-protocol", shared),
            ),
        ]
    )
