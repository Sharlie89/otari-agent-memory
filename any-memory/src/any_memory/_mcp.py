"""A minimal MCP client over the Streamable HTTP transport: enough to list and call a server's tools.

It speaks JSON-RPC 2.0 by POST to one endpoint: ``initialize``, the
``notifications/initialized`` notification, ``tools/list`` and ``tools/call``.
A server may answer a request with one JSON message or with an SSE stream that
carries the response among other messages; both are read. The session id a
server gives at ``initialize`` (``Mcp-Session-Id``) is sent with every later
message, and a session the server forgot (``404``) is opened again once.

No stdio: a host that calls memory providers does not launch processes. No
server-to-client requests either: a memory server has nothing to ask its
client, so any request or notification in a stream is skipped.
"""

import asyncio
import itertools
import json
import re
from collections.abc import Mapping
from typing import Any

import httpx

from any_memory import __version__
from any_memory._errors import ProviderError
from any_memory._http import ProviderHttp

LATEST_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-03-26", "2025-06-18", LATEST_PROTOCOL_VERSION})
SESSION_HEADER = "Mcp-Session-Id"
VERSION_HEADER = "MCP-Protocol-Version"

_MAX_TOOL_PAGES = 10
_SESSION_ID = re.compile(r"[\x21-\x7e]{1,256}")
# A task a server keeps for a write it accepted: long enough to be worked, short enough not to pile up.
_TASK_TTL_MS = 10 * 60 * 1000


class _SessionExpired(Exception):
    """The server no longer knows the session; open a new one."""


def _sse_messages(body: str) -> list[Any]:
    """The JSON messages an SSE stream carries, one per event; an event that is not JSON is skipped."""
    messages: list[Any] = []
    data: list[str] = []
    for line in [*body.splitlines(), ""]:
        if line == "":
            if data:
                try:
                    messages.append(json.loads("\n".join(data)))
                except ValueError:
                    pass
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    return messages


