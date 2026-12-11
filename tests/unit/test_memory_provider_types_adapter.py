"""The provider types this build connects: what a connection test asks, and what building a backend does not."""

import dataclasses
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from _memory_mcp_reference import McpReferenceServer
from _memory_provider_reference import ReferenceProvider

from gateway.adapters.memory_provider_types_adapter import external_memory_provider_types
from gateway.ports.memory_backend_port import (
    MemoryBackendError,
    MemoryBackendSetupError,
    MemoryCapability,
    MemoryContext,
    MemoryItemNotFoundError,
    MemoryWrite,
)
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


async def test_the_build_connects_its_types_and_none_is_named_as_otaris_own() -> None:
    types = external_memory_provider_types()

    assert [provider_type.type for provider_type in types.all()] == [
        "everos",
        "langgraph-store",
        "mcp",
        "mem0",
        "otari-protocol",
        "zep",
    ]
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


# -- MCP memory servers -----------------------------------------------------


def _mcp_config(
    capabilities: frozenset[MemoryCapability] = frozenset(),
    options: Mapping[str, Any] | None = None,
    provider_id: uuid.UUID | None = None,
) -> ExternalProviderConfig:
    return ExternalProviderConfig(
        provider_id=provider_id or uuid.uuid4(),
        name="Team memory over MCP",
        type="mcp",
        api_base="https://memory.example/mcp",
        api_key="sk-mcp",
        routing_locality="private",
        capabilities=capabilities,
        options=options or {},
    )


def _mcp_types(server: McpReferenceServer) -> MemoryProviderTypes:
    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return external_memory_provider_types(lambda: client)


def _write(scope: str = "workspace") -> MemoryWrite:
    return MemoryWrite(
        text="The release branch is cut on Thursdays.",
        kind="fact",
        scope=scope,  # type: ignore[arg-type]
        external=False,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
    )


async def test_a_server_with_otaris_memory_tools_connects_with_no_options() -> None:
    server = McpReferenceServer(token="sk-mcp")
    mcp = _mcp_types(server).get("mcp")
    assert mcp is not None

    declared = await mcp.probe(_mcp_config())

    assert declared == {MemoryCapability.MEMBER_SCOPE, MemoryCapability.FEEDBACK, MemoryCapability.SEARCH_FILTERS}
    assert [call[0] for call in server.calls] == ["memory_capabilities"]


async def test_an_mcp_backend_keeps_workspaces_apart_by_the_context_otari_sends() -> None:
    server = McpReferenceServer(token="sk-mcp")
    mcp = _mcp_types(server).get("mcp")
    assert mcp is not None
    backend = mcp.build(_mcp_config(frozenset({MemoryCapability.MEMBER_SCOPE})), {})
    mine = MemoryContext(None, uuid.uuid4(), uuid.uuid4())
    theirs = MemoryContext(None, uuid.uuid4(), uuid.uuid4())

    receipt = await backend.add(mine, _write())
    assert receipt.state == "accepted" and receipt.id is not None

    assert [item.text for item in await backend.search(mine, "release Thursdays", limit=5)] == [
        "The release branch is cut on Thursdays."
    ]
    assert await backend.search(theirs, "release Thursdays", limit=5) == []
    with pytest.raises(MemoryItemNotFoundError):
        await backend.get(theirs, receipt.id)
    assert await backend.forget(mine, receipt.id) == 1
    assert server.calls[0][2]["ai.otari/context"]["workspace_id"] == str(mine.workspace_id)


async def test_an_mcp_backend_is_kept_per_provider_so_its_session_is_opened_once() -> None:
    server = McpReferenceServer(token="sk-mcp")
    mcp = _mcp_types(server).get("mcp")
    assert mcp is not None
    provider_id = uuid.uuid4()
    ctx = MemoryContext(None, uuid.uuid4(), uuid.uuid4())

    first = mcp.build(_mcp_config(provider_id=provider_id), {})
    await first.recall(ctx, "deploy", (), limit=3)
    second = mcp.build(_mcp_config(provider_id=provider_id), {})
    await second.recall(ctx, "deploy", (), limit=3)
    assert second is first
    assert len(server.sessions) == 1

    changed = mcp.build(_mcp_config(frozenset({MemoryCapability.FEEDBACK}), provider_id=provider_id), {})
    assert changed is not first


