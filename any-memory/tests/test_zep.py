"""The zep provider: owners as Zep users, facts as edges of their graphs, and what it declares."""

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
GRAPHS = {MEMBER: "g-member", WORKSPACE: "g-workspace"}
Make = Callable[..., tuple[AnyMemory, Recorder]]
Route = Callable[[httpx.Request], httpx.Response]


def _edge(edge_id: str, graph: str, score: float | None = 0.5, **extra: Any) -> dict[str, Any]:
    return {
        "uuid": edge_id,
        "fact": f"fact {edge_id}",
        "name": "RELATES_TO",
        "graph_uuid": graph,
        "created_at": "2026-12-01T10:00:00Z",
        "valid_at": "2026-11-27T23:30:00-05:00",
        **({} if score is None else {"score": score}),
        **extra,
    }


def _zep(graphs: dict[str, str] | None = None, **routes: Route) -> Route:
    """A Zep project whose users are ``graphs``; a route not given answers 500."""
    known = dict(GRAPHS if graphs is None else graphs)

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v4")
        if path == "/graphs/lookup":
            graph = known.get(json.loads(request.content)["user_id"])
            if graph is None:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "no such user"}})
            return httpx.Response(200, json={"uuid": graph, "type": "user", "user_uuid": "u"})
        for name, route in routes.items():
            if name in path:
                return route(request)
        return httpx.Response(500)

    return answer


def _make(make_provider: Make, answer: Route) -> tuple[AnyMemory, Recorder]:
    return make_provider("zep", answer, api_key="z-key", api_base="https://api.getzep.com")


def test_it_declares_member_scope_and_needs_a_key() -> None:
    assert AnyMemory.get_provider_metadata("zep").capabilities == frozenset({Capability.MEMBER_SCOPE})
    with pytest.raises(MissingSettingError):
        AnyMemory.create("zep", api_base="https://api.getzep.com")


@pytest.mark.asyncio
async def test_search_reads_each_owners_graph_and_merges_by_score(make_provider: Make) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        if "/g-member/" in request.url.path:
            return httpx.Response(200, json={"items": [_edge("e-m", "g-member", 0.4)]})
        return httpx.Response(200, json={"items": [_edge("e-w", "g-workspace", 0.9)]})

    memory, sent = _make(make_provider, _zep(search=search))
    items = await memory.search(CTX, "deploys", limit=3)
    assert [(item.id, item.scope, item.relevance) for item in items] == [
        ("e-w", "workspace", 0.9),
        ("e-m", "member", 0.4),
    ]
    assert items[0].text == "fact e-w" and items[0].kind == "fact"
    assert items[0].observed_on is not None and items[0].observed_on.isoformat() == "2026-11-28"
    assert items[0].recorded_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    lookups = [json.loads(r.content)["user_id"] for r in sent.requests if r.url.path.endswith("/lookup")]
    assert sorted(lookups) == sorted([MEMBER, WORKSPACE])
    searches = [r for r in sent.requests if r.url.path.endswith("/search/edges")]
    assert {r.url.path for r in searches} == {
        "/api/v4/graphs/g-member/search/edges",
        "/api/v4/graphs/g-workspace/search/edges",
    }
    assert {r.url.params["page_size"] for r in searches} == {"3"}
    assert json.loads(searches[0].content) == {"query": "deploys"}
    assert sent.requests[0].headers["Authorization"] == "Api-Key z-key"


@pytest.mark.asyncio
async def test_superseded_and_no_longer_true_facts_are_left_out(make_provider: Make) -> None:
    edges = [
        _edge("current", "g-workspace"),
        _edge("superseded", "g-workspace", expired_at="2026-12-02T00:00:00Z"),
        _edge("ended", "g-workspace", invalid_at="2026-12-01T00:00:00Z"),
        _edge("ends-later", "g-workspace", invalid_at="2999-01-01T00:00:00Z"),
    ]
    memory, _ = _make(make_provider, _zep(search=lambda r: httpx.Response(200, json={"items": edges})))
    items = await memory.search(Context(workspace_id="ws-1"), "q", limit=10)
    assert [item.id for item in items] == ["current", "ends-later"]