class McpSession:
    """One MCP session with a server, opened on first use and shared by every call through it.

    ``headers`` are sent with every message, the credential among them. Calls
    may run concurrently: the session is opened once, under a lock.
    """

    def __init__(self, provider: str, http: ProviderHttp, url: str, headers: Mapping[str, str]) -> None:
        self._provider = provider
        self._http = http
        self._url = url
        self._headers = dict(headers)
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._open = False
        self._session_id: str | None = None
        self._version: str | None = None
        self._server_capabilities: dict[str, Any] = {}
        self._tools: dict[str, dict[str, Any]] | None = None

    async def tools(self) -> dict[str, dict[str, Any]]:
        """The server's tools by name, as ``tools/list`` describes them, asked once per session."""
        await self._ensure_open()
        if self._tools is None:
            tools: dict[str, dict[str, Any]] = {}
            cursor: str | None = None
            for _ in range(_MAX_TOOL_PAGES):
                result = await self.request("tools/list", {"cursor": cursor} if cursor else {})
                listed = result.get("tools")
                if not isinstance(listed, list):
                    raise ProviderError(self._provider, None, "unexpected_response")
                for tool in listed:
                    if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                        tools[tool["name"]] = tool
                cursor = result.get("nextCursor") if isinstance(result.get("nextCursor"), str) else None
                if cursor is None:
                    break
            self._tools = tools
        return self._tools

    async def runs_as_task(self, tool: str) -> bool:
        """Whether the server takes a call to ``tool`` as a task, answered at once while it works.

        That needs the ``tasks.requests.tools.call`` capability and the tool's
        ``execution.taskSupport`` to be ``optional`` or ``required``.
        """
        await self._ensure_open()
        tasks = self._server_capabilities.get("tasks")
        requests = tasks.get("requests") if isinstance(tasks, dict) else None
        tools = requests.get("tools") if isinstance(requests, dict) else None
        if not isinstance(tools, dict) or "call" not in tools:
            return False
        execution = (await self.tools()).get(tool, {}).get("execution")
        support = execution.get("taskSupport") if isinstance(execution, dict) else None
        return support in ("optional", "required")

    async def call_tool(
        self, name: str, arguments: Mapping[str, Any], meta: Mapping[str, Any], *, as_task: bool = False
    ) -> dict[str, Any]:
        """The result of ``tools/call``: a ``CallToolResult``, or a ``CreateTaskResult`` when ``as_task``."""
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments), "_meta": dict(meta)}
        if as_task:
            params["task"] = {"ttl": _TASK_TTL_MS}
        return await self.request("tools/call", params)

    async def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Send one request on the session, opening it first, and return its result.

        A session the server forgot is opened again, once.
        """
        await self._ensure_open()
        session = self._session_id
        try:
            return await self._request(method, params)
        except _SessionExpired:
            async with self._lock:
                if self._session_id == session:
                    self._reset()
            await self._ensure_open()
            try:
                return await self._request(method, params)
            except _SessionExpired:
                raise ProviderError(self._provider, httpx.codes.NOT_FOUND, "session_expired") from None

    async def close(self) -> None:
        """End the session on the server where it gave one; a server that refuses is left to expire it."""
        if self._session_id is None:
            return
        try:
            await self._http.request("DELETE", self._url, headers=self._message_headers())
        except ProviderError:
            pass
        self._reset()

    def _reset(self) -> None:
        self._open = False
        self._session_id = None
        self._version = None
        self._server_capabilities = {}
        self._tools = None

    async def _ensure_open(self) -> None:
        if self._open:
            return
        async with self._lock:
            if self._open:
                return
            result = await self._request(
                "initialize",
                {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "any-memory", "version": __version__},
                },
                opening=True,
            )
            version = result.get("protocolVersion")
            if version not in SUPPORTED_PROTOCOL_VERSIONS:
                self._reset()
                raise ProviderError(self._provider, None, "unsupported_protocol_version")
            capabilities = result.get("capabilities")
            self._version = str(version)
            self._server_capabilities = capabilities if isinstance(capabilities, dict) else {}
            await self._notify("notifications/initialized")
            self._open = True

    def _message_headers(self) -> dict[str, str]:
        headers = {**self._headers, "Accept": "application/json, text/event-stream"}
        if self._session_id is not None:
            headers[SESSION_HEADER] = self._session_id
        if self._version is not None:
            headers[VERSION_HEADER] = self._version
        return headers

    async def _notify(self, method: str) -> None:
        response = await self._http.request(
            "POST", self._url, headers=self._message_headers(), json={"jsonrpc": "2.0", "method": method}
        )
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise ProviderError(self._provider, response.status_code, f"http_{response.status_code}")

    async def _request(self, method: str, params: Mapping[str, Any], *, opening: bool = False) -> dict[str, Any]:
        message_id = next(self._ids)
        message = {"jsonrpc": "2.0", "id": message_id, "method": method, "params": dict(params)}
        headers = self._message_headers()
        response = await self._http.request("POST", self._url, headers=headers, json=message)
        if response.status_code == httpx.codes.NOT_FOUND and SESSION_HEADER in headers:
            raise _SessionExpired
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise ProviderError(self._provider, response.status_code, f"http_{response.status_code}")
        if opening:
            session = response.headers.get(SESSION_HEADER)
            if session is not None and not _SESSION_ID.fullmatch(session):
                raise ProviderError(self._provider, response.status_code, "invalid_session_id")
            self._session_id = session
        reply = self._reply(response, message_id)
        error = reply.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            tag = f"rpc_{code}" if isinstance(code, int) and not isinstance(code, bool) else "rpc_error"
            raise ProviderError(self._provider, response.status_code, tag)
        result = reply.get("result")
        if not isinstance(result, dict):
            raise ProviderError(self._provider, response.status_code, "unexpected_response")
        return result

    def _reply(self, response: httpx.Response, message_id: int) -> dict[str, Any]:
        """The response to ``message_id`` in one JSON message, a batch, or an SSE stream."""
        kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind == "application/json":
            try:
                payload = response.json()
            except ValueError:
                raise ProviderError(self._provider, response.status_code, "invalid_response") from None
            messages = payload if isinstance(payload, list) else [payload]
        elif kind == "text/event-stream":
            messages = []
            for message in _sse_messages(response.text):
                messages.extend(message if isinstance(message, list) else [message])
        else:
            raise ProviderError(self._provider, response.status_code, "invalid_response")
        for message in messages:
            if isinstance(message, dict) and message.get("id") == message_id and "method" not in message:
                return message
        raise ProviderError(self._provider, response.status_code, "invalid_response")
