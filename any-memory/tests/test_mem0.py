"""The mem0 provider: how Otari's tenancy maps onto Mem0's entities, and what it declares."""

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
    UnsupportedSettingError,
    Write,
)

CTX = Context(workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1")
MEMBER = "ws-1:mem-1"
WORKSPACE = "ws-1:workspace"
Make = Callable[..., tuple[AnyMemory, Recorder]]


def _memory(memory_id: str, owner: str, score: float | None = 0.5, **extra: Any) -> dict[str, Any]:
    return {
        "id": memory_id,
        "memory": f"memory {memory_id}",
        "user_id": owner,
        "app_id": "ws-1",
        "metadata": {"otari_kind": "decision"},
        "categories": [],
        "created_at": "2026-11-27T23:30:00-05:00",
        "updated_at": "2026-12-01T10:00:00Z",
        **({} if score is None else {"score": score}),
        **extra,
    }


def _make(make_provider: Make, answer: Callable[[httpx.Request], httpx.Response]) -> tuple[AnyMemory, Recorder]:
    return make_provider("mem0", answer, api_key="m0-key", api_base="https://api.mem0.ai/")


def _owner_of_search(request: httpx.Request) -> str:
    and_filters = json.loads(request.content)["filters"]["AND"]
    owner: str = next(part["user_id"] for part in and_filters if "user_id" in part)
    return owner


def test_it_declares_member_scope_and_feedback_and_needs_a_key() -> None:
    metadata = AnyMemory.get_provider_metadata("mem0")
    assert metadata.capabilities == frozenset({Capability.MEMBER_SCOPE, Capability.FEEDBACK})
    assert metadata.requires_api_key and metadata.settings == ()
    with pytest.raises(MissingSettingError):
        AnyMemory.create("mem0", api_base="https://api.mem0.ai")
    with pytest.raises(UnsupportedSettingError):
        AnyMemory.create("mem0", api_base="https://api.mem0.ai", api_key="k", org_id="o")


@pytest.mark.asyncio
async def test_search_asks_each_owner_in_the_workspace_and_merges_by_score(make_provider: Make) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        if _owner_of_search(request) == MEMBER:
            return httpx.Response(200, json={"results": [_memory("m-1", MEMBER, 0.4)]})
        return httpx.Response(200, json={"results": [_memory("w-1", WORKSPACE, 0.9), _memory("w-2", WORKSPACE, 0.1)]})

    memory, sent = _make(make_provider, search)
    items = await memory.search(CTX, "deploys", limit=2)
    assert [(item.id, item.scope) for item in items] == [("w-1", "workspace"), ("m-1", "member")]
    assert items[0].text == "memory w-1" and items[0].kind == "decision" and items[0].relevance == 0.9
    assert items[0].observed_on is not None and items[0].observed_on.isoformat() == "2026-11-28"
    assert items[0].recorded_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert sent.paths() == ["/v3/memories/search/", "/v3/memories/search/"]
    assert sent.requests[0].headers["Authorization"] == "Token m0-key"
    assert [sent.body(i) for i in range(2)] == [
        {"query": "deploys", "filters": {"AND": [{"app_id": "ws-1"}, {"user_id": owner}]}, "top_k": 2}
        for owner in (MEMBER, WORKSPACE)
    ]


@pytest.mark.asyncio
async def test_without_sharing_only_the_members_own_memory_is_asked(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"results": []}))
    await memory.recall(CTX.model_copy(update={"shares": False}), "turn", ["earlier"], limit=3)
    assert [_owner_of_search(request) for request in sent.requests] == [MEMBER]
    await memory.search(Context(workspace_id="ws-2"), "q", limit=1)
    assert _owner_of_search(sent.requests[-1]) == "ws-2:workspace"


@pytest.mark.asyncio
async def test_an_unknown_kind_reads_as_a_fact(make_provider: Make) -> None:
    found = _memory("w-1", WORKSPACE, metadata={"otari_kind": "rumor"})
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json={"results": [found]}))
    assert [item.kind for item in await memory.search(Context(workspace_id="ws-1"), "q", limit=1)] == ["fact"]


@pytest.mark.asyncio
async def test_add_posts_one_message_to_v3_backdated_and_answers_pending(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"event_id": "e", "status": "PENDING"}))
    write = Write(
        text="We deploy on Thursdays.",
        kind="decision",
        scope="workspace",
        external=True,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
    )
    receipt = await memory.add(CTX, write)
    assert (receipt.state, receipt.id) == ("pending", None)
    assert sent.paths() == ["/v3/memories/add/"]
    assert sent.body() == {
        "messages": [{"role": "user", "content": "We deploy on Thursdays."}],
        "user_id": WORKSPACE,
        "app_id": "ws-1",
        "metadata": {"otari_kind": "decision", "otari_external": True},
        "timestamp": 1795771800,
    }


@pytest.mark.asyncio
async def test_a_member_write_is_the_members_and_needs_one(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"event_id": "e", "status": "PENDING"}))
    write = Write(text="Prefers dark mode", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    await memory.add(CTX, write)
    assert sent.body()["user_id"] == MEMBER
    with pytest.raises(ProviderError) as raised:
        await memory.add(Context(workspace_id="ws-1"), write)
    assert raised.value.tag == "member_required" and len(sent.requests) == 1


@pytest.mark.asyncio
async def test_get_reads_the_memory_and_hides_one_outside_what_the_member_may_see(make_provider: Make) -> None:
    memories = {
        "m-1": _memory("m-1", MEMBER, None),
        "w-1": _memory("w-1", WORKSPACE, None),
        "other-member": _memory("other-member", "ws-1:mem-2", None),
        "other-workspace": _memory("other-workspace", MEMBER, None, app_id="ws-2"),
    }

    def get(request: httpx.Request) -> httpx.Response:
        found = memories.get(request.url.path.split("/")[3])
        return httpx.Response(200, json=found) if found else httpx.Response(404, json={"error": "Memory not found!"})

    memory, sent = _make(make_provider, get)
    got = await memory.get(CTX, "m-1")
    assert (got.item.id, got.item.scope, got.item.relevance, got.versions) == ("m-1", "member", None, ())
    assert sent.requests[0].method == "GET" and sent.paths() == ["/v1/memories/m-1/"]
    for hidden in ("other-member", "other-workspace", "missing"):
        with pytest.raises(ItemNotFoundError):
            await memory.get(CTX, hidden)
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX.model_copy(update={"shares": False}), "w-1")