@pytest.mark.asyncio
async def test_an_owner_with_no_user_yet_has_no_memory(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _zep(graphs={}))
    assert await memory.recall(CTX, "turn", ["earlier"], limit=3) == []
    assert all(r.url.path.endswith("/lookup") for r in sent.requests)


@pytest.mark.asyncio
async def test_without_sharing_only_the_members_graph_is_read(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _zep(search=lambda r: httpx.Response(200, json={"items": []})))
    await memory.search(CTX.model_copy(update={"shares": False}), "q", limit=1)
    assert [json.loads(r.content)["user_id"] for r in sent.requests if r.url.path.endswith("/lookup")] == [MEMBER]


@pytest.mark.asyncio
async def test_add_is_an_episode_on_the_owners_graph_and_pending(make_provider: Make) -> None:
    episode = {"episode": {"uuid": "ep-1", "processed": False}, "task": {"uuid": "t", "status": "pending"}}
    memory, sent = _make(make_provider, _zep(episodes=lambda r: httpx.Response(202, json=episode)))
    write = Write(
        text="We deploy on Thursdays.",
        kind="decision",
        scope="workspace",
        external=True,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
    )
    receipt = await memory.add(CTX, write)
    assert (receipt.state, receipt.id) == ("pending", None)
    assert sent.paths()[-1] == "/api/v4/graphs/g-workspace/episodes"
    assert sent.body() == {
        "data": "We deploy on Thursdays.",
        "type": "text",
        "reference_time": "2026-11-27T09:30:00+00:00",
        "source_description": "fetched by an agent",
    }


@pytest.mark.asyncio
async def test_a_first_write_creates_the_owners_user(make_provider: Make) -> None:
    created = {"uuid": "user-1", "user_id": MEMBER, "graph_uuid": "g-new"}
    memory, sent = _make(
        make_provider,
        _zep(
            graphs={},
            users=lambda r: httpx.Response(201, json=created),
            episodes=lambda r: httpx.Response(202, json={}),
        ),
    )
    write = Write(text="Prefers dark mode", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    assert (await memory.add(CTX, write)).state == "pending"
    assert sent.paths() == ["/api/v4/graphs/lookup", "/api/v4/users", "/api/v4/graphs/g-new/episodes"]
    assert sent.body(1) == {"user_id": MEMBER, "metadata": {"source": "otari"}}


@pytest.mark.asyncio
async def test_a_user_created_meanwhile_is_looked_up_again(make_provider: Make) -> None:
    lookups = iter([httpx.Response(404, json={}), httpx.Response(200, json={"uuid": "g-raced"})])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/lookup"):
            return next(lookups)
        if request.url.path.endswith("/users"):
            return httpx.Response(409, json={"error": {"code": "user_exists"}})
        return httpx.Response(202, json={})

    memory, sent = _make(make_provider, answer)
    write = Write(text="x", kind="fact", scope="workspace", external=False, observed_at=datetime.now(UTC))
    await memory.add(CTX, write)
    assert sent.paths()[-1] == "/api/v4/graphs/g-raced/episodes"


@pytest.mark.asyncio
async def test_a_member_write_with_no_member_is_refused(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _zep())
    write = Write(text="x", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    with pytest.raises(ProviderError) as raised:
        await memory.add(Context(workspace_id="ws-1"), write)
    assert raised.value.tag == "member_required" and not sent.requests


def _edges(found: dict[str, dict[str, Any]]) -> Route:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(202, json={"task": {"uuid": "t", "status": "pending"}})
        graph, edge_id = request.url.path.split("/")[4], request.url.path.split("/")[6]
        edge = found.get(edge_id)
        if edge is None or edge["graph_uuid"] != graph:
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        return httpx.Response(200, json=edge)

    return answer


@pytest.mark.asyncio
async def test_get_finds_the_edge_in_a_graph_the_member_may_see(make_provider: Make) -> None:
    found = {"e-w": _edge("e-w", "g-workspace", None), "e-x": _edge("e-x", "g-elsewhere", None)}
    memory, sent = _make(make_provider, _zep(edges=_edges(found)))
    got = await memory.get(CTX, "e-w")
    assert (got.item.id, got.item.scope, got.versions) == ("e-w", "workspace", ())
    assert "/api/v4/graphs/g-member/edges/e-w" in sent.paths()
    for hidden in ("e-x", "missing"):
        with pytest.raises(ItemNotFoundError):
            await memory.get(CTX, hidden)
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX.model_copy(update={"shares": False}), "e-w")


@pytest.mark.asyncio
async def test_forget_deletes_the_edge_and_only_a_manager_a_workspace_fact(make_provider: Make) -> None:
    found = {"e-m": _edge("e-m", "g-member", None), "e-w": _edge("e-w", "g-workspace", None)}
    memory, sent = _make(make_provider, _zep(edges=_edges(found)))
    assert await memory.forget(CTX, "e-m") == 1
    assert (sent.requests[-1].method, sent.requests[-1].url.path) == ("DELETE", "/api/v4/graphs/g-member/edges/e-m")
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "e-w")
    assert sent.requests[-1].method == "GET"
    assert await memory.forget(CTX.model_copy(update={"manages_workspace": True}), "e-w") == 1
    assert sent.requests[-1].url.path == "/api/v4/graphs/g-workspace/edges/e-w"


