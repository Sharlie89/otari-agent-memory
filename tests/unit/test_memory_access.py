"""Otari's side of memory over any backend: what it decides itself, and what reaches the backend through the port."""

import json
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from gateway.exceptions.memory_exceptions import (
    BACKEND_UNAVAILABLE,
    ENTRY_NOT_FOUND,
    MEMORY_OFF,
    READ_ONLY,
    REVIEW_UNAVAILABLE,
    WORKSPACE_SCOPE_OFF,
    MemoryEntryNotCurrentError,
    MemoryOffError,
)
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
    MemoryCapability,
    MemoryContext,
    MemoryFlagReason,
    MemoryItem,
    MemoryItemNotFoundError,
    MemoryItemWithHistory,
    MemoryWrite,
    SearchFilters,
    WriteReceipt,
)
from gateway.services.memory import (
    MemoryAccess,
    MemoryCaller,
    MemoryInForce,
    MemoryOffer,
    MemoryRefusal,
    MemoryService,
    MemoryToolAdmission,
    MemoryTools,
)
from gateway.services.memory._tools import RECALL_OPEN, UNTRUSTED_NOTICE

pytestmark = pytest.mark.asyncio

ORGANIZATION = uuid.uuid4()
CALLER = MemoryCaller(uuid.uuid4(), uuid.uuid4(), is_manager=False, api_key_id="key-1", session_id="s-1")
ITEM = MemoryItem(
    id="mem_01",
    text="Deploy with make deploy-api",
    kind="procedure",
    scope="workspace",
    observed_on=date(2026, 11, 20),
    confidence=None,
    relevance=0.876543,
)


class _Backend:
    """A memory service of another company's, as far as the port shows it: keeps what it is asked."""

    name = "fake"

    def __init__(self, capabilities: frozenset[MemoryCapability] = frozenset(MemoryCapability)) -> None:
        self.capabilities = capabilities
        self.calls: list[tuple[str, MemoryContext, tuple[Any, ...]]] = []
        self.raises: MemoryBackendError | None = None

    def _called(self, name: str, ctx: MemoryContext, *arguments: Any) -> None:
        self.calls.append((name, ctx, arguments))
        if self.raises is not None:
            raise self.raises

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        self._called("recall", ctx, turn, tuple(context), limit)
        return [ITEM]

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        self._called("search", ctx, query, limit, filters)
        return [ITEM]

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        self._called("get", ctx, item_id)
        return MemoryItemWithHistory(ITEM)

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        self._called("add", ctx, write)
        return WriteReceipt(state="accepted", id="mem_02")

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        self._called("forget", ctx, item_id)
        return 1

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt | None:
        self._called("confirm", ctx, item_id)
        return None

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        self._called("flag", ctx, item_id, reason)
        return FeedbackReceipt(confidence=0.2)

    async def erase(self, workspace_id: uuid.UUID) -> None:
        return None


class _Resolver:
    def __init__(self, backend: MemoryBackend) -> None:
        self.backend = backend
        self.asked: list[MemoryContext] = []

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        self.asked.append(ctx)
        return self.backend


class _Service:
    """The memory domain's switches and write checks, which Otari reads whichever backend keeps the memory."""

    def __init__(self, *, on: bool = True, workspace_scope: bool = True, write_policy: str = "auto") -> None:
        self._config = SimpleNamespace(memory_entry_max_length=200)
        self.on = on
        self.in_force_value = MemoryInForce(ORGANIZATION, workspace_scope, cast(Any, write_policy), 2)

    async def in_force(self, workspace_id: uuid.UUID) -> MemoryInForce:
        if not self.on:
            raise MemoryOffError
        return self.in_force_value

    def admit_write(self, caller: MemoryCaller, text: str) -> str:
        return MemoryService.admit_write(cast(MemoryService, self), caller, text)

    async def offer(self, caller: MemoryCaller, session_label: str | None = None) -> MemoryOffer:
        return MemoryOffer(on=self.on, every_request=True, auto_recall=True)


def _tools(backend: _Backend | None = None, **switches: Any) -> tuple[MemoryTools, _Backend, _Resolver]:
    backend = backend or _Backend()
    resolver = _Resolver(backend)
    access = MemoryAccess(
        cast(MemoryService, _Service(**switches)), resolver, now=lambda: datetime(2026, 11, 28, tzinfo=UTC)
    )
    return MemoryTools(access), backend, resolver


