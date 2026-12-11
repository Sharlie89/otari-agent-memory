"""The langgraph-store provider: owners as namespaces of a LangGraph store, and what it declares."""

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
    ProviderError,
    SearchFilters,
    Write,
)

CTX = Context(workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1")
MEMBER = ["otari", "ws-1", "members", "mem-1"]
WORKSPACE = ["otari", "ws-1", "workspace"]
Make = Callable[..., tuple[AnyMemory, Recorder]]
Route = Callable[[httpx.Request], httpx.Response]


def _stored(key: str, namespace: list[str], score: float | None = 0.5, **value: Any) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "key": key,
        "value": {"text": f"text {key}", "kind": "decision", "observed_at": "2026-11-27T23:30:00-05:00", **value},
        "created_at": "2026-12-01T09:00:00Z",
        "updated_at": "2026-12-01T10:00:00Z",
        **({} if score is None else {"score": score}),
    }


def _make(make_provider: Make, answer: Route, **kwargs: Any) -> tuple[AnyMemory, Recorder]:
    return make_provider("langgraph-store", answer, api_base="https://agent.example.com/", **kwargs)


def test_it_declares_member_scope_only_and_takes_no_key_by_requirement() -> None:
    metadata = AnyMemory.get_provider_metadata("langgraph-store")
    assert metadata.capabilities == frozenset({Capability.MEMBER_SCOPE}) and not metadata.requires_api_key


@pytest.mark.asyncio
async def test_search_reads_each_namespace_as_a_prefix_and_merges_by_score(make_provider: Make) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        prefix = json.loads(request.content)["namespace_prefix"]
        found = [_stored("m-1", MEMBER, 0.4)] if prefix == MEMBER else [_stored("w-1", WORKSPACE, 0.9)]
        return httpx.Response(200, json={"items": found})

    memory, sent = _make(make_provider, search, api_key="ls-key")
    items = await memory.search(CTX, "deploys", limit=3)
    assert [(item.id, item.scope, item.relevance) for item in items] == [
        ("w-1", "workspace", 0.9),
        ("m-1", "member", 0.4),
    ]
    assert items[0].text == "text w-1" and items[0].kind == "decision"
    assert items[0].observed_on is not None and items[0].observed_on.isoformat() == "2026-11-28"
    assert items[0].recorded_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert sent.paths() == ["/store/items/search", "/store/items/search"]
    assert sorted((json.loads(r.content) for r in sent.requests), key=lambda b: len(b["namespace_prefix"])) == [
        {"namespace_prefix": WORKSPACE, "query": "deploys", "limit": 3},
        {"namespace_prefix": MEMBER, "query": "deploys", "limit": 3},
    ]
    assert sent.requests[0].headers["X-Api-Key"] == "ls-key"


@pytest.mark.asyncio
async def test_without_sharing_only_the_members_namespace_is_read(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"items": []}))
    await memory.recall(CTX.model_copy(update={"shares": False}), "turn", ["earlier"], limit=2)
    assert [json.loads(r.content)["namespace_prefix"] for r in sent.requests] == [MEMBER]
    assert "X-Api-Key" not in sent.requests[0].headers


@pytest.mark.asyncio
async def test_add_puts_one_item_keyed_by_the_idempotency_key(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(204))
    write = Write(
        text="We deploy on Thursdays.",
        kind="decision",
        scope="workspace",
        external=True,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
        idempotency_key="5b6c1c36-7d3e-4c52-9f0b-0c3f1f6a9d11",
    )
    receipt = await memory.add(CTX, write)
    assert (receipt.state, receipt.id) == ("accepted", "5b6c1c36-7d3e-4c52-9f0b-0c3f1f6a9d11")
    assert sent.requests[0].method == "PUT" and sent.paths() == ["/store/items"]
    assert sent.body() == {
        "namespace": WORKSPACE,
        "key": "5b6c1c36-7d3e-4c52-9f0b-0c3f1f6a9d11",
        "value": {
            "text": "We deploy on Thursdays.",
            "kind": "decision",
            "external": True,
            "observed_at": "2026-11-27T09:30:00+00:00",
        },
        "index": ["text"],
    }


