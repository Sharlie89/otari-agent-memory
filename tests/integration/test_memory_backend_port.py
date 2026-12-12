"""What serves memory is the backend the container resolves for the workspace: tools and recall go through the port."""

import uuid
from collections.abc import Callable, Generator, Sequence
from datetime import date
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from gateway.container import Container
from gateway.core.unit_of_work import UnitOfWork
from gateway.exceptions.memory_exceptions import ENTRY_NOT_FOUND
from gateway.models.memory import MemoryProposal
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryCapability,
    MemoryContext,
    MemoryFlagReason,
    MemoryItem,
    MemoryItemWithHistory,
    MemoryWrite,
    SearchFilters,
    WriteReceipt,
)
from gateway.ports.memory_backend_resolver_port import MemoryBackendResolver
from gateway.services.memory._tools import RECALL_OPEN

from .test_memory_mcp import _call, _key
from .test_memory_mcp import memory_client as memory_client  # noqa: F401 - the fixture, used by name
from .test_memory_tool_loop import _chat, _completion, _offered, _provider, _switches

ELSEWHERE = "Kept by another company's memory: deploy on Tuesdays"


class _Backend:
    """Another company's memory service, as far as the port shows it."""

    name = "elsewhere"
    capabilities = frozenset(MemoryCapability)

    def __init__(self) -> None:
        self.calls: list[tuple[str, MemoryContext, tuple[Any, ...]]] = []

    def _item(self) -> MemoryItem:
        return MemoryItem(id="ext-1", text=ELSEWHERE, kind="fact", scope="workspace", observed_on=date(2026, 11, 2))

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        self.calls.append(("recall", ctx, (turn, tuple(context), limit)))
        return [self._item()]

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        self.calls.append(("search", ctx, (query, limit, filters)))
        return [self._item()]

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        self.calls.append(("get", ctx, (item_id,)))
        return MemoryItemWithHistory(self._item())

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        self.calls.append(("add", ctx, (write,)))
        return WriteReceipt(state="accepted", id="ext-2")

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        self.calls.append(("forget", ctx, (item_id,)))
        return 1

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt | None:
        self.calls.append(("confirm", ctx, (item_id,)))
        return None

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        self.calls.append(("flag", ctx, (item_id, reason)))
        return None

    async def erase(self, workspace_id: uuid.UUID) -> None:
        return None


class _Resolver:
    def __init__(self, backend: MemoryBackend) -> None:
        self._backend = backend

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        return self._backend


@pytest.fixture
def elsewhere(memory_client: TestClient) -> Generator[_Backend]:
    """The app's container resolving every workspace's memory to a backend that is not Otari's own."""
    backend = _Backend()
    container: Container = cast(FastAPI, memory_client.app).state.container

    def resolver(session: AsyncSession | None, uow: UnitOfWork | None) -> MemoryBackendResolver:
        return _Resolver(backend)

    container.bind_with_unit_of_work(MemoryBackendResolver, resolver)
    yield backend


def _proposals(db_session_factory: Callable[[], Session]) -> int:
    with db_session_factory() as session:
        return session.scalar(select(func.count()).select_from(MemoryProposal)) or 0


def test_the_mcp_tools_run_on_the_backend_the_container_resolves(
    memory_client: TestClient,
    elsewhere: _Backend,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)

    found = _call(memory_client, headers, "memory_search", query="when do we deploy?")
    proposed = _call(memory_client, headers, "memory_propose", text="Deploys freeze on Fridays", kind="decision")
    refused = _call(memory_client, headers, "memory_propose", text="password=hunter2hunter2", kind="fact")

    [result] = found["structuredContent"]["results"]
    assert result["id"] == "ext-1" and result["text"] == ELSEWHERE
    assert proposed["structuredContent"] == {"proposal_id": "ext-2", "state": "accepted", "note": "Kept in memory."}
    assert refused["isError"] is True, "Otari screens a write before any backend sees it"
    assert [name for name, _, _ in elsewhere.calls] == ["search", "add"]
    assert _proposals(db_session_factory) == 0, "nothing reached Otari's own memory"


def test_automatic_recall_and_the_tool_loop_run_on_the_resolved_backend(
    memory_client: TestClient,
    elsewhere: _Backend,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, auto_recall=True, recall_max_entries=2)
    search = ("memory_search", {"query": "deploy"})

    with _provider(_completion(search), _completion(None)) as sent:
        response = _chat(
            memory_client,
            headers,
            messages=[{"role": "user", "content": "how do I deploy?"}],
            tools=[{"type": "otari_memory"}],
        )

    assert response.status_code == 200, response.text
    assert response.headers["Otari-Memory-Recalled"] == "1"
    [asked] = [message for message in sent[0]["messages"] if message.get("role") == "user"]
    assert RECALL_OPEN in str(asked["content"]) and ELSEWHERE in str(asked["content"])
    assert "memory_search" in _offered(sent[0])
    [tool_result] = [message for message in sent[1]["messages"] if message.get("role") == "tool"]
    assert ELSEWHERE in tool_result["content"]
    (recall_name, ctx, recall_arguments), (search_name, _, _) = elsewhere.calls
    assert (recall_name, search_name) == ("recall", "search")
    assert recall_arguments == ("how do I deploy?", (), 2)
    assert ctx.member_id is not None and ctx.can_write and ctx.shares


def test_a_backend_whose_ids_are_not_uuids_gets_every_tool(
    memory_client: TestClient,
    elsewhere: _Backend,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)

    got = _call(memory_client, headers, "memory_get", id="ext-1")
    confirmed = _call(memory_client, headers, "memory_confirm", id="ext-1")
    flagged = _call(memory_client, headers, "memory_flag", id="ext-1", reason="wrong")
    forgotten = _call(memory_client, headers, "memory_forget", id="ext-1")

    assert got["structuredContent"]["entry"]["id"] == "ext-1"
    assert confirmed["structuredContent"]["id"] == flagged["structuredContent"]["id"] == "ext-1"
    assert forgotten["structuredContent"] == {"id": "ext-1", "versions_deleted": 1}
    assert [(name, arguments[0]) for name, _, arguments in elsewhere.calls] == [
        ("get", "ext-1"),
        ("confirm", "ext-1"),
        ("flag", "ext-1"),
        ("get", "ext-1"),
        ("forget", "ext-1"),
    ]


def test_otaris_own_memory_reads_an_id_that_is_no_uuid_as_no_entry(
    memory_client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)

    for tool, arguments in (
        ("memory_get", {}),
        ("memory_confirm", {}),
        ("memory_flag", {"reason": "stale"}),
        ("memory_forget", {}),
    ):
        answer = _call(memory_client, headers, tool, id="ext-1", **arguments)
        assert answer["isError"] is True and answer["content"][0]["text"] == ENTRY_NOT_FOUND, tool
