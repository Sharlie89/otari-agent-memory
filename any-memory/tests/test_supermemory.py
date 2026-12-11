"""The supermemory provider: how Otari's tenancy maps onto Supermemory's namespaces, and what it declares."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from _any_memory_recorder import Recorder

from any_memory import (
    AnyMemory,
    Capability,
    CapabilityNotSupportedError,
    Context,
    ItemNotFoundError,
    MissingSettingError,
    ProviderError,
    SearchFilters,
    Write,
)

CTX = Context(workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1")
MEMBER = "otari:ws-1:mem-1"
WORKSPACE = "otari:ws-1:workspace"
Make = Callable[..., tuple[AnyMemory, Recorder]]


def _memory(memory_id: str, similarity: float | None = 0.5, **extra: Any) -> dict[str, Any]:
    return {
        "id": memory_id,
        "memory": f"memory {memory_id}",
        "metadata": {"otari_kind": "decision"},
        "isLatest": True,
        "isInference": False,
        "system": {"createdAt": "2026-11-27T23:30:00-05:00", "updatedAt": "2026-12-01T10:00:00Z"},
        **({} if similarity is None else {"similarity": similarity}),
        **extra,
    }


def _make(make_provider: Make, answer: Callable[[httpx.Request], httpx.Response]) -> tuple[AnyMemory, Recorder]:
    return make_provider("supermemory", answer, api_key="sm-key", api_base="https://api.supermemory.ai")


def _namespace_of(request: httpx.Request) -> str:
    return request.url.path.split("/")[2]


def test_it_declares_member_scope_and_needs_a_key() -> None:
    metadata = AnyMemory.get_provider_metadata("supermemory")
    assert metadata.capabilities == frozenset({Capability.MEMBER_SCOPE})
    assert metadata.requires_api_key and metadata.settings == ()
    with pytest.raises(MissingSettingError):
        AnyMemory.create("supermemory", api_base="https://api.supermemory.ai")


@pytest.mark.asyncio
async def test_search_asks_each_namespace_the_member_may_see_and_merges_by_similarity(make_provider: Make) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        if _namespace_of(request) == MEMBER:
            return httpx.Response(200, json={"results": [_memory("m-1", 0.4)], "searchTime": 3})
        results = [_memory("w-1", 0.9), _memory("w-2", 0.1)]
        return httpx.Response(200, json={"results": results, "searchTime": 4})

    memory, sent = _make(make_provider, search)
    items = await memory.search(CTX, "deploys", limit=2)
    assert [(item.id, item.scope) for item in items] == [("w-1", "workspace"), ("m-1", "member")]
    assert items[0].text == "memory w-1" and items[0].kind == "decision" and items[0].relevance == 0.9
    assert items[0].observed_on is not None and items[0].observed_on.isoformat() == "2026-11-28"
    assert items[0].recorded_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert sorted(sent.paths()) == [f"/ns/{MEMBER}/search", f"/ns/{WORKSPACE}/search"]
    assert sent.requests[0].headers["Authorization"] == "Bearer sm-key"
    assert sent.body() == {"query": "deploys", "searchMode": "memories", "limit": 2}


@pytest.mark.asyncio
async def test_without_sharing_only_the_members_own_namespace_is_asked(make_provider: Make) -> None:
    empty = httpx.Response(200, json={"results": [], "searchTime": 1})
    memory, sent = _make(make_provider, lambda r: empty)
    await memory.recall(CTX.model_copy(update={"shares": False}), "turn", ["earlier"], limit=3)
    assert sent.paths() == [f"/ns/{MEMBER}/search"]
    await memory.search(Context(workspace_id="ws-2"), "q", limit=1)
    assert sent.paths()[-1] == "/ns/otari:ws-2:workspace/search"


@pytest.mark.asyncio
async def test_a_namespace_that_does_not_exist_yet_holds_no_memory(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(404, json={"error": "Namespace not found"}))
    assert await memory.search(CTX, "q", limit=1) == []


@pytest.mark.asyncio
async def test_an_unknown_kind_reads_as_a_fact_and_a_chunk_is_left_out(make_provider: Make) -> None:
    results = [_memory("w-1", metadata={"otari_kind": "rumor"}), {"id": "c-1", "chunk": "a passage"}]
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json={"results": results, "searchTime": 1}))
    items = await memory.search(Context(workspace_id="ws-1"), "q", limit=2)
    assert [(item.id, item.kind) for item in items] == [("w-1", "fact")]


@pytest.mark.asyncio
async def test_add_posts_a_document_to_the_owners_namespace_and_answers_pending(make_provider: Make) -> None:
    queued = httpx.Response(200, json={"id": "doc-1", "status": "queued"})
    memory, sent = _make(make_provider, lambda r: queued)
    write = Write(
        text="We deploy on Thursdays.",
        kind="decision",
        scope="workspace",
        external=True,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
    )
    receipt = await memory.add(CTX, write)
    assert (receipt.state, receipt.id) == ("pending", None)
    assert sent.paths() == [f"/ns/{WORKSPACE}/document"]
    assert sent.body() == {
        "content": "We deploy on Thursdays.",
        "taskType": "memory",
        "date": "2026-11-27T09:30:00+00:00",
        "metadata": {"otari_kind": "decision", "otari_external": True},
    }


@pytest.mark.asyncio
async def test_an_idempotency_key_names_the_document_and_a_finished_one_is_accepted(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"id": "doc-1", "status": "done"}))
    write = Write(
        text="Prefers dark mode",
        kind="fact",
        scope="member",
        external=False,
        observed_at=datetime.now(UTC),
        idempotency_key="11111111-1111-4111-8111-111111111111",
    )
    receipt = await memory.add(CTX, write)
    assert receipt.state == "accepted"
    assert sent.paths() == [f"/ns/{MEMBER}/document"]
    assert sent.body()["id"] == "otari-11111111-1111-4111-8111-111111111111"


@pytest.mark.asyncio
async def test_a_member_write_needs_a_member_and_a_failed_document_is_an_error(make_provider: Make) -> None:
    write = Write(text="x", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"id": "d", "status": "failed"}))
    with pytest.raises(ProviderError) as raised:
        await memory.add(Context(workspace_id="ws-1"), write)
    assert raised.value.tag == "member_required" and not sent.requests
    with pytest.raises(ProviderError) as failed:
        await memory.add(CTX, write)
    assert failed.value.tag == "write_failed"


@pytest.mark.asyncio
async def test_get_tries_each_namespace_the_member_may_see(make_provider: Make) -> None:
    def get(request: httpx.Request) -> httpx.Response:
        held = {MEMBER: "m-1", WORKSPACE: "w-1"}.get(_namespace_of(request))
        if request.url.path.endswith(f"/memories/{held}"):
            return httpx.Response(200, json=_memory(str(held), None))
        return httpx.Response(404, json={"error": "Memory not found"})

    memory, sent = _make(make_provider, get)
    got = await memory.get(CTX, "m-1")
    assert (got.item.id, got.item.scope, got.item.relevance, got.versions) == ("m-1", "member", None, ())
    assert sent.paths() == [f"/ns/{MEMBER}/memories/m-1"]
    workspace = await memory.get(CTX, "w-1")
    assert workspace.item.scope == "workspace"
    assert sent.paths()[-2:] == [f"/ns/{MEMBER}/memories/w-1", f"/ns/{WORKSPACE}/memories/w-1"]
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX.model_copy(update={"shares": False}), "w-1")
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "other")


@pytest.mark.asyncio
async def test_a_forgotten_memory_is_not_found(make_provider: Make) -> None:
    forgotten = _memory("m-1", None, isForgotten=True)
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json=forgotten))
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "m-1")


@pytest.mark.asyncio
async def test_forget_takes_the_memory_out_of_recall_and_only_a_manager_a_workspace_one(make_provider: Make) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            ids = json.loads(request.content)["ids"]
            return httpx.Response(200, json={"count": 1, "errors": [], "matches": [{"id": ids[0], "memory": "m"}]})
        held = {MEMBER: "m-1", WORKSPACE: "w-1"}.get(_namespace_of(request))
        if request.url.path.endswith(f"/memories/{held}"):
            return httpx.Response(200, json=_memory(str(held), None))
        return httpx.Response(404, json={"error": "Memory not found"})

    memory, sent = _make(make_provider, answer)
    assert await memory.forget(CTX, "m-1") == 1
    assert [(r.method, r.url.path) for r in sent.requests] == [
        ("GET", f"/ns/{MEMBER}/memories/m-1"),
        ("DELETE", f"/ns/{MEMBER}/memories"),
    ]
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "w-1")
    assert sent.requests[-1].method == "GET"
    assert await memory.forget(CTX.model_copy(update={"manages_workspace": True}), "w-1") == 1
    assert (sent.requests[-1].method, sent.requests[-1].url.path) == ("DELETE", f"/ns/{WORKSPACE}/memories")
    assert sent.body() == {"ids": ["w-1"]}


@pytest.mark.asyncio
async def test_a_forget_that_matched_nothing_is_not_found(make_provider: Make) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200, json={"count": 0, "errors": [{"id": "m-1", "error": "gone"}], "matches": []})
        return httpx.Response(200, json=_memory("m-1", None))

    memory, _ = _make(make_provider, answer)
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "m-1")


@pytest.mark.asyncio
async def test_feedback_and_filters_are_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(500))
    with pytest.raises(CapabilityNotSupportedError):
        await memory.confirm(CTX, "m-1")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.flag(CTX, "m-1", "stale")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(since=datetime(2026, 1, 1, tzinfo=UTC)))
    assert not sent.requests


@pytest.mark.asyncio
async def test_erase_deletes_the_workspaces_namespaces_and_leaves_another_workspaces(make_provider: Make) -> None:
    listed = [
        {"id": "n-1", "namespace": WORKSPACE, "documentCount": 1, "memoryCount": 1, "description": None},
        {"id": "n-2", "namespace": MEMBER, "documentCount": 1, "memoryCount": 1, "description": None},
        {"id": "n-3", "namespace": "otari:ws-10:workspace", "documentCount": 1, "memoryCount": 0, "description": None},
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            page = {"currentPage": 1, "totalItems": 3, "totalPages": 1}
            return httpx.Response(200, json={"namespaces": listed, "pagination": page})
        return httpx.Response(200, json={"status": "deleted", "namespace": _namespace_of(request)})

    memory, sent = _make(make_provider, answer)
    await memory.erase("ws-1")
    assert str(sent.requests[0].url) == "https://api.supermemory.ai/ns?q=otari%3Aws-1%3A&limit=100&page=1"
    assert [(r.method, r.url.path) for r in sent.requests[1:]] == [
        ("DELETE", f"/ns/{WORKSPACE}"),
        ("DELETE", f"/ns/{MEMBER}"),
    ]


@pytest.mark.asyncio
async def test_erase_raises_when_more_pages_hold_the_workspace_than_it_reads(make_provider: Make) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            entry = {"id": "n", "namespace": f"{WORKSPACE}-{request.url.params['page']}"}
            page = {"currentPage": 1, "totalItems": 10_000, "totalPages": 100}
            return httpx.Response(200, json={"namespaces": [entry], "pagination": page})
        return httpx.Response(200, json={"status": "deleted"})

    memory, sent = _make(make_provider, answer)
    with pytest.raises(ProviderError) as raised:
        await memory.erase("ws-1")
    assert raised.value.tag == "erase_pending"
    assert len([r for r in sent.requests if r.method == "DELETE"]) == 20


@pytest.mark.asyncio
async def test_an_id_a_namespace_cannot_be_named_with_is_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(500))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws 1/../ws-2"), "q", limit=1)
    assert raised.value.tag == "unsupported_id" and not sent.requests
    with pytest.raises(ProviderError) as erasing:
        await memory.erase("ws 1")
    assert erasing.value.tag == "unsupported_id" and not sent.requests


@pytest.mark.asyncio
async def test_errors_carry_a_status_and_never_supermemorys_message(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(401, json={"error": "Invalid API key, see docs"}))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert (raised.value.status, raised.value.tag) == (401, "http_401")
    assert "Invalid" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"memory": "no id", "system": {"updatedAt": "2026-12-01T10:00:00Z"}},
        {"id": "a", "memory": 3, "system": {"updatedAt": "2026-12-01T10:00:00Z"}},
        {"id": "a", "memory": "no system"},
        {"id": "a", "memory": "no date", "system": {}},
        {"id": "a", "memory": "bad date", "system": {"updatedAt": "yesterday"}},
        {"id": "a", "memory": "bad score", "system": {"updatedAt": "2026-12-01T10:00:00Z"}, "similarity": "high"},
    ],
)
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make, result: dict[str, Any]) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json={"results": [result], "searchTime": 1}))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws-1"), "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_a_body_that_is_not_json_is_an_invalid_response(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, text="<html>"))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "invalid_response"


@pytest.mark.asyncio
async def test_probe_lists_one_namespace_with_the_key_and_capabilities_need_no_call(make_provider: Make) -> None:
    page = {"namespaces": [], "pagination": {"currentPage": 1, "totalItems": 0, "totalPages": 0}}
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json=page))
    declared = frozenset({Capability.MEMBER_SCOPE})
    assert await memory.capabilities() == declared and not sent.requests
    assert await memory.probe() == declared
    assert str(sent.requests[0].url) == "https://api.supermemory.ai/ns?limit=1"
    assert sent.requests[0].headers["Authorization"] == "Bearer sm-key"
    memory, _ = _make(make_provider, lambda r: httpx.Response(401, json={"error": "Unauthorized"}))
    with pytest.raises(ProviderError) as refused:
        await memory.probe()
    assert refused.value.tag == "http_401"