@pytest.mark.asyncio
async def test_an_id_that_is_not_a_uuid_is_not_found(make_provider: Make) -> None:
    answer = httpx.Response(400, json={"error": "memory_id should be a valid UUID"})
    memory, _ = _make(make_provider, lambda r: answer)
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "not-a-uuid")


@pytest.mark.asyncio
async def test_forget_deletes_an_owned_memory_and_only_a_manager_a_workspace_one(make_provider: Make) -> None:
    memories = {"m-1": _memory("m-1", MEMBER, None), "w-1": _memory("w-1", WORKSPACE, None)}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200, json={"message": "Memory deleted successfully!"})
        return httpx.Response(200, json=memories[request.url.path.split("/")[3]])

    memory, sent = _make(make_provider, answer)
    assert await memory.forget(CTX, "m-1") == 1
    assert [(r.method, r.url.path) for r in sent.requests] == [
        ("GET", "/v1/memories/m-1/"),
        ("DELETE", "/v1/memories/m-1/"),
    ]
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "w-1")
    assert sent.requests[-1].method == "GET"
    assert await memory.forget(CTX.model_copy(update={"manages_workspace": True}), "w-1") == 1
    assert (sent.requests[-1].method, sent.requests[-1].url.path) == ("DELETE", "/v1/memories/w-1/")


@pytest.mark.asyncio
async def test_confirm_and_flag_are_mem0_feedback_on_an_owned_memory(make_provider: Make) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/feedback/":
            return httpx.Response(200, json={"id": "f", "feedback": json.loads(request.content)["feedback"]})
        return httpx.Response(200, json=_memory("m-1", MEMBER, None))

    memory, sent = _make(make_provider, answer)
    assert await memory.confirm(CTX, "m-1") is None
    assert await memory.flag(CTX, "m-1", "stale") is None
    assert await memory.flag(CTX, "m-1", "unsafe") is None
    feedback = [json.loads(r.content) for r in sent.requests if r.url.path == "/v1/feedback/"]
    assert feedback == [
        {"memory_id": "m-1", "feedback": "POSITIVE", "feedback_reason": None},
        {"memory_id": "m-1", "feedback": "NEGATIVE", "feedback_reason": "stale"},
        {"memory_id": "m-1", "feedback": "VERY_NEGATIVE", "feedback_reason": "unsafe"},
    ]


@pytest.mark.asyncio
async def test_feedback_on_a_memory_the_member_may_not_see_is_never_sent(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json=_memory("x", "ws-9:mem-1", None)))
    with pytest.raises(ItemNotFoundError):
        await memory.flag(CTX, "x", "wrong")
    assert sent.paths() == ["/v1/memories/x/"]


@pytest.mark.asyncio
async def test_filters_are_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(500))
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(since=datetime(2026, 1, 1, tzinfo=UTC)))
    assert not sent.requests


@pytest.mark.asyncio
async def test_erase_deletes_by_the_workspaces_app_id(make_provider: Make) -> None:
    queued = httpx.Response(200, json={"message": "Delete in progress. This may take some time.", "event_id": "e"})
    memory, sent = _make(make_provider, lambda r: queued)
    await memory.erase("ws-1")
    assert sent.requests[0].method == "DELETE"
    assert str(sent.requests[0].url) == "https://api.mem0.ai/v1/memories/?app_id=ws-1"


@pytest.mark.asyncio
async def test_errors_carry_a_status_and_never_mem0s_message(make_provider: Make) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(401, json={"error": "Invalid API key, see docs"}))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert (raised.value.status, raised.value.tag) == (401, "http_401")
    assert "Invalid" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"memory": "no id", "created_at": "2026-11-27T00:00:00Z"},
        {"id": "a", "memory": 3, "created_at": "2026-11-27T00:00:00Z"},
        {"id": "a", "memory": "no date"},
        {"id": "a", "memory": "bad date", "created_at": "yesterday"},
        {"id": "a", "memory": "bad score", "created_at": "2026-11-27T00:00:00Z", "score": "high"},
    ],
)
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make, result: dict[str, Any]) -> None:
    memory, _ = _make(make_provider, lambda r: httpx.Response(200, json={"results": [result]}))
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
async def test_probe_pings_with_the_key_and_capabilities_need_no_call(make_provider: Make) -> None:
    memory, sent = _make(make_provider, lambda r: httpx.Response(200, json={"status": "ok", "org_id": "o"}))
    declared = frozenset({Capability.MEMBER_SCOPE, Capability.FEEDBACK})
    assert await memory.capabilities() == declared and not sent.requests
    assert await memory.probe() == declared
    assert sent.paths() == ["/v1/ping/"] and sent.requests[0].headers["Authorization"] == "Token m0-key"
    memory, _ = _make(make_provider, lambda r: httpx.Response(401, json={"detail": "Invalid token."}))
    with pytest.raises(ProviderError) as refused:
        await memory.probe()
    assert refused.value.tag == "http_401"
