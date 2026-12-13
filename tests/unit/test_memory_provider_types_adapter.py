"""The provider types this build connects: what a connection test asks, and what building a backend does not."""

import uuid

import httpx
import pytest
from _memory_provider_reference import ReferenceProvider

from gateway.adapters.memory_provider_types_adapter import external_memory_provider_types
from gateway.ports.memory_backend_port import MemoryBackendError, MemoryCapability, MemoryContext
from gateway.services.memory import ExternalProviderConfig, MemoryProviderTypes

pytestmark = pytest.mark.asyncio


class _Served:
    def __init__(self, provider: ReferenceProvider) -> None:
        self.provider = provider
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        return self.provider(request)


def _config(capabilities: frozenset[MemoryCapability] = frozenset()) -> ExternalProviderConfig:
    return ExternalProviderConfig(
        provider_id=uuid.uuid4(),
        name="Reference memory",
        type="otari-protocol",
        api_base="https://memory.example",
        api_key=None,
        routing_locality="private",
        capabilities=capabilities,
    )


def _types(server: _Served) -> MemoryProviderTypes:
    return external_memory_provider_types(lambda: httpx.AsyncClient(transport=httpx.MockTransport(server)))


async def test_the_build_connects_everos_and_the_open_protocol_and_neither_is_named_as_otaris_own() -> None:
    types = external_memory_provider_types()

    assert [provider_type.type for provider_type in types.all()] == ["everos", "otari-protocol"]
    assert "otari" not in types


async def test_a_connection_test_asks_the_provider_what_it_declares() -> None:
    server = _Served(ReferenceProvider(capabilities=("feedback", "search_filters")))
    otari_protocol = _types(server).get("otari-protocol")
    assert otari_protocol is not None

    declared = await otari_protocol.probe(_config())

    assert declared == {MemoryCapability.FEEDBACK, MemoryCapability.SEARCH_FILTERS}
    assert server.paths == ["/v1/capabilities"]


async def test_a_built_backend_takes_the_stored_capabilities_and_asks_nothing_until_it_is_called() -> None:
    server = _Served(ReferenceProvider())
    otari_protocol = _types(server).get("otari-protocol")
    assert otari_protocol is not None

    backend = otari_protocol.build(_config(frozenset({MemoryCapability.MEMBER_SCOPE})), {})

    assert (backend.name, backend.capabilities) == ("otari-protocol", frozenset({MemoryCapability.MEMBER_SCOPE}))
    assert server.paths == []
    await backend.recall(MemoryContext(None, uuid.uuid4(), uuid.uuid4()), "deploy", (), limit=3)
    assert server.paths == ["/v1/recall"]


async def test_a_provider_that_does_not_answer_its_test_fails_it_as_a_backend_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "unavailable", "message": "no"}})

    otari_protocol = external_memory_provider_types(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    ).get("otari-protocol")
    assert otari_protocol is not None

    with pytest.raises(MemoryBackendError):
        await otari_protocol.probe(_config())


async def test_everos_takes_only_the_search_methods_it_knows() -> None:
    everos = external_memory_provider_types().get("everos")
    assert everos is not None

    assert everos.check_settings({"search_method": "vector"}) == {"search_method": "vector"}
    with pytest.raises(ValueError, match="must be one of"):
        everos.check_settings({"search_method": "telepathy"})