@pytest.mark.asyncio
async def test_a_member_write_goes_to_the_members_namespace_and_needs_one(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(204))
    write = Write(text="Prefers dark mode", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    receipt = await memory.add(CTX, write)
    assert sent.body()["namespace"] == MEMBER and receipt.id == sent.body()["key"]
    with pytest.raises(ProviderError) as raised:
        await memory.add(Context(workspace_id="ws-1"), write)
    assert raised.value.tag == "member_required" and len(sent.requests) == 1


def _store(found: dict[tuple[str, str], dict[str, Any]]) -> Route:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(204)
        stored = found.get((request.url.params["namespace"], request.url.params["key"]))
        return httpx.Response(200, json=stored) if stored else httpx.Response(404, json={"detail": "Item not found"})

    return answer


@pytest.mark.asyncio
async def test_get_looks_the_key_up_in_the_namespaces_the_member_may_see(make_provider: Make) -> None:
    found = {("otari.ws-1.workspace", "w-1"): _stored("w-1", WORKSPACE, None)}
    memory, sent = _make(make_provider, _store(found))
    got = await memory.get(CTX, "w-1")
    assert (got.item.id, got.item.scope, got.versions) == ("w-1", "workspace", ())
    assert [r.url.params["namespace"] for r in sent.requests] == ["otari.ws-1.members.mem-1", "otari.ws-1.workspace"]
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "elsewhere")
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX.model_copy(update={"shares": False}), "w-1")


@pytest.mark.asyncio
async def test_a_null_answer_is_not_found(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json=None))
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "k")


@pytest.mark.asyncio
async def test_forget_deletes_by_namespace_and_key_and_only_a_manager_a_workspace_item(make_provider: Make) -> None:
    found = {
        ("otari.ws-1.members.mem-1", "m-1"): _stored("m-1", MEMBER, None),
        ("otari.ws-1.workspace", "w-1"): _stored("w-1", WORKSPACE, None),
    }
    memory, sent = _make(make_provider, _store(found))
    assert await memory.forget(CTX, "m-1") == 1
    assert sent.requests[-1].method == "DELETE" and sent.body() == {"namespace": MEMBER, "key": "m-1"}
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "w-1")
    assert sent.requests[-1].method == "GET"
    assert await memory.forget(CTX.model_copy(update={"manages_workspace": True}), "w-1") == 1
    assert sent.body() == {"namespace": WORKSPACE, "key": "w-1"}


@pytest.mark.asyncio
async def test_feedback_and_filters_are_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(500))
    with pytest.raises(CapabilityNotSupportedError):
        await memory.confirm(CTX, "k")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.flag(CTX, "k", "stale")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(since=datetime(2026, 1, 1, tzinfo=UTC)))
    assert not sent.requests


@pytest.mark.asyncio
async def test_erase_deletes_the_workspaces_items_until_none_is_left(make_provider: Make) -> None:
    left = [_stored("w-1", WORKSPACE), _stored("m-1", MEMBER)]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            key = json.loads(request.content)["key"]
            left[:] = [item for item in left if item["key"] != key]
            return httpx.Response(204)
        return httpx.Response(200, json={"items": list(left)})

    memory, sent = _make(make_provider, answer)
    await memory.erase("ws-1")
    assert json.loads(sent.requests[0].content) == {"namespace_prefix": ["otari", "ws-1"], "limit": 100}
    assert [json.loads(r.content) for r in sent.requests if r.method == "DELETE"] == [
        {"namespace": WORKSPACE, "key": "w-1"},
        {"namespace": MEMBER, "key": "m-1"},
    ]
    assert not left


@pytest.mark.asyncio
async def test_erase_refuses_an_item_outside_the_workspace(make_provider: Make) -> None:
    stray = _stored("x", ["otari", "ws-2", "workspace"])
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"items": [stray]}))
    with pytest.raises(ProviderError) as raised:
        await memory.erase("ws-1")
    assert raised.value.tag == "unexpected_response"
    assert not [r for r in sent.requests if r.method == "DELETE"]


@pytest.mark.asyncio
async def test_errors_carry_a_status_and_never_the_servers_message(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(403, json={"detail": "Forbidden: secret detail"}))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert (raised.value.status, raised.value.tag) == (403, "http_403")
    assert "secret" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        {"namespace": WORKSPACE, "value": {"text": "no key"}},
        {"namespace": WORKSPACE, "key": "a", "value": {"note": "no text"}},
        {"namespace": WORKSPACE, "key": "a", "value": "not an object"},
        {"namespace": WORKSPACE, "key": "a", "value": {"text": "t"}, "updated_at": "yesterday"},
        {"namespace": WORKSPACE, "key": "a", "value": {"text": "t"}, "score": "high"},
    ],
)
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make, stored: dict[str, Any]) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json={"items": [stored]}))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws-1"), "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_probe_lists_one_namespace_and_capabilities_need_no_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json=[]), api_key="ls-key")
    assert await memory.capabilities() == frozenset({Capability.MEMBER_SCOPE}) and not sent.requests
    assert await memory.probe() == frozenset({Capability.MEMBER_SCOPE})
    assert sent.paths() == ["/store/namespaces"] and sent.body() == {"prefix": ["otari"], "limit": 1}
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, text="<html>"))
    with pytest.raises(ProviderError) as broken:
        await memory.probe()
    assert broken.value.tag == "invalid_response"