async def test_a_write_an_mcp_server_takes_as_a_task_is_pending_and_kept_by_no_one_yet() -> None:
    server = McpReferenceServer(task_writes=True)
    mcp = _mcp_types(server).get("mcp")
    assert mcp is not None
    backend = mcp.build(_mcp_config(), {})

    receipt = await backend.add(MemoryContext(None, uuid.uuid4(), uuid.uuid4()), _write())

    assert (receipt.state, receipt.id) == ("pending", None)


async def test_an_mcp_server_without_memory_erase_fails_its_connection_test_saying_so() -> None:
    mcp = _mcp_types(McpReferenceServer(token="sk-mcp", missing=frozenset({"memory_erase"}))).get("mcp")
    assert mcp is not None

    with pytest.raises(MemoryBackendSetupError, match="does not list the tools it needs: memory_erase"):
        await mcp.probe(_mcp_config())


async def test_an_mcp_server_missing_otaris_tools_fails_its_connection_test() -> None:
    def bare(request: httpx.Request) -> httpx.Response:
        parsed = json.loads(request.content)
        if "id" not in parsed:
            return httpx.Response(202)
        result: dict[str, Any] = (
            {"protocolVersion": "2025-11-25", "capabilities": {}}
            if parsed["method"] == "initialize"
            else {"tools": [{"name": "search_memory", "inputSchema": {}}]}
        )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": parsed["id"], "result": result})

    mcp = external_memory_provider_types(lambda: httpx.AsyncClient(transport=httpx.MockTransport(bare))).get("mcp")
    assert mcp is not None

    with pytest.raises(MemoryBackendError):
        await mcp.probe(_mcp_config())


MAPPING: dict[str, Any] = {
    "search": {
        "tool": "search_memory",
        "arguments": {"query": "query", "user_id": "workspace_id"},
        "results": {"items": "results", "text": "memory", "relevance": "score"},
    },
    "add": {"tool": "add_memories", "arguments": {"text": "text", "user_id": "workspace_id"}, "state": "pending"},
    "erase": {"tool": "delete_all_memories", "arguments": {"user_id": "workspace_id"}},
}


async def test_the_mcp_type_checks_its_options_with_the_library_that_reads_them() -> None:
    mcp = external_memory_provider_types().get("mcp")
    assert mcp is not None

    assert mcp.options_of(None) is None
    assert mcp.options_of({"mapping": MAPPING, "auth_header": "X-Api-Key"}) == {
        "mapping": MAPPING,
        "auth_header": "X-Api-Key",
    }
    with pytest.raises(ValueError, match="no option named endpoint"):
        mcp.options_of({"endpoint": "x"})
    with pytest.raises(ValueError, match="search must send workspace_id"):
        mcp.options_of({"mapping": {**MAPPING, "search": {**MAPPING["search"], "arguments": {"query": "query"}}}})
    with pytest.raises(ValueError, match="auth_header"):
        mcp.options_of({"auth_header": "Host"})
    with pytest.raises(ValueError, match="erase"):
        mcp.options_of({"mapping": {key: value for key, value in MAPPING.items() if key != "erase"}})
    secret = {**MAPPING["add"], "arguments": {**MAPPING["add"]["arguments"], "api_key": {"value": "sk-live"}}}
    with pytest.raises(ValueError, match="names a credential") as refused:
        mcp.options_of({"mapping": {**MAPPING, "add": secret}})
    assert "sk-live" not in str(refused.value)


async def test_a_type_without_options_refuses_them() -> None:
    otari_protocol = external_memory_provider_types().get("otari-protocol")
    assert otari_protocol is not None

    assert otari_protocol.options_of({}) is None
    with pytest.raises(ValueError, match="takes no options"):
        otari_protocol.options_of({"mapping": MAPPING})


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
