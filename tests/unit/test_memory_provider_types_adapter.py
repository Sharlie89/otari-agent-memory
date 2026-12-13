"""The provider types this build connects: what a connection test asks, and what building a backend does not."""

import dataclasses
import uuid
from typing import Any

import httpx
import pytest
from _memory_provider_reference import ReferenceProvider

from gateway.adapters.memory_provider_types_adapter import external_memory_provider_types
from gateway.ports.memory_backend_port import MemoryBackendError, MemoryCapability, MemoryContext
from gateway.services.memory import ExternalProviderConfig, MemoryProviderTypes
from gateway.services.web_retrieval_network import RetrievalTargetError, validate_retrieval_target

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


async def test_the_build_connects_the_open_protocol_and_names_no_type_as_otaris_own() -> None:
    types = external_memory_provider_types()

    assert [provider_type.type for provider_type in types.all()] == ["otari-protocol"]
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


async def test_an_organizations_own_provider_is_reached_through_the_public_only_client() -> None:
    shared = _Served(ReferenceProvider())
    public = _Served(ReferenceProvider())
    types = external_memory_provider_types(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(shared)),
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(public)),
    )
    protocol = types.get("otari-protocol")
    assert protocol is not None

    await protocol.probe(_config())
    after_operators = (len(shared.paths), len(public.paths))
    await protocol.probe(dataclasses.replace(_config(), public_only=True))

    assert after_operators[0] > 0
    assert after_operators[1] == 0
    assert len(shared.paths) == after_operators[0]
    assert len(public.paths) > 0


@pytest.mark.parametrize("api_base", ["http://127.0.0.1:9", "http://10.0.0.5", "http://169.254.169.254"])
async def test_the_public_only_client_refuses_a_private_address_on_the_connection_itself(
    api_base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused: list[str] = []

    async def recording(value: str, **kwargs: Any) -> Any:  # noqa: ANN401 - passes the check's own result through
        try:
            return await validate_retrieval_target(value, **kwargs)
        except RetrievalTargetError:
            refused.append(value)
            raise

    # Where the pinned transport looks the check up.
    monkeypatch.setattr("gateway.services.providers._owned_endpoint_network.validate_retrieval_target", recording)
    protocol = external_memory_provider_types().get("otari-protocol")
    assert protocol is not None

    with pytest.raises(MemoryBackendError):
        await protocol.probe(dataclasses.replace(_config(), api_base=api_base, public_only=True))

    assert refused, "the transport refused the address itself rather than dialing it"
