"""The mcp provider against a fake MCP server: the session, Otari's tool convention and a configured mapping."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from any_memory import (
    AnyMemory,
    Capability,
    CapabilityNotSupportedError,
    Context,
    InvalidSettingError,
    ItemNotFoundError,
    McpMapping,
    MissingSettingError,
    MissingToolError,
    ProviderError,
    SearchFilters,
    Write,
)

ENDPOINT = "https://memory.example.com/mcp"
CTX = Context(workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1", shares=True)
WRITE = Write(
    text="We deploy on Thursdays.",
    kind="fact",
    scope="workspace",
    external=False,
    observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
    idempotency_key="5f0c1d1e-0000-4000-8000-000000000001",
)

Tool = Callable[[dict[str, Any], dict[str, Any]], Any]


def _schema(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


# Otari's own memory tools, as its MCP endpoint lists them, reduced to what the provider reads.
CONVENTION_SCHEMAS: dict[str, dict[str, Any]] = {
    "memory_search": _schema(query={"type": "string"}, limit={}, kind={}, since={}, until={}),
    "memory_get": _schema(id={"type": "string"}),
    "memory_propose": _schema(text={}, kind={}, scope={"enum": ["workspace", "member"]}, from_external_source={}),
    "memory_confirm": _schema(id={}),
    "memory_flag": _schema(id={}, reason={}),
    "memory_forget": _schema(id={}),
    "memory_erase": _schema(),
}

ENTRY = {
    "id": "e-1",
    "text": "We deploy on Thursdays.",
    "kind": "decision",
    "scope": "workspace",
    "trust": "agent",
    "confidence": 0.7,
    "version": 2,
    "created_at": "2026-11-27T09:30:00Z",
    "observed_on": "2026-11-27",
    "relevance": 0.9,
}


class ToolError(Exception):
    """Raised by a fake tool to answer an error result, with ``code`` as its structured ``error.code``."""

    def __init__(self, code: str | None = None) -> None:
        self.code = code


class FakeServer:
    """A Streamable HTTP MCP server whose tools are functions of their arguments and ``_meta``."""

    def __init__(
        self,
        tools: dict[str, Tool],
        *,
        schemas: dict[str, dict[str, Any]] | None = None,
        sse: bool = False,
        session: str | None = "session-1",
        version: str = "2025-11-25",
        task_tools: frozenset[str] = frozenset(),
    ) -> None:
        self.tools = tools
        self.schemas = schemas or {}
        self.sse = sse
        self.session = session
        self.version = version
        self.task_tools = task_tools
        self.requests: list[httpx.Request] = []
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
        self.opened = 0
        self.forget_sessions = False

    def methods(self) -> list[str]:
        return [json.loads(r.content).get("method", r.method) if r.content else r.method for r in self.requests]

    def _answer(self, message: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        if self.sse:
            progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
            body = f"event: message\ndata: {json.dumps(progress)}\n\nevent: message\ndata: {json.dumps(message)}\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream", **(headers or {})})
        return httpx.Response(200, json=message, headers=headers)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        method, params = message["method"], message.get("params", {})
        if "id" not in message:
            return httpx.Response(202)
        reply_id = message["id"]
        if method == "initialize":
            self.opened += 1
            self.forget_sessions = False
            capabilities: dict[str, Any] = {"tools": {}}
            if self.task_tools:
                capabilities["tasks"] = {"requests": {"tools": {"call": {}}}}
            opened = {"protocolVersion": self.version, "capabilities": capabilities, "serverInfo": {"name": "fake"}}
            headers = {"Mcp-Session-Id": self.session} if self.session else None
            return self._answer({"jsonrpc": "2.0", "id": reply_id, "result": opened}, headers)
        if self.session and request.headers.get("Mcp-Session-Id") != self.session:
            return httpx.Response(400)
        if self.forget_sessions:
            return httpx.Response(404)
        if method == "tools/list":
            listed = []
            for name in self.tools:
                tool: dict[str, Any] = {"name": name, "inputSchema": self.schemas.get(name, _schema())}
                if name in self.task_tools:
                    tool["execution"] = {"taskSupport": "optional"}
                listed.append(tool)
            return self._answer({"jsonrpc": "2.0", "id": reply_id, "result": {"tools": listed}})
        if method == "tools/call":
            name = params["name"]
            if name not in self.tools:
                return self._answer({"jsonrpc": "2.0", "id": reply_id, "error": {"code": -32602, "message": "x"}})
            self.calls.append((name, params.get("arguments", {}), params.get("_meta", {}), params.get("task")))
            if params.get("task") is not None:
                task = {"taskId": "t-1", "status": "working", "createdAt": "2026-11-27T09:30:00Z"}
                return self._answer({"jsonrpc": "2.0", "id": reply_id, "result": {"task": task}})
            try:
                payload = self.tools[name](params.get("arguments", {}), params.get("_meta", {}))
            except ToolError as error:
                result: dict[str, Any] = {"content": [{"type": "text", "text": "secret body text"}], "isError": True}
                if error.code:
                    result["structuredContent"] = {"error": {"code": error.code}}
            else:
                result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
            return self._answer({"jsonrpc": "2.0", "id": reply_id, "result": result})
        return self._answer({"jsonrpc": "2.0", "id": reply_id, "error": {"code": -32601, "message": "no"}})


def _convention_tools(**overrides: Tool) -> dict[str, Tool]:
    tools: dict[str, Tool] = {
        "memory_search": lambda a, m: {"results": [ENTRY]},
        "memory_get": lambda a, m: {"entry": ENTRY, "versions": [{**ENTRY, "version": 1}]},
        "memory_propose": lambda a, m: {"proposal_id": "p-1", "state": "accepted", "note": "Kept."},
        "memory_confirm": lambda a, m: {"id": a["id"], "confidence": 0.8, "status": "active"},
        "memory_flag": lambda a, m: {"id": a["id"], "confidence": 0.2, "status": "quarantined"},
        "memory_forget": lambda a, m: {"id": a["id"], "versions_deleted": 2},
        "memory_erase": lambda a, m: {},
    }
    tools.update(overrides)
    return tools


def _provider(server: FakeServer, **kwargs: Any) -> AnyMemory:
    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return AnyMemory.create("mcp", api_base=ENDPOINT, client=client, **kwargs)


def _convention(**kwargs: Any) -> tuple[AnyMemory, FakeServer]:
    server = FakeServer(_convention_tools(), schemas=CONVENTION_SCHEMAS, **kwargs)
    return _provider(server), server


# -- The session ------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_session_opens_once_and_every_later_message_carries_its_id_and_version() -> None:
    memory, server = _convention()
    await memory.search(CTX, "deploy", limit=3)
    await memory.search(CTX, "deploy", limit=3)
    assert server.methods() == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
    opening = json.loads(server.requests[0].content)["params"]
    assert opening["protocolVersion"] == "2025-11-25"
    assert opening["clientInfo"]["name"] == "any-memory"
    for request in server.requests:
        assert str(request.url) == ENDPOINT
        assert request.headers["Accept"] == "application/json, text/event-stream"
    for request in server.requests[1:]:
        assert request.headers["Mcp-Session-Id"] == "session-1"
        assert request.headers["MCP-Protocol-Version"] == "2025-11-25"


@pytest.mark.asyncio
async def test_a_reply_in_an_sse_stream_is_read_past_the_messages_before_it() -> None:
    memory, _ = _convention(sse=True)
    items = await memory.search(CTX, "deploy", limit=3)
    assert [item.id for item in items] == ["e-1"]


@pytest.mark.asyncio
async def test_a_session_the_server_forgot_is_opened_again_once() -> None:
    memory, server = _convention()
    await memory.search(CTX, "deploy", limit=3)
    server.forget_sessions = True
    await memory.search(CTX, "deploy", limit=3)
    assert server.opened == 2


@pytest.mark.asyncio
async def test_a_server_without_sessions_is_sent_no_session_id() -> None:
    memory, server = _convention(session=None)
    await memory.search(CTX, "deploy", limit=3)
    assert all("Mcp-Session-Id" not in request.headers for request in server.requests)


@pytest.mark.asyncio
async def test_a_protocol_version_the_client_does_not_speak_fails() -> None:
    memory, _ = _convention(version="2024-11-05")
    with pytest.raises(ProviderError) as raised:
        await memory.probe()
    assert raised.value.tag == "unsupported_protocol_version"


@pytest.mark.asyncio
async def test_a_json_rpc_error_is_tagged_with_its_code_and_an_http_error_with_its_status() -> None:
    tools = _convention_tools()
    del tools["memory_erase"]
    # The server has no memory_erase, so calling it is a JSON-RPC error.
    with pytest.raises(ProviderError) as raised:
        await _provider(FakeServer(tools)).erase("ws-1")
    assert raised.value.tag == "rpc_-32602"

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401, text="sk-secret")))
    refused = AnyMemory.create("mcp", api_base=ENDPOINT, client=client, api_key="sk-secret")
    with pytest.raises(ProviderError) as raised:
        await refused.probe()
    assert (raised.value.status, raised.value.tag) == (401, "http_401")
    assert "sk-secret" not in str(raised.value)


@pytest.mark.asyncio
async def test_closing_ends_the_session_on_the_server() -> None:
    memory, server = _convention()
    await memory.probe()
    await memory.aclose()
    assert server.requests[-1].method == "DELETE"
    assert server.requests[-1].headers["Mcp-Session-Id"] == "session-1"


# -- Credentials ------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_key_is_a_bearer_credential_or_the_value_of_the_header_the_server_wants() -> None:
    server = FakeServer(_convention_tools(), schemas=CONVENTION_SCHEMAS)
    bearer = _provider(server, api_key="k-1")
    await bearer.probe()
    assert server.requests[-1].headers["Authorization"] == "Bearer k-1"

    custom = _provider(server, api_key="k-2", auth_header="X-Api-Key")
    await custom.probe()
    assert server.requests[-1].headers["X-Api-Key"] == "k-2"
    assert "Authorization" not in server.requests[-1].headers


def test_a_header_needs_a_key_and_may_not_be_one_the_transport_sets() -> None:
    server = FakeServer({})
    with pytest.raises(MissingSettingError):
        _provider(server, auth_header="X-Api-Key")
    with pytest.raises(InvalidSettingError):
        _provider(server, api_key="k", auth_header="Mcp-Session-Id")
    with pytest.raises(InvalidSettingError):
        _provider(server, api_key="k", auth_header="Bad Header")


# -- Otari's convention -----------------------------------------------------


@pytest.mark.asyncio
async def test_otari_s_six_tools_connect_and_their_schemas_say_what_they_support() -> None:
    memory, server = _convention()
    capabilities = await memory.probe()
    assert capabilities == {Capability.FEEDBACK, Capability.SEARCH_FILTERS, Capability.MEMBER_SCOPE}
    assert server.methods() == ["initialize", "notifications/initialized", "tools/list"]


@pytest.mark.asyncio
async def test_a_server_without_feedback_tools_or_filters_declares_neither() -> None:
    tools = _convention_tools()
    del tools["memory_confirm"], tools["memory_flag"]
    server = FakeServer(tools, schemas={"memory_search": _schema(query={}, limit={})})
    assert await _provider(server).probe() == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["memory_forget", "memory_erase"])
async def test_a_server_missing_a_required_tool_fails_its_connection_test_naming_it(tool: str) -> None:
    tools = _convention_tools()
    del tools[tool]
    with pytest.raises(MissingToolError) as raised:
        await _provider(FakeServer(tools, schemas=CONVENTION_SCHEMAS)).probe()
    assert (raised.value.tag, raised.value.tools) == ("missing_tool", (tool,))


@pytest.mark.asyncio
async def test_memory_capabilities_declares_what_the_tools_cannot_show_but_not_what_they_lack() -> None:
    tools = _convention_tools(
        memory_capabilities=lambda a, m: {
            "protocol_version": "1",
            "name": "fake",
            "capabilities": ["history", "tombstones", "search_filters", "future_thing"],
        }
    )
    del tools["memory_confirm"]
    server = FakeServer(tools, schemas={"memory_search": _schema(query={})})
    # search_filters is declared, but memory_search takes no kind, since or until to filter with.
    assert await _provider(server).probe() == {Capability.HISTORY, Capability.TOMBSTONES}


@pytest.mark.asyncio
async def test_search_sends_otari_s_arguments_and_the_context_in_meta_only() -> None:
    memory, server = _convention()
    filters = SearchFilters(kinds=frozenset({"fact", "decision"}), since=datetime(2026, 11, 1, tzinfo=UTC), until=None)
    items = await memory.search(CTX, "deploy", limit=50, filters=filters)
    name, arguments, meta, _ = server.calls[-1]
    assert name == "memory_search"
    assert arguments == {
        "query": "deploy",
        "limit": 10,
        "kind": ["decision", "fact"],
        "since": "2026-11-01T00:00:00+00:00",
    }
    assert meta["ai.otari/context"] == CTX.model_dump(mode="json")
    assert meta["ai.otari/request_id"]
    item = items[0]
    assert (item.id, item.kind, item.trust, item.confidence, item.version, item.relevance) == (
        "e-1",
        "decision",
        "agent",
        0.7,
        2,
        0.9,
    )
    assert item.recorded_at == datetime(2026, 11, 27, 9, 30, tzinfo=UTC)
    assert str(item.observed_on) == "2026-11-27"


@pytest.mark.asyncio
async def test_a_result_of_the_wrong_shape_fails_without_its_text() -> None:
    server = FakeServer(_convention_tools(memory_search=lambda a, m: {"results": [{"text": "no id"}]}))
    with pytest.raises(ProviderError) as raised:
        await _provider(server).search(CTX, "deploy", limit=3)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_recall_searches_with_the_turn_unless_the_server_lists_memory_recall() -> None:
    memory, server = _convention()
    await memory.recall(CTX, "x" * 5000, ["earlier"], limit=4)
    name, arguments, _, _ = server.calls[-1]
    assert name == "memory_search"
    assert arguments == {"query": "x" * 2000, "limit": 4}

    server = FakeServer(_convention_tools(memory_recall=lambda a, m: {"results": [ENTRY]}))
    items = await _provider(server).recall(CTX, "the turn", ["earlier"], limit=20)
    name, arguments, _, _ = server.calls[-1]
    assert name == "memory_recall"
    assert arguments == {"turn": "the turn", "previous_turns": ["earlier"], "limit": 20}
    assert [item.id for item in items] == ["e-1"]


@pytest.mark.asyncio
async def test_get_returns_the_entry_and_its_versions_and_not_found_is_its_own_error() -> None:
    memory, _ = _convention()
    found = await memory.get(CTX, "e-1")
    assert found.item.id == "e-1"
    assert [version.version for version in found.versions] == [1]

    def missing(arguments: dict[str, Any], meta: dict[str, Any]) -> Any:
        raise ToolError("not_found")

    server = FakeServer(_convention_tools(memory_get=missing))
    with pytest.raises(ItemNotFoundError):
        await _provider(server).get(CTX, "e-2")


@pytest.mark.asyncio
async def test_an_error_result_without_a_code_is_a_provider_failure_that_carries_no_text() -> None:
    def broken(arguments: dict[str, Any], meta: dict[str, Any]) -> Any:
        raise ToolError

    server = FakeServer(_convention_tools(memory_search=broken))
    with pytest.raises(ProviderError) as raised:
        await _provider(server).search(CTX, "deploy", limit=3)
    assert raised.value.tag == "tool_error"
    assert "secret body text" not in str(raised.value)

    def refused(arguments: dict[str, Any], meta: dict[str, Any]) -> Any:
        raise ToolError("capability_not_supported")

    server = FakeServer(_convention_tools(memory_search=refused))
    with pytest.raises(CapabilityNotSupportedError):
        await _provider(server).search(CTX, "deploy", limit=3)


@pytest.mark.asyncio
async def test_a_write_sends_what_an_agent_would_and_its_key_and_date_in_meta() -> None:
    memory, server = _convention()
    receipt = await memory.add(CTX, WRITE)
    assert (receipt.state, receipt.id) == ("accepted", "p-1")
    name, arguments, meta, task = server.calls[-1]
    assert name == "memory_propose"
    assert arguments == {
        "text": "We deploy on Thursdays.",
        "kind": "fact",
        "scope": "workspace",
        "from_external_source": False,
    }
    assert meta["ai.otari/idempotency_key"] == WRITE.idempotency_key
    assert meta["ai.otari/observed_at"] == "2026-11-27T09:30:00+00:00"
    assert task is None


@pytest.mark.asyncio
async def test_a_write_the_server_takes_as_a_task_is_pending_at_once() -> None:
    server = FakeServer(_convention_tools(), schemas=CONVENTION_SCHEMAS, task_tools=frozenset({"memory_propose"}))
    receipt = await _provider(server).add(CTX, WRITE)
    assert (receipt.state, receipt.id) == ("pending", None)
    assert server.calls[-1][3] is not None


@pytest.mark.asyncio
async def test_forget_confirm_and_flag_read_otari_s_answers() -> None:
    memory, server = _convention()
    assert await memory.forget(CTX, "e-1") == 2
    assert server.calls[-1][2]["ai.otari/idempotency_key"]
    confirmed = await memory.confirm(CTX, "e-1")
    assert confirmed is not None and (confirmed.confidence, confirmed.status) == (0.8, "active")
    flagged = await memory.flag(CTX, "e-1", "stale")
    assert flagged is not None and flagged.status == "quarantined"
    assert server.calls[-1][1] == {"id": "e-1", "reason": "stale"}


@pytest.mark.asyncio
async def test_erase_calls_memory_erase_with_the_workspace_alone() -> None:
    server = FakeServer(_convention_tools())
    await _provider(server).erase("ws-9")
    name, arguments, meta, _ = server.calls[-1]
    assert (name, arguments) == ("memory_erase", {})
    assert meta["ai.otari/context"] == {"workspace_id": "ws-9"}


# -- A configured mapping ---------------------------------------------------

# The reference "server-memory" knowledge graph's tools, with the workspace kept as each entity's type.
GRAPH_MAPPING: dict[str, Any] = {
    "search": {
        "tool": "search_nodes",
        "arguments": {"query": "query", "workspace": "workspace_id"},
        "results": {"items": "entities", "id": "name", "text": "observations"},
    },
    "add": {
        "tool": "create_entities",
        "arguments": {
            "entities.0.name": "write_id",
            "entities.0.entityType": "workspace_id",
            "entities.0.observations.0": "text",
            "entities.0.source": {"value": "otari"},
        },
        "id": "0.name",
    },
    "get": {
        "tool": "open_nodes",
        "arguments": {"names.0": "item_id", "workspace": "workspace_id"},
        "results": {"items": "entities", "id": "name", "text": "observations"},
    },
    "forget": {"tool": "delete_entities", "arguments": {"entityNames.0": "item_id", "workspace": "workspace_id"}},
    "erase": {"tool": "delete_workspace", "arguments": {"workspace": "workspace_id"}},
    "capabilities": ["tombstones"],
}


def _graph_server(**overrides: Tool) -> FakeServer:
    entity = {"name": "n-1", "entityType": "ws-1", "observations": ["We deploy", "on Thursdays."]}
    tools: dict[str, Tool] = {
        "search_nodes": lambda a, m: {"entities": [entity], "relations": []},
        "create_entities": lambda a, m: a["entities"],
        "open_nodes": lambda a, m: {"entities": [entity]},
        "delete_entities": lambda a, m: "Entities deleted successfully",
        "delete_workspace": lambda a, m: "Deleted",
    }
    tools.update(overrides)
    return FakeServer(tools)


@pytest.mark.asyncio
async def test_a_mapped_server_is_probed_for_its_tools_and_declares_what_the_mapping_says() -> None:
    server = _graph_server()
    assert await _provider(server, mapping=GRAPH_MAPPING).probe() == {Capability.TOMBSTONES}

    del server.tools["delete_entities"], server.tools["delete_workspace"]
    with pytest.raises(MissingToolError) as raised:
        await _provider(server, mapping=GRAPH_MAPPING).probe()
    assert raised.value.tools == ("delete_entities", "delete_workspace")


@pytest.mark.asyncio
async def test_a_mapped_search_sends_the_mapped_arguments_and_reads_the_mapped_fields() -> None:
    server = _graph_server()
    items = await _provider(server, mapping=GRAPH_MAPPING).search(CTX, "deploy", limit=5)
    assert server.calls[-1][:2] == ("search_nodes", {"query": "deploy", "workspace": "ws-1"})
    assert [(item.id, item.text, item.kind, item.scope) for item in items] == [
        ("n-1", "We deploy\non Thursdays.", "fact", "workspace")
    ]


@pytest.mark.asyncio
async def test_a_mapped_write_builds_nested_arguments_and_reads_the_id_it_answers() -> None:
    server = _graph_server()
    receipt = await _provider(server, mapping=GRAPH_MAPPING).add(CTX, WRITE)
    assert server.calls[-1][1] == {
        "entities": [
            {
                "name": WRITE.idempotency_key,
                "entityType": "ws-1",
                "observations": ["We deploy on Thursdays."],
                "source": "otari",
            }
        ]
    }
    assert (receipt.state, receipt.id) == ("accepted", WRITE.idempotency_key)


@pytest.mark.asyncio
async def test_a_mapped_write_that_extracts_later_is_pending() -> None:
    mapping = {**GRAPH_MAPPING, "add": {**GRAPH_MAPPING["add"], "state": "pending", "id": None}}
    receipt = await _provider(_graph_server(), mapping=mapping).add(CTX, WRITE)
    assert (receipt.state, receipt.id) == ("pending", None)


@pytest.mark.asyncio
async def test_a_mapped_get_finds_the_item_by_id_forget_counts_one_and_erase_names_the_workspace() -> None:
    server = _graph_server()
    memory = _provider(server, mapping=GRAPH_MAPPING)
    assert (await memory.get(CTX, "n-1")).item.text == "We deploy\non Thursdays."
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "n-2")
    assert await memory.forget(CTX, "n-1") == 1
    await memory.erase("ws-1")
    assert server.calls[-1][:2] == ("delete_workspace", {"workspace": "ws-1"})


@pytest.mark.parametrize(
    ("items", "answer"),
    [
        # Mem0's get_memory answers the memory itself.
        (None, {"id": "m-1", "memory": "We deploy on Thursdays."}),
        ("edge", {"edge": {"id": "m-1", "memory": "We deploy on Thursdays."}}),
        (None, [{"id": "m-1", "memory": "We deploy on Thursdays."}]),
    ],
)
@pytest.mark.asyncio
async def test_a_mapped_get_reads_one_object_as_the_item_as_well_as_a_list(items: str | None, answer: Any) -> None:
    get = {
        "tool": "get_memory",
        "arguments": {"memory_id": "item_id", "workspace": "workspace_id"},
        "results": {"items": items, "id": "id", "text": "memory"},
    }
    server = _graph_server(get_memory=lambda a, m: answer)
    found = await _provider(server, mapping={**GRAPH_MAPPING, "get": get}).get(CTX, "m-1")
    assert (found.item.id, found.item.text) == ("m-1", "We deploy on Thursdays.")


@pytest.mark.asyncio
async def test_a_mapped_get_s_one_object_is_checked_like_a_listed_item_and_search_still_needs_a_list() -> None:
    get = {"tool": "get_memory", "arguments": {"memory_id": "item_id", "workspace": "workspace_id"}}
    server = _graph_server(get_memory=lambda a, m: {"id": "m-1"})
    with pytest.raises(ProviderError) as raised:
        await _provider(server, mapping={**GRAPH_MAPPING, "get": get}).get(CTX, "m-1")
    assert raised.value.tag == "unexpected_response"

    server = _graph_server(search_nodes=lambda a, m: {"entities": {"name": "n-1", "observations": ["x"]}})
    with pytest.raises(ProviderError) as raised:
        await _provider(server, mapping=GRAPH_MAPPING).search(CTX, "deploy", limit=5)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_an_operation_the_mapping_leaves_out_fails_when_called() -> None:
    mapping = {key: value for key, value in GRAPH_MAPPING.items() if key != "get"}
    with pytest.raises(ProviderError) as raised:
        await _provider(_graph_server(), mapping=mapping).get(CTX, "n-1")
    assert raised.value.tag == "operation_not_mapped"


@pytest.mark.asyncio
async def test_a_mapped_recall_without_its_own_tool_searches_with_the_turn() -> None:
    server = _graph_server()
    await _provider(server, mapping=GRAPH_MAPPING).recall(CTX, "when do we deploy", [], limit=3)
    assert server.calls[-1][:2] == ("search_nodes", {"query": "when do we deploy", "workspace": "ws-1"})


@pytest.mark.parametrize(
    ("change", "complaint"),
    [
        ({"search": {"tool": "s", "arguments": {"q": "query"}}}, "search must send workspace_id"),
        ({"search": {"tool": "s", "arguments": {"q": "text", "w": "workspace_id"}}}, "search has no text"),
        ({"capabilities": ["feedback"]}, "feedback needs confirm and flag"),
        ({"capabilities": ["history"]}, "cannot declare history"),
        ({"capabilities": ["member_scope"]}, "member_scope needs"),
        ({"capabilities": ["search_filters"]}, "search_filters needs"),
        ({"search": {"tool": "s", "arguments": {"a b": "query", "w": "workspace_id"}}}, "is not a path"),
        ({"search": {"tool": "s", "arguments": {"a.1": "query", "w": "workspace_id"}}}, "skips an element"),
        ({"search": {"tool": "s", "arguments": {"a": "query", "a.b": "workspace_id"}}}, "runs through a value"),
        ({"add": {"tool": "a", "arguments": {"w": "workspace_id"}, "id": "x..y"}}, "is not a path"),
        ({"search": {"tool": "has space", "arguments": {"w": "workspace_id"}}}, "String should match pattern"),
        ({"unknown": {}}, "Extra inputs are not permitted"),
        ({"erase": None}, "erase"),
        ({"erase": {"tool": "wipe", "arguments": {}}}, "erase must send workspace_id"),
        (
            {"search": {"tool": "s", "arguments": {"q": "query", "w": "workspace_id", "api_key": {"value": "sk-1"}}}},
            "names a credential",
        ),
        (
            {"add": {"tool": "a", "arguments": {"w": "workspace_id", "auth.X-Api-Key": {"value": "sk-1"}}}},
            "names a credential",
        ),
    ],
)
def test_a_mapping_that_cannot_be_called_as_written_is_refused_when_it_is_set(
    change: dict[str, Any], complaint: str
) -> None:
    with pytest.raises(InvalidSettingError) as raised:
        _provider(FakeServer({}), mapping={**GRAPH_MAPPING, **change})
    assert complaint in raised.value.reason


def test_a_server_that_keeps_one_memory_for_everyone_says_so_and_then_needs_no_workspace() -> None:
    mapping = {
        "search": {"tool": "search_memory", "arguments": {"query": "query"}, "results": {"items": "results"}},
        "add": {"tool": "add_memories", "arguments": {"text": "text"}, "state": "pending"},
        "erase": {"tool": "delete_all_memories", "arguments": {"user_id": "workspace_id"}},
        "shared_by_all_workspaces": True,
    }
    assert McpMapping.model_validate(mapping).shared_by_all_workspaces


def test_a_constant_that_names_no_credential_is_sent_as_written() -> None:
    search = {
        **GRAPH_MAPPING["search"],
        "arguments": {**GRAPH_MAPPING["search"]["arguments"], "token_limit": {"value": 5}},
    }
    assert McpMapping.model_validate({**GRAPH_MAPPING, "search": search}).search.arguments["token_limit"]