async def test_a_search_goes_to_the_backend_the_resolver_answers_with_the_context_otari_authorized() -> None:
    tools, backend, resolver = _tools()

    outcome = await tools.call(CALLER, "memory_search", {"query": "deploy", "limit": 3})

    assert outcome is not None and outcome.error is None
    [(name, ctx, arguments)] = backend.calls
    assert (name, arguments) == ("search", ("deploy", 3, None))
    assert resolver.asked == [ctx]
    assert (ctx.organization_id, ctx.workspace_id, ctx.member_id) == (
        ORGANIZATION,
        CALLER.workspace_id,
        CALLER.member_id,
    )
    assert (ctx.api_key_id, ctx.session_id, ctx.can_write, ctx.manages_workspace, ctx.shares) == (
        "key-1",
        "s-1",
        True,
        False,
        True,
    )
    [result] = outcome.data["results"]
    assert result["id"] == "mem_01" and result["relevance"] == 0.8765
    assert result["confidence"] is None and result["observed_on"] == "2026-11-20"


async def test_filters_reach_a_backend_that_filters_and_are_refused_by_one_that_does_not() -> None:
    tools, backend, _ = _tools()
    await tools.call(CALLER, "memory_search", {"query": "deploy", "kind": ["fact", "fact"], "since": "2026-11-01"})
    [(_, _, (_, _, filters))] = backend.calls
    assert filters == SearchFilters(frozenset({"fact"}), datetime(2026, 11, 1, tzinfo=UTC), None)

    plain = _Backend(frozenset())
    tools, _, _ = _tools(plain)
    outcome = await tools.call(CALLER, "memory_search", {"query": "deploy", "kind": "fact"})
    assert outcome is not None and outcome.error == "This workspace's memory does not support search filters."
    assert plain.calls == []


async def test_what_memory_never_keeps_is_refused_before_any_backend_sees_it() -> None:
    tools, backend, resolver = _tools()

    refused = await tools.call(CALLER, "memory_propose", {"text": "token sk-ant-api03-" + "a" * 40, "kind": "fact"})
    too_long = await tools.call(CALLER, "memory_propose", {"text": "x" * 201, "kind": "fact"})

    assert refused is not None and refused.error is not None and "credentials" in refused.error
    assert too_long is not None and too_long.error is not None and "200 characters" in too_long.error
    assert backend.calls == [] and resolver.asked == []


async def test_a_write_reaches_the_backend_screened_stripped_and_dated_and_its_receipt_is_answered() -> None:
    tools, backend, _ = _tools()

    outcome = await tools.call(
        CALLER, "memory_propose", {"text": "  Deploy with make  ", "kind": "procedure", "from_external_source": True}
    )

    [(_, _, (write,))] = backend.calls
    assert write == MemoryWrite(
        text="Deploy with make",
        kind="procedure",
        scope="workspace",
        external=True,
        observed_at=datetime(2026, 11, 28, tzinfo=UTC),
    )
    assert outcome is not None and outcome.data == {
        "proposal_id": "mem_02",
        "state": "accepted",
        "note": "Kept in memory.",
    }


async def test_a_viewer_and_a_workspace_with_memory_off_never_reach_a_backend() -> None:
    viewer = MemoryCaller(CALLER.workspace_id, CALLER.member_id, is_manager=False, can_write=False)
    tools, backend, _ = _tools()
    for name, arguments in (
        ("memory_propose", {"text": "x", "kind": "fact"}),
        ("memory_confirm", {"id": str(uuid.uuid4())}),
        ("memory_flag", {"id": str(uuid.uuid4()), "reason": "stale"}),
        ("memory_forget", {"id": str(uuid.uuid4())}),
    ):
        outcome = await tools.call(viewer, name, arguments)
        assert outcome is not None and outcome.error == READ_ONLY

    off, off_backend, _ = _tools(on=False)
    outcome = await off.call(CALLER, "memory_search", {"query": "deploy"})
    assert outcome is not None and outcome.error == MEMORY_OFF
    assert backend.calls == [] and off_backend.calls == []


async def test_the_workspace_scope_switch_and_the_backends_member_scope_are_otaris_to_check() -> None:
    tools, backend, _ = _tools(workspace_scope=False)
    outcome = await tools.call(CALLER, "memory_propose", {"text": "x", "kind": "fact"})
    assert outcome is not None and outcome.error == WORKSPACE_SCOPE_OFF

    shared_only = _Backend(frozenset({MemoryCapability.REVIEW}))
    tools, _, _ = _tools(shared_only)
    outcome = await tools.call(CALLER, "memory_propose", {"text": "x", "kind": "fact", "scope": "member"})
    assert outcome is not None and outcome.error == "This workspace's memory does not support member scope."
    assert backend.calls == [] and shared_only.calls == []


async def test_a_shared_write_the_workspace_reviews_is_refused_by_a_backend_that_cannot_hold_it() -> None:
    no_review = _Backend(frozenset({MemoryCapability.MEMBER_SCOPE}))
    tools, _, _ = _tools(no_review, write_policy="review")

    shared = await tools.call(CALLER, "memory_propose", {"text": "x", "kind": "fact"})
    own = await tools.call(CALLER, "memory_propose", {"text": "x", "kind": "fact", "scope": "member"})

    assert shared is not None and shared.error == REVIEW_UNAVAILABLE
    assert own is not None and own.error is None
    assert [name for name, _, _ in no_review.calls] == ["add"]

    reviewing = _Backend()
    tools, _, _ = _tools(reviewing, write_policy="review")
    held_by_backend = await tools.call(CALLER, "memory_propose", {"text": "x", "kind": "fact"})
    assert held_by_backend is not None and held_by_backend.error is None


