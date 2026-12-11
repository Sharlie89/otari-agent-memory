"""The memory provider types this build connects through ``any_memory``: everos, langgraph-store, mcp, mem0,
otari-protocol, zep.

Each builds its backend with :func:`build_external_memory_backend`, from a stored provider and the workspace's
settings for it, taking the capabilities the provider declared when it was last asked as given, so building one
makes no call. Its probe is the provider's own capability discovery, asked fresh on every connection test.

Every backend sends through one ``httpx.AsyncClient`` the process shares, which never follows a redirect (the
library sends nothing that way) and is never closed by a backend. An organization's own provider
(``ExternalProviderConfig.public_only``) sends through a second one whose transport resolves each request's host
itself, refuses it unless every address is public, and dials the address it checked, so a name re-pointed after it
was saved reaches nothing private.

An ``mcp`` provider holds an MCP session, which costs two messages to open, so its backend is kept per stored
provider while nothing it was built from changes, and every call through it reuses the session. The session is the
connection's, opened with the operator's credential; who each call is for travels in the call.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from any_memory import AnyMemory, AnyMemoryError
from gateway.adapters.external_memory_adapter import build_external_memory_backend
from gateway.ports.memory_backend_port import MemoryBackend, MemoryBackendError, MemoryCapability
from gateway.services.memory import (
    ExternalProviderConfig,
    MemoryProviderType,
    MemoryProviderTypes,
    ProviderSettingField,
)
from gateway.services.providers import OwnedEndpointTransport
from gateway.services.web_retrieval_network import NoCookieJar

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
# The options an operator sets on an mcp provider, each handed to the library's constructor under its name.
_MCP_OPTIONS = frozenset({"mapping", "auth_header"})
# Any address passes the library's own checks; it only builds the provider to check the options, and calls nothing.
_CHECK_ADDRESS = "https://options.check.invalid/mcp"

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


def _check_mcp_options(values: Mapping[str, Any]) -> dict[str, Any]:
    """An mcp provider's options, as the library that reads them checks them.

    Raises:
        ValueError: an option the type does not take, or a mapping or header the library refuses, said in words
            that carry no value but the paths and names the operator wrote.
    """
    unknown = sorted(set(values) - _MCP_OPTIONS)
    if unknown:
        raise ValueError(f"An MCP memory server takes no option named {', '.join(unknown)}.")
    try:
        # A key stands in for the stored one, which an auth_header needs and which is never checked here.
        AnyMemory.create("mcp", api_base=_CHECK_ADDRESS, api_key="check", **values)
    except AnyMemoryError as exc:
        raise ValueError(str(exc)) from None
    return dict(values)


def _fingerprint(config: ExternalProviderConfig, settings: Mapping[str, Any]) -> str:
    """What a backend was built from, the key hashed, so a change to any of it builds a new one."""
    material = {
        "api_base": config.api_base,
        "api_key": hashlib.sha256((config.api_key or "").encode()).hexdigest(),
        "settings": settings,
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()


def _builder(
    provider_type: str, client_for: ClientFor
) -> Callable[[ExternalProviderConfig, Mapping[str, object]], MemoryBackend]:
    own = _CONSTRUCTOR_SETTINGS.get(provider_type, frozenset())
    # The backend built for each stored provider, kept while what it was built from holds: only an mcp one's.
    kept: dict[object, tuple[str, httpx.AsyncClient, MemoryBackend]] = {}

    def build(config: ExternalProviderConfig, settings: Mapping[str, object]) -> MemoryBackend:
        if config.api_base is None:
            raise MemoryBackendError(f"The {provider_type} memory provider has no address")
        built_from = {
            "capabilities": sorted(capability.value for capability in config.capabilities),
            **{name: value for name, value in settings.items() if name in own},
            **dict(config.options),
        }
        shared = client_for(config)
        fingerprint = _fingerprint(config, built_from)
        if provider_type == "mcp":
            found = kept.get(config.provider_id)
            if found is not None and found[0] == fingerprint and found[1] is shared:
                return found[2]
        try:
            backend = build_external_memory_backend(
                provider_type, config.api_base, config.api_key, built_from, client=shared
            )
        except ValueError as exc:
            raise MemoryBackendError(f"The {provider_type} memory provider could not be built") from exc
        if provider_type == "mcp":
            kept[config.provider_id] = (fingerprint, shared, backend)
        return backend

    return build


def _prober(
    provider_type: str, client_for: ClientFor
) -> Callable[[ExternalProviderConfig], Awaitable[frozenset[MemoryCapability]]]:
    async def probe(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
        if config.api_base is None:
            raise MemoryBackendError(f"The {provider_type} memory provider has no address")
        try:
            backend = build_external_memory_backend(
                provider_type, config.api_base, config.api_key, dict(config.options), client=client_for(config)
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
            MemoryProviderType(
                type="everos",
                label="EverOS",
                description="EverOS, through its REST API. It keeps members' memories and the workspace's apart.",
                build=_builder("everos", shared),
                probe=_prober("everos", shared),
                default_capabilities=frozenset({MemoryCapability.MEMBER_SCOPE}),
                settings=(_EVEROS_SEARCH,),
            ),
            MemoryProviderType(
                type="mem0",
                label="Mem0",
                description="The Mem0 Platform, through its REST API, with an API key. It keeps members' memories "
                "and the workspace's apart, and takes confirms and flags as feedback.",
                build=_builder("mem0", shared),
                probe=_prober("mem0", shared),
                default_capabilities=frozenset({MemoryCapability.MEMBER_SCOPE, MemoryCapability.FEEDBACK}),
            ),
            MemoryProviderType(
                type="zep",
                label="Zep",
                description="Zep Cloud, through its v4 REST API, with an API key. It keeps members' memories and the "
                "workspace's apart, and leaves out the facts it marked as no longer true.",
                build=_builder("zep", shared),
                probe=_prober("zep", shared),
                default_capabilities=frozenset({MemoryCapability.MEMBER_SCOPE}),
            ),
            MemoryProviderType(
                type="langgraph-store",
                label="LangGraph store",
                description="The long-term memory store of a LangSmith Deployment or a self-hosted LangGraph Agent "
                "Server, with a LangSmith API key where it asks for one. It keeps what Otari writes as written, "
                "members' memories apart from the workspace's.",
                build=_builder("langgraph-store", shared),
                probe=_prober("langgraph-store", shared),
                default_capabilities=frozenset({MemoryCapability.MEMBER_SCOPE}),
            ),
            MemoryProviderType(
                type="mcp",
                label="MCP memory server",
                description="A memory server over MCP: one that offers Otari's memory tools, or any other whose "
                "tools the options map.",
                build=_builder("mcp", shared),
                probe=_prober("mcp", shared),
                check_options=_check_mcp_options,
            ),
        ]
    )