@pytest.mark.asyncio
async def test_feedback_and_filters_are_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, _zep())
    with pytest.raises(CapabilityNotSupportedError):
        await memory.confirm(CTX, "e")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.flag(CTX, "e", "stale")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(since=datetime(2026, 1, 1, tzinfo=UTC)))
    assert not sent.requests


@pytest.mark.asyncio
async def test_erase_deletes_the_workspaces_users_across_pages(make_provider: Make) -> None:
    pages = {
        None: {
            "items": [
                {"uuid": "u1", "user_id": "otari:ws-1:workspace"},
                {"uuid": "u2", "user_id": "otari:ws-10:workspace"},
            ],
            "next_cursor": "c2",
        },
        "c2": {"items": [{"uuid": "u3", "user_id": "otari:ws-1:mem-1"}]},
    }

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/users/list"):
            return httpx.Response(200, json=pages[request.url.params.get("cursor")])
        return httpx.Response(202, json={"task": {"uuid": "t"}})

    memory, sent = _make(make_provider, answer)
    await memory.erase("ws-1")
    assert json.loads(sent.requests[0].content) == {"search": "otari:ws-1:"}
    deleted = [r.url.path for r in sent.requests if r.method == "DELETE"]
    assert deleted == ["/api/v4/users/u1", "/api/v4/users/u3"]


@pytest.mark.asyncio
async def test_errors_carry_zeps_code_and_never_its_message(make_provider: Make) -> None:
    refused = httpx.Response(401, json={"error": {"code": "unauthorized", "message": "bad key text"}})
    memory, _ = _make(make_provider, lambda r: refused)
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert (raised.value.status, raised.value.tag) == (401, "unauthorized")
    assert "bad key" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edge",
    [
        {"fact": "no id", "created_at": "2026-11-27T00:00:00Z"},
        {"uuid": "a", "fact": 3},
        {"uuid": "a", "fact": "bad date", "created_at": "yesterday"},
        {"uuid": "a", "fact": "bad end", "invalid_at": 7},
        {"uuid": "a", "fact": "bad score", "score": "high"},
    ],
)
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make, edge: dict[str, Any]) -> None:
    memory, _ = _make(make_provider, _zep(search=lambda r: httpx.Response(200, json={"items": [edge]})))
    with pytest.raises(ProviderError) as raised:
        await memory.search(Context(workspace_id="ws-1"), "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_probe_lists_one_user_with_the_key(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"items": []}))
    assert await memory.capabilities() == frozenset({Capability.MEMBER_SCOPE}) and not sent.requests
    assert await memory.probe() == frozenset({Capability.MEMBER_SCOPE})
    assert sent.paths() == ["/api/v4/users/list"] and sent.requests[0].url.params["page_size"] == "1"
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, text="<html>"))
    with pytest.raises(ProviderError) as broken:
        await memory.probe()
    assert broken.value.tag == "invalid_response"