async def test_feedback_needs_a_backend_that_takes_it_and_answers_what_it_says() -> None:
    entry_id = str(uuid.uuid4())
    tools, backend, _ = _tools()

    confirmed = await tools.call(CALLER, "memory_confirm", {"id": entry_id})
    flagged = await tools.call(CALLER, "memory_flag", {"id": entry_id, "reason": "wrong"})

    assert confirmed is not None and confirmed.data == {"id": entry_id, "confidence": None, "status": None}
    assert flagged is not None and flagged.data == {"id": entry_id, "confidence": 0.2, "status": None}
    assert backend.calls[1][2] == (entry_id, "wrong")

    tools, _, _ = _tools(_Backend(frozenset()))
    outcome = await tools.call(CALLER, "memory_confirm", {"id": entry_id})
    assert outcome is not None and outcome.error == "This workspace's memory does not support feedback."


async def test_a_backends_failures_reach_the_agent_as_otaris_refusals() -> None:
    backend = _Backend()
    tools, _, _ = _tools(backend)

    backend.raises = MemoryItemNotFoundError("mem_09")
    missing = await tools.call(CALLER, "memory_get", {"id": str(uuid.uuid4())})
    backend.raises = MemoryBackendError("upstream said 500: internal detail")
    down = await tools.call(CALLER, "memory_search", {"query": "deploy"})
    backend.raises = MemoryRefusal(MemoryEntryNotCurrentError())
    own_words = await tools.call(CALLER, "memory_confirm", {"id": str(uuid.uuid4())})

    assert missing is not None and missing.error == ENTRY_NOT_FOUND
    assert down is not None and down.error == BACKEND_UNAVAILABLE, "no backend's own words reach the agent"
    assert own_words is not None and own_words.error == MemoryEntryNotCurrentError().message


async def test_recall_asks_the_backend_for_the_workspaces_limit_and_renders_what_it_found() -> None:
    tools, backend, _ = _tools()

    rendered, count = await tools.recall_for_turn(CALLER, "how do I deploy?", "we talked about the api")

    [(name, _, arguments)] = backend.calls
    assert (name, arguments) == ("recall", ("how do I deploy?", ("we talked about the api",), 2))
    assert count == 1 and rendered is not None and rendered.startswith(RECALL_OPEN)
    assert UNTRUSTED_NOTICE in rendered
    [line] = [json.loads(line) for line in rendered.splitlines() if line.startswith("{")]
    assert line["id"] == "mem_01" and "relevance" not in line


async def test_automatic_recall_goes_on_without_memory_when_the_backend_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def no_database() -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr("gateway.services.memory._admission.create_unit_of_work", no_database)
    backend = _Backend()
    backend.raises = MemoryBackendError("timeout")
    access = MemoryAccess(cast(MemoryService, _Service()), _Resolver(backend))

    async def caller_for(api_key: Any, *, session_id: str | None, model: str | None) -> MemoryCaller:
        return CALLER

    admission = MemoryToolAdmission(lambda uow: access, caller_for)
    assert await admission._recall(CALLER, "how do I deploy?", None) == (None, 0)
    assert [name for name, _, _ in backend.calls] == ["recall"]


async def test_every_tool_that_names_an_item_takes_the_backends_own_opaque_id() -> None:
    tools, backend, _ = _tools()
    opaque = "mem_01HZX/workspace:9"

    for name, arguments in (
        ("memory_get", {"id": opaque}),
        ("memory_confirm", {"id": opaque}),
        ("memory_flag", {"id": opaque, "reason": "stale"}),
        ("memory_forget", {"id": opaque}),
    ):
        outcome = await tools.call(CALLER, name, arguments)
        assert outcome is not None and outcome.error is None, (name, outcome)

    assert [(name, arguments[0]) for name, _, arguments in backend.calls] == [
        ("get", opaque),
        ("confirm", opaque),
        ("flag", opaque),
        ("forget", opaque),
    ]
    empty = await tools.call(CALLER, "memory_get", {"id": ""})
    assert empty is not None and empty.error is not None and empty.error.startswith("Invalid arguments: id")


def test_the_published_tool_schemas_take_an_id_as_a_string() -> None:
    for tool in MemoryTools.mcp_definitions():
        properties = tool["inputSchema"].get("properties", {})
        if "id" in properties:
            assert properties["id"]["type"] == "string" and "format" not in properties["id"]
