"""A memory server reached over MCP, by Otari's tool convention or by a mapping of its own tools.

MCP is a transport, not a memory standard: each server names and shapes its
tools as it likes. So this provider has two modes.

**Otari's convention** (no ``mapping``). The server offers the tools Otari's own
memory offers agents over MCP, under the same names, with the same arguments
and results: ``memory_search``, ``memory_get``, ``memory_propose``,
``memory_forget`` and ``memory_erase`` are required, ``memory_confirm`` and
``memory_flag`` carry feedback, and ``memory_recall`` and ``memory_capabilities``
are optional. It is the second binding of the memory provider protocol
(``docs/memory-provider-protocol.md``), with the HTTP binding's semantics. Who a
call is for travels in the call's ``_meta`` under ``ai.otari/context``, never in
its arguments, which stay what an agent would send. Capabilities are asked of
``memory_capabilities`` where the server lists it, and otherwise read from
which tools it lists and what their schemas take.

**A mapping** (``mapping``, see ``_mcp_mapping.McpMapping``). For a server that
already exists with tools of its own: the administrator names the tool for each
operation, where each argument comes from, how its results read, and the
capabilities it has, by hand. Erasing a workspace is required in both modes.

Either way a write runs as an MCP task where the server takes the write tool as
one (``tasks.requests.tools.call`` and the tool's ``execution.taskSupport``):
the server answers at once while it works, and the write is ``pending``. Only
Streamable HTTP is spoken; ``api_base`` is the server's MCP endpoint, used as
given. ``api_key`` is sent as ``Authorization: Bearer <key>``, or as the whole
value of the ``auth_header`` setting's header where a server wants another.

The server stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, ValidationError

from any_memory._api import AnyMemory
from any_memory._errors import (
    CapabilityNotSupportedError,
    InvalidSettingError,
    ItemNotFoundError,
    MissingSettingError,
    MissingToolError,
    ProviderError,
    safe_tag,
)
from any_memory._mcp import McpSession
from any_memory._types import (
    Capability,
    Context,
    FeedbackReceipt,
    FlagReason,
    Item,
    ItemKind,
    ItemScope,
    ItemWithHistory,
    ProviderMetadata,
    Receipt,
    SearchFilters,
    Write,
)
from any_memory.providers._mcp_mapping import McpMapping, ReadCall, ToolCall, joined_text, read_path
from any_memory.providers.otari_protocol import PROTOCOL_VERSION

# The convention's tools, by the protocol operation each binds.
TOOLS: Final = {
    "capabilities": "memory_capabilities",
    "recall": "memory_recall",
    "search": "memory_search",
    "add": "memory_propose",
    "get": "memory_get",
    "forget": "memory_forget",
    "confirm": "memory_confirm",
    "flag": "memory_flag",
    "erase": "memory_erase",
}
# Erasing a workspace is required: deleting its data cannot depend on what a server chose to offer.
REQUIRED_TOOLS: Final = ("memory_search", "memory_get", "memory_propose", "memory_forget", "memory_erase")
# The _meta keys a call carries, under Otari's reverse-DNS prefix.
META_CONTEXT: Final = "ai.otari/context"
META_REQUEST_ID: Final = "ai.otari/request_id"
META_IDEMPOTENCY_KEY: Final = "ai.otari/idempotency_key"
META_OBSERVED_AT: Final = "ai.otari/observed_at"
# Otari's memory_search takes at most ten results and a query of 2,000 characters; the convention keeps its schema.
SEARCH_LIMIT_MAX: Final = 10
QUERY_MAX_LENGTH: Final = 2_000

_HEADER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_RESERVED_HEADERS = frozenset(
    {
        "accept",
        "connection",
        "content-length",
        "content-type",
        "host",
        "mcp-protocol-version",
        "mcp-session-id",
        "transfer-encoding",
        "user-agent",
    }
)


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Entry(_Reply):
    """One entry as Otari's memory tools return it."""

    id: str
    text: str
    kind: ItemKind = "fact"
    scope: ItemScope = "workspace"
    trust: str | None = None
    confidence: float | None = None
    version: int | None = None
    created_at: datetime | None = None
    observed_on: date | None = None
    relevance: float | None = None

    def item(self) -> Item:
        return Item(
            id=self.id,
            text=self.text,
            kind=self.kind,
            scope=self.scope,
            trust=self.trust,
            confidence=self.confidence,
            version=self.version,
            recorded_at=self.created_at,
            observed_on=self.observed_on,
            relevance=self.relevance,
        )


