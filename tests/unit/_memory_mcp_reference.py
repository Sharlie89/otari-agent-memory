"""A memory server that follows Otari's MCP tool convention, as an httpx transport handler.

It is the protocol's reference provider (``_memory_provider_reference.ReferenceProvider``) behind the MCP
binding: the tools Otari's own memory lists, with its very schemas, and ``memory_recall``, ``memory_erase`` and
``memory_capabilities``. Each call is turned into the HTTP binding's request, with the context from the call's
``_meta``, so the two transports share one store and one set of semantics. ``task_writes`` makes
``memory_propose`` a tool the server takes as a task, as one that extracts with a model would, and ``missing``
leaves tools out of the listing, as an incomplete server would.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from _memory_provider_reference import ReferenceProvider

from gateway.services.memory._tools import mcp_tool_definitions

CONTEXT = "ai.otari/context"
IDEMPOTENCY_KEY = "ai.otari/idempotency_key"

_EXTRA_TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_recall",
        "inputSchema": {
            "type": "object",
            "properties": {"turn": {"type": "string"}, "previous_turns": {"type": "array"}, "limit": {}},
        },
    },
    {"name": "memory_erase", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "memory_capabilities", "inputSchema": {"type": "object", "properties": {}}},
]


def _entry(item: dict[str, Any]) -> dict[str, Any]:
    """An HTTP binding item as Otari's memory tools return an entry."""
    return {
        "id": item["id"],
        "text": item["text"],
        "kind": item["kind"],
        "scope": item["scope"],
        "trust": None,
        "confidence": None,
        "version": None,
        "created_at": item.get("recorded_at"),
        "observed_on": item.get("observed_on"),
        "relevance": item.get("relevance"),
    }


@dataclass
class McpReferenceServer:
    """The reference provider served over MCP's Streamable HTTP transport."""

    store: ReferenceProvider = field(default_factory=ReferenceProvider)
    token: str | None = None
    task_writes: bool = False
    missing: frozenset[str] = frozenset()
    sessions: list[str] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.token is not None and request.headers.get("Authorization") != f"Bearer {self.token}":
            return httpx.Response(401)
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        method, params = message["method"], message.get("params") or {}
        if method == "initialize":
            session = uuid.uuid4().hex
            self.sessions.append(session)
            capabilities: dict[str, Any] = {"tools": {}}
            if self.task_writes:
                capabilities["tasks"] = {"requests": {"tools": {"call": {}}}}
            opened = {"protocolVersion": params["protocolVersion"], "capabilities": capabilities, "serverInfo": {}}
            return self._reply(message["id"], opened, headers={"Mcp-Session-Id": session})
        if request.headers.get("Mcp-Session-Id") not in self.sessions:
            return httpx.Response(404)
        if method == "tools/list":
            tools = [tool for tool in [*mcp_tool_definitions(), *_EXTRA_TOOLS] if tool["name"] not in self.missing]
            if self.task_writes:
                tools = [
                    {**tool, "execution": {"taskSupport": "optional"}} if tool["name"] == "memory_propose" else tool
                    for tool in tools
                ]
            return self._reply(message["id"], {"tools": tools})
        if method == "tools/call":
            return self._reply(message["id"], self._call(params))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601}})

    @staticmethod
    def _reply(message_id: object, result: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message_id, "result": result}, headers=headers)

    def _http(self, path: str, body: dict[str, Any], key: str | None) -> httpx.Response:
        headers = {"Idempotency-Key": key} if key else {}
        return self.store(httpx.Request("POST", f"https://reference{path}", json=body, headers=headers))

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, arguments, meta = params["name"], params.get("arguments") or {}, params.get("_meta") or {}
        self.calls.append((name, arguments, meta))
        ctx, key = meta.get(CONTEXT), meta.get(IDEMPOTENCY_KEY)
        if name == "memory_capabilities":
            capabilities = json.loads(self.store(httpx.Request("GET", "https://reference/v1/capabilities")).content)
            return self._result(capabilities)
        if ctx is None:
            return self._error("invalid_request")
        if name == "memory_propose" and params.get("task") is not None:
            return {"task": {"taskId": uuid.uuid4().hex, "status": "working", "createdAt": "2026-12-02T00:00:00Z"}}
        if name == "memory_erase":
            response = self._http("/v1/erase", {"workspace_id": ctx["workspace_id"]}, key)
            return self._answer(response, lambda _: {})
        if name in ("memory_search", "memory_recall"):
            if name == "memory_search":
                kinds = arguments.get("kind")
                filters = {"kinds": [kinds] if isinstance(kinds, str) else kinds} if kinds else None
                body = {"context": ctx, "query": arguments["query"], "limit": arguments.get("limit", 5)}
                if filters:
                    body["filters"] = filters
                response = self._http("/v1/search", body, None)
            else:
                body = {"context": ctx, "turn": arguments["turn"], "limit": arguments["limit"]}
                response = self._http("/v1/recall", body, None)
            return self._answer(response, lambda found: {"results": [_entry(item) for item in found["items"]]})
        if name == "memory_propose":
            item = {
                "text": arguments["text"],
                "kind": arguments["kind"],
                "scope": arguments.get("scope", "workspace"),
                "external": arguments.get("from_external_source", False),
                "observed_at": meta.get("ai.otari/observed_at"),
            }
            response = self._http("/v1/items", {"context": ctx, "item": item}, key)
            return self._answer(
                response, lambda kept: {"proposal_id": kept.get("id"), "state": kept["state"], "note": ""}
            )
        item_call = {"context": ctx, "item_id": arguments.get("id")}
        if name == "memory_get":
            response = self._http("/v1/items/get", item_call, None)
            return self._answer(
                response,
                lambda found: {"entry": _entry(found["item"]), "versions": [_entry(v) for v in found["versions"]]},
            )
        if name == "memory_forget":
            response = self._http("/v1/items/forget", item_call, key)
            return self._answer(response, lambda gone: {"id": arguments["id"], "versions_deleted": gone["deleted"]})
        if name in ("memory_confirm", "memory_flag"):
            path = "/v1/items/confirm" if name == "memory_confirm" else "/v1/items/flag"
            body = {**item_call, "reason": arguments["reason"]} if name == "memory_flag" else item_call
            response = self._http(path, body, None)
            return self._answer(
                response,
                lambda stands: {
                    "id": arguments["id"],
                    "confidence": stands.get("confidence"),
                    "status": stands.get("status"),
                },
            )
        return self._error("unknown_tool")

    def _answer(self, response: httpx.Response, shape: Any) -> dict[str, Any]:
        if response.status_code >= 400:
            return self._error(response.json()["error"]["code"])
        return self._result(shape(response.json() if response.content else {}))

    @staticmethod
    def _result(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload,
            "isError": False,
        }

    @staticmethod
    def _error(code: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": "The memory server refused the call."}],
            "structuredContent": {"error": {"code": code}},
            "isError": True,
        }
