"""What every provider must do, checked over ``AnyMemory.get_supported_providers()``.

A provider joins by adding to ``SCENARIOS`` a fake of its service that behaves
as the real one does on a write, slow paths included, and
``test_every_provider_has_a_scenario`` fails until it has. The fake answers on
a transport that keeps the server's time rather than sleeping it: a request
whose work outlasts the client's read timeout raises ``ReadTimeout``, as a real
connection held open would.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from any_memory import AnyMemory, Context, ItemScope, ProviderError, Write

EXTRACTION_SECONDS = 30.0
"""What a service that extracts with a model at write time takes inside the request: well past any timeout."""

FAST_SECONDS = 1.0
"""The most server time one request of a write may take."""

PROVIDERS = AnyMemory.get_supported_providers()
CTX = Context(workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1")

# One request's answer, and how long the service works before sending it.
Answer = Callable[[httpx.Request], tuple[httpx.Response, float]]


@dataclass(frozen=True)
class Scenario:
    # Builds a fresh fake of the service, which may keep state across the requests of one write.
    service: Callable[[], Answer]
    settings: dict[str, Any] = field(default_factory=dict)


class TimedService(httpx.AsyncBaseTransport):
    """Answers from a fake service, timing out a request the way the client's read timeout would."""

    def __init__(self, answer: Answer) -> None:
        self._answer = answer
        self.worked: list[tuple[str, float]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response, seconds = self._answer(request)
        self.worked.append((request.url.path, seconds))
        read = request.extensions.get("timeout", {}).get("read")
        if read is not None and seconds > read:
            raise httpx.ReadTimeout("the service was still working", request=request)
        return response


def _everos_envelope(data: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"request_id": "r", "data": data})


def _everos() -> Answer:
    """EverOS as its source behaves on a write.

    Without ``async_mode``, ``/memory/add`` runs boundary detection and the
    extraction model inside the request, and ``/memory/flush`` extracts what
    the session buffered. With it, both answer 202 at once and a worker
    extracts.
    """
    queued: set[str] = set()

    def answer(request: httpx.Request) -> tuple[httpx.Response, float]:
        body = json.loads(request.content)
        path = request.url.path.removeprefix("/api/v2/memory/")
        session = str(body.get("session_id"))
        if path == "add":
            if body.get("async_mode") is True:
                queued.add(session)
                return _everos_envelope({"status": "queued", "message_count": 1, "pending": 1}, 202), 0.05
            return _everos_envelope({"status": "accumulated", "message_count": 1}), EXTRACTION_SECONDS
        if path == "flush":
            if session in queued:
                return _everos_envelope({"status": "queued", "message_count": 0, "pending": 1}, 202), 0.05
            return _everos_envelope({"status": "extracted"}), EXTRACTION_SECONDS
        return httpx.Response(404), 0.0

    return answer


def _otari_protocol() -> Answer:
    """A service that follows the protocol: it answers ``AddItem`` with ``pending`` and consolidates after.

    The protocol leaves the adapter no mode to choose; holding a slow write
    open is the service's to avoid, which the conformance script checks.
    """

    def answer(request: httpx.Request) -> tuple[httpx.Response, float]:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"protocol_version": "1", "capabilities": ["member_scope"]}), 0.01
        if request.url.path == "/v1/items":
            return httpx.Response(200, json={"state": "pending", "id": None}), 0.05
        return httpx.Response(404), 0.0

    return answer


def _mcp_reply(message_id: object, result: dict[str, Any], seconds: float) -> tuple[httpx.Response, float]:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message_id, "result": result}), seconds


def _mcp() -> Answer:
    """An MCP server with Otari's memory tools whose ``memory_propose`` extracts with a model inside the call.

    It takes the tool as an MCP task, as a server with a slow write should: called as one, it answers a
    task at once and works after; called plainly, it holds the request while it extracts.
    """
    scope = {"enum": ["workspace", "member"]}
    tools = [
        {
            "name": name,
            "inputSchema": {"type": "object", "properties": {"scope": scope} if name == "memory_propose" else {}},
        }
        for name in ("memory_search", "memory_get", "memory_propose", "memory_forget", "memory_erase")
    ]
    tools[2]["execution"] = {"taskSupport": "optional"}

    def answer(request: httpx.Request) -> tuple[httpx.Response, float]:
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202), 0.0
        method, params = message["method"], message.get("params") or {}
        if method == "initialize":
            capabilities: dict[str, Any] = {"tools": {}, "tasks": {"requests": {"tools": {"call": {}}}}}
            return _mcp_reply(message["id"], {"protocolVersion": "2025-11-25", "capabilities": capabilities}, 0.01)
        if method == "tools/list":
            return _mcp_reply(message["id"], {"tools": tools}, 0.01)
        if method == "tools/call" and params.get("name") == "memory_propose":
            if params.get("task") is not None:
                task = {"taskId": "t-1", "status": "working", "createdAt": "2026-12-02T00:00:00Z"}
                return _mcp_reply(message["id"], {"task": task}, 0.05)
            kept = {"proposal_id": "p-1", "state": "accepted"}
            result = {"content": [{"type": "text", "text": json.dumps(kept)}], "isError": False}
            return _mcp_reply(message["id"], result, EXTRACTION_SECONDS)
        return httpx.Response(404), 0.0

    return answer