class _Results(_Reply):
    results: list[_Entry]


class _EntryWithVersions(_Reply):
    entry: _Entry
    versions: list[_Entry] = []


class _Proposal(_Reply):
    proposal_id: str | None = None
    state: str


class _Forgotten(_Reply):
    versions_deleted: int


class _Capabilities(_Reply):
    protocol_version: str
    capabilities: list[str]


def _mapping_setting(provider: str, value: Any) -> McpMapping | None:
    if value is None or isinstance(value, McpMapping):
        return value
    try:
        return McpMapping.model_validate(value)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'mapping'}: {error['msg']}" for error in exc.errors()
        )
        raise InvalidSettingError(provider, "mapping", problems) from None


def _auth_header(provider: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _HEADER_NAME.fullmatch(value) or value.lower() in _RESERVED_HEADERS:
        raise InvalidSettingError(provider, "auth_header", "a header name of letters, digits and -, not a reserved one")
    return value


class McpProvider(AnyMemory):
    """A memory server reached over MCP's Streamable HTTP transport."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="mcp",
        description="A memory server reached over MCP, by Otari's memory tool convention or a mapping of its tools",
        requires_api_key=False,
        capabilities=None,
        settings=("mapping", "auth_header"),
    )

    def __init__(self, **kwargs: Any) -> None:
        endpoint = kwargs.get("api_base")
        super().__init__(**kwargs)
        name = self.METADATA.name
        self._mapping = _mapping_setting(name, self._settings.get("mapping"))
        header = _auth_header(name, self._settings.get("auth_header"))
        if header is not None and self._api_key is None:
            raise MissingSettingError(name, "api_key")
        headers: dict[str, str] = {}
        if self._api_key is not None:
            headers[header or "Authorization"] = self._api_key if header else f"Bearer {self._api_key}"
        self._session = McpSession(name, self._http, str(endpoint), headers)

    async def aclose(self) -> None:
        await self._session.close()
        await super().aclose()

    # -- Capabilities -------------------------------------------------------

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """The mapping's, once every tool it names is listed; else asked of the server or read from its tools."""
        tools = await self._session.tools()
        if self._mapping is not None:
            missing = sorted({call.tool for call in self._mapping.calls().values()} - tools.keys())
            if missing:
                raise MissingToolError(self.METADATA.name, missing)
            return frozenset(self._mapping.capabilities)
        missing = [tool for tool in REQUIRED_TOOLS if tool not in tools]
        if missing:
            raise MissingToolError(self.METADATA.name, missing)
        callable_ = self._convention_capabilities(tools)
        if TOOLS["capabilities"] not in tools:
            return callable_
        reply = self._parse(_Capabilities, await self._tool(TOOLS["capabilities"], {}, None))
        if reply.protocol_version.split(".")[0] != PROTOCOL_VERSION:
            raise ProviderError(self.METADATA.name, None, "unsupported_protocol_version")
        known = {capability.value: capability for capability in Capability}
        declared = frozenset(known[name] for name in reply.capabilities if name in known)
        # A capability the server declares but has no tool or argument for cannot be called.
        callable_only = {Capability.FEEDBACK, Capability.SEARCH_FILTERS, Capability.MEMBER_SCOPE}
        return frozenset(c for c in declared if c not in callable_only or c in callable_)

    @staticmethod
    def _convention_capabilities(tools: Mapping[str, Mapping[str, Any]]) -> frozenset[Capability]:
        """What the listed tools let Otari call: feedback, search filters and the member scope."""

        def properties(tool: str) -> Mapping[str, Any]:
            schema = tools.get(tool, {}).get("inputSchema")
            found = schema.get("properties") if isinstance(schema, dict) else None
            return found if isinstance(found, dict) else {}

        found: set[Capability] = set()
        if TOOLS["confirm"] in tools and TOOLS["flag"] in tools:
            found.add(Capability.FEEDBACK)
        if {"kind", "since", "until"} <= properties(TOOLS["search"]).keys():
            found.add(Capability.SEARCH_FILTERS)
        scope = properties(TOOLS["add"]).get("scope")
        if scope is not None and '"member"' in json.dumps(scope):
            found.add(Capability.MEMBER_SCOPE)
        return frozenset(found)

    # -- Calling a tool -----------------------------------------------------

    @staticmethod
    def _meta(ctx: Context | Mapping[str, Any] | None, **extra: str) -> dict[str, Any]:
        meta: dict[str, Any] = {META_REQUEST_ID: str(uuid.uuid4())}
        if isinstance(ctx, Context):
            meta[META_CONTEXT] = ctx.model_dump(mode="json")
        elif ctx is not None:
            meta[META_CONTEXT] = dict(ctx)
        return {**meta, **extra}

    async def _tool(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        ctx: Context | Mapping[str, Any] | None,
        *,
        item: bool = False,
        meta: Mapping[str, str] | None = None,
    ) -> Any:
        """Call a tool and return what it answered, structured or as the JSON of its text."""
        result = await self._session.call_tool(tool, arguments, self._meta(ctx, **(meta or {})))
        return self._payload(result, item)

    async def _write(self, tool: str, arguments: Mapping[str, Any], ctx: Context, write: Write) -> Any | None:
        """Call the write tool; None where the server took it as a task and works on it still."""
        meta = {
            META_IDEMPOTENCY_KEY: write.idempotency_key or str(uuid.uuid4()),
            META_OBSERVED_AT: write.observed_at.isoformat(),
        }
        if not await self._session.runs_as_task(tool):
            return await self._tool(tool, arguments, ctx, meta=meta)
        result = await self._session.call_tool(tool, arguments, self._meta(ctx, **meta), as_task=True)
        task = result.get("task")
        if not isinstance(task, dict) or not isinstance(task.get("status"), str):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        if task["status"] in ("failed", "cancelled"):
            raise ProviderError(self.METADATA.name, None, "write_failed")
        return None

    def _payload(self, result: Mapping[str, Any], item: bool) -> Any:
        """A ``CallToolResult``'s answer; an error result raises, carrying its ``error.code`` where it gives one."""
        name = self.METADATA.name
        structured = result.get("structuredContent")
        if result.get("isError") is True:
            error = structured.get("error") if isinstance(structured, dict) else None
            tag = safe_tag(error.get("code")) if isinstance(error, dict) else None
            if tag == "capability_not_supported":
                raise CapabilityNotSupportedError(name, "unspecified")
            if tag == "not_found" and item:
                raise ItemNotFoundError(name, None, tag)
            raise ProviderError(name, None, tag or "tool_error")
        if structured is not None:
            return structured
        content = result.get("content")
        texts = [
            block["text"]
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        if len(texts) != 1:
            raise ProviderError(name, None, "unexpected_response")
        try:
            return json.loads(texts[0])
        except ValueError:
            raise ProviderError(name, None, "unexpected_response") from None

    def _parse[T: BaseModel](self, model: type[T], payload: Any) -> T:
        try:
            return model.model_validate(payload)
        except ValidationError:
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    # -- Operations ---------------------------------------------------------

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        if self._mapping is not None:
            if self._mapping.recall is not None:
                return await self._mapped_items(self._mapping.recall, ctx, {"turn": turn, "limit": limit})
            return await self._search(ctx, turn[:QUERY_MAX_LENGTH], limit, None)
        if TOOLS["recall"] in await self._session.tools():
            arguments = {"turn": turn, "previous_turns": list(previous_turns), "limit": limit}
            return [
                entry.item()
                for entry in self._parse(_Results, await self._tool(TOOLS["recall"], arguments, ctx)).results
            ]
        return await self._search(ctx, turn[:QUERY_MAX_LENGTH], limit, None)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        kinds = sorted(filters.kinds) if filters is not None and filters.kinds is not None else None
        since = filters.since.isoformat() if filters is not None and filters.since else None
        until = filters.until.isoformat() if filters is not None and filters.until else None
        if self._mapping is not None:
            values = {"query": query, "limit": limit, "kinds": kinds, "since": since, "until": until}
            return await self._mapped_items(self._mapping.search, ctx, values)
        narrowing = {"kind": kinds, "since": since, "until": until}
        arguments: dict[str, Any] = {
            "query": query,
            "limit": max(1, min(limit, SEARCH_LIMIT_MAX)),
            **{key: value for key, value in narrowing.items() if value is not None},
        }
        return [
            entry.item() for entry in self._parse(_Results, await self._tool(TOOLS["search"], arguments, ctx)).results
        ]

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        if self._mapping is not None:
            call = self._mapped(self._mapping.get)
            for found in await self._mapped_items(call, ctx, {"item_id": item_id}, item=True):
                if found.id == item_id:
                    return ItemWithHistory(item=found)
            raise ItemNotFoundError(self.METADATA.name, None, "not_found")
        reply = self._parse(_EntryWithVersions, await self._tool(TOOLS["get"], {"id": item_id}, ctx, item=True))
        return ItemWithHistory(item=reply.entry.item(), versions=tuple(entry.item() for entry in reply.versions))

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if self._mapping is not None:
            call = self._mapping.add
            values = {
                "text": write.text,
                "kind": write.kind,
                "scope": write.scope,
                "external": write.external,
                "observed_at": write.observed_at.isoformat(),
                "write_id": write.idempotency_key or str(uuid.uuid4()),
            }
            payload = await self._write(call.tool, self._arguments(call, ctx, values), ctx, write)
            if payload is None:
                return Receipt(state="pending")
            found = read_path(payload, call.id) if call.id is not None else None
            item_id = str(found) if isinstance(found, str | int) and not isinstance(found, bool) else None
            return Receipt(state=call.state, id=item_id)
        arguments = {
            "text": write.text,
            "kind": write.kind,
            "scope": write.scope,
            "from_external_source": write.external,
        }
        payload = await self._write(TOOLS["add"], arguments, ctx, write)
        if payload is None:
            return Receipt(state="pending")
        reply = self._parse(_Proposal, payload)
        if reply.state not in ("accepted", "pending", "held"):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return Receipt(state=reply.state, id=reply.proposal_id)  # type: ignore[arg-type]

    async def _forget(self, ctx: Context, item_id: str) -> int:
        key = {META_IDEMPOTENCY_KEY: str(uuid.uuid4())}
        if self._mapping is not None:
            call = self._mapped(self._mapping.forget)
            await self._tool(call.tool, self._arguments(call, ctx, {"item_id": item_id}), ctx, item=True, meta=key)
            return 1
        reply = self._parse(_Forgotten, await self._tool(TOOLS["forget"], {"id": item_id}, ctx, item=True, meta=key))
        return reply.versions_deleted

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        if self._mapping is not None:
            call = self._mapped(self._mapping.confirm)
            await self._tool(call.tool, self._arguments(call, ctx, {"item_id": item_id}), ctx, item=True)
            return None
        return self._feedback(await self._tool(TOOLS["confirm"], {"id": item_id}, ctx, item=True))

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        if self._mapping is not None:
            call = self._mapped(self._mapping.flag)
            values = {"item_id": item_id, "reason": reason}
            await self._tool(call.tool, self._arguments(call, ctx, values), ctx, item=True)
            return None
        return self._feedback(await self._tool(TOOLS["flag"], {"id": item_id, "reason": reason}, ctx, item=True))

    def _feedback(self, payload: Any) -> FeedbackReceipt:
        """Where Otari's ``memory_confirm`` and ``memory_flag`` say the item now stands."""
        if not isinstance(payload, dict):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return self._parse(FeedbackReceipt, {key: payload.get(key) for key in ("confidence", "status")})

    async def _erase(self, workspace_id: str) -> None:
        """Erase carries the workspace alone: it is about no member."""
        context = {"workspace_id": workspace_id}
        key = {META_IDEMPOTENCY_KEY: str(uuid.uuid4())}
        if self._mapping is not None:
            call = self._mapping.erase
            await self._tool(
                call.tool, self._arguments(call, Context(workspace_id=workspace_id), {}), context, meta=key
            )
            return
        await self._tool(TOOLS["erase"], {}, context, meta=key)

    # -- The mapped mode ----------------------------------------------------

    def _mapped[C: ToolCall](self, call: C | None) -> C:
        """The mapped call for an operation, which fails where the mapping left the operation out."""
        if call is None:
            raise ProviderError(self.METADATA.name, None, "operation_not_mapped")
        return call

    def _arguments(self, call: ToolCall, ctx: Context, values: Mapping[str, Any]) -> dict[str, Any]:
        context = {
            "workspace_id": ctx.workspace_id,
            "organization_id": ctx.organization_id,
            "member_id": ctx.member_id,
            "session_id": ctx.session_id,
            "model": ctx.model,
        }
        try:
            return call.build({**values, **context})
        except ValueError:
            raise ProviderError(self.METADATA.name, None, "invalid_arguments") from None

    async def _mapped_items(
        self, call: ReadCall, ctx: Context, values: Mapping[str, Any], *, item: bool = False
    ) -> list[Item]:
        payload = await self._tool(call.tool, self._arguments(call, ctx, values), ctx, item=item)
        fields = call.results
        listed = read_path(payload, fields.items) if fields.items is not None else payload
        # A get may answer the one object it was asked for (Mem0's get_memory, Graphiti's get_entity_edge).
        if item and isinstance(listed, dict):
            listed = [listed]
        if not isinstance(listed, list):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return [self._mapped_item(call, entry) for entry in listed]

    def _mapped_item(self, call: ReadCall, entry: Any) -> Item:
        fields = call.results
        name = self.METADATA.name
        item_id = read_path(entry, fields.id)
        text = joined_text(read_path(entry, fields.text))
        if isinstance(item_id, bool) or not isinstance(item_id, str | int) or text is None:
            raise ProviderError(name, None, "unexpected_response")
        relevance = read_path(entry, fields.relevance) if fields.relevance is not None else None
        if relevance is not None and (isinstance(relevance, bool) or not isinstance(relevance, int | float)):
            raise ProviderError(name, None, "unexpected_response")
        written = read_path(entry, fields.scope) if fields.scope is not None else "workspace"
        if written not in ("workspace", "member"):
            raise ProviderError(name, None, "unexpected_response")
        scope: ItemScope = "member" if written == "member" else "workspace"
        recorded_at = None
        if fields.recorded_at is not None and (written := read_path(entry, fields.recorded_at)) is not None:
            recorded_at = _timestamp(written)
            if recorded_at is None:
                raise ProviderError(name, None, "unexpected_response")
        return Item(
            id=str(item_id),
            text=text,
            scope=scope,
            relevance=None if relevance is None else min(max(float(relevance), 0.0), 1.0),
            recorded_at=recorded_at,
            observed_on=None if recorded_at is None else recorded_at.date(),
        )


def _timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as a UTC datetime, a zone-less one read as UTC; None where it is not one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