def _mem0() -> Answer:
    """Mem0 as its API reference describes a write.

    ``/v3/memories/add/`` queues extraction and answers an event at once. The
    v1 add, without ``async_mode``, runs the extraction model inside the request.
    """

    def answer(request: httpx.Request) -> tuple[httpx.Response, float]:
        if request.url.path == "/v3/memories/add/":
            return httpx.Response(200, json={"event_id": "e-1", "status": "PENDING"}), 0.05
        if request.url.path == "/v1/memories/" and request.method == "POST":
            if json.loads(request.content).get("async_mode") is True:
                return httpx.Response(200, json={"message": "queued", "status": "PENDING"}), 0.05
            return httpx.Response(200, json={"results": [{"id": "m-1", "event": "ADD"}]}), EXTRACTION_SECONDS
        return httpx.Response(404), 0.0

    return answer


def _zep() -> Answer:
    """Zep as its v4 API reference describes a write: the episode is answered 202 and extracted after."""

    def answer(request: httpx.Request) -> tuple[httpx.Response, float]:
        path = request.url.path.removeprefix("/api/v4")
        if path == "/graphs/lookup":
            return httpx.Response(200, json={"uuid": "g-1", "type": "user"}), 0.01
        if path == "/graphs/g-1/episodes":
            return httpx.Response(202, json={"episode": {"uuid": "ep-1", "processed": False}}), 0.05
        return httpx.Response(404), 0.0

    return answer


def _cognee() -> Answer:
    """Cognee as its server's ``/remember`` route behaves on a write.

    Without ``run_in_background`` it adds the data and runs cognify, chunking,
    embedding and extracting a graph with a model, inside the request. With it,
    it answers ``running`` at once and does both in a background task.
    """

    def answer(request: httpx.Request) -> tuple[httpx.Response, float]:
        if request.url.path == "/api/v1/remember":
            dataset = {"dataset_name": "d", "dataset_id": None, "pipeline_run_id": None, "items_processed": 0}
            if b'name="run_in_background"\r\n\r\ntrue\r\n' in request.read():
                return httpx.Response(200, json={"status": "running", **dataset}), 0.05
            return httpx.Response(200, json={"status": "completed", **dataset}), EXTRACTION_SECONDS
        return httpx.Response(404), 0.0

    return answer


SCENARIOS: dict[str, Scenario] = {
    "cognee": Scenario(_cognee, {"api_key": "c-key"}),
    "everos": Scenario(_everos),
    "mcp": Scenario(_mcp),
    "mem0": Scenario(_mem0, {"api_key": "m0-key"}),
    "otari-protocol": Scenario(_otari_protocol),
    "zep": Scenario(_zep, {"api_key": "z-key"}),
}


def test_every_provider_has_a_scenario() -> None:
    assert sorted(SCENARIOS) == PROVIDERS


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("scope", ["workspace", "member"])
async def test_a_write_answers_before_the_service_extracts(provider: str, scope: ItemScope) -> None:
    """A provider that extracts with a model at write time is asked for its non-blocking mode.

    The protocol says a service SHOULD NOT hold a connection open for a slow
    write and answers ``pending`` instead; an adapter for a service that does
    the work inside the request unless told otherwise must tell it otherwise.
    """
    service = TimedService(SCENARIOS[provider].service())
    memory = AnyMemory.create(
        provider,
        api_base="https://memory.example.com",
        client=httpx.AsyncClient(transport=service),
        **SCENARIOS[provider].settings,
    )
    write = Write(
        text="We deploy on Thursdays.", kind="fact", scope=scope, external=False, observed_at=datetime.now(UTC)
    )
    try:
        receipt = await memory.add(CTX, write)
    except ProviderError as error:
        pytest.fail(f"{provider} waited on the service's extraction ({error.tag}): {service.worked}")
    assert receipt.state in ("pending", "accepted")
    slow = [(path, seconds) for path, seconds in service.worked if seconds > FAST_SECONDS]
    assert service.worked and not slow, f"{provider} held a write open while the service worked: {slow}"
