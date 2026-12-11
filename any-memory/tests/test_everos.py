"""The everos provider: how Otari's tenancy maps onto EverOS's, and what it declares."""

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
from any_memory.providers import everos

CTX = Context(manages_workspace=False, workspace_id="ws-1", organization_id="org-1", member_id="mem-1", session_id="s1")
Make = Callable[..., tuple[AnyMemory, Recorder]]


def _episode(owner: str, n: int, score: float = 0.5, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"{owner}_ep_20261127_{n}",
        "user_id": owner,
        "timestamp": "2026-11-27T23:30:00-05:00",
        "summary": f"summary {owner} {n}",
        "episode": f"episode {owner} {n}",
        "subject": "s",
        "type": "Conversation",
        "score": score,
        **extra,
    }


def _envelope(data: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"request_id": "r", "data": data})


def _error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"request_id": "r", "error": {"code": code, "message": "text", "path": "/x"}})


def _router(**routes: Callable[[httpx.Request], httpx.Response]) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        return routes[request.url.path.removeprefix("/api/v2/memory/").replace("/", "_")](request)

    return answer


def test_it_declares_member_scope_and_nothing_it_does_not_keep() -> None:
    metadata = AnyMemory.get_provider_metadata("everos")
    assert metadata.capabilities == frozenset({Capability.MEMBER_SCOPE})
    assert AnyMemory.get_supported_providers() == ["everos", "langgraph-store", "mcp", "mem0", "otari-protocol", "zep"]


@pytest.mark.asyncio
async def test_search_asks_each_owner_the_member_may_see_and_merges_by_score(make_provider: Make) -> None:
    def search(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["user_id"] == "mem-1":
            return _envelope({"episodes": [_episode("mem-1", 1, 0.4)], "profiles": []})
        return _envelope({"episodes": [_episode("workspace", 2, 0.9), _episode("workspace", 3, 0.1)]})

    memory, sent = make_provider("everos", _router(search=search), api_key="gw")
    items = await memory.search(CTX, "deploys", limit=2)
    assert [(item.id, item.scope) for item in items] == [
        ("workspace_ep_20261127_2", "workspace"),
        ("mem-1_ep_20261127_1", "member"),
    ]
    assert items[0].text == "summary workspace 2" and items[0].kind == "fact"
    assert items[0].observed_on is not None and items[0].observed_on.isoformat() == "2026-11-28"
    assert items[0].recorded_at is not None and items[0].recorded_at.isoformat() == "2026-11-28T04:30:00+00:00"
    assert sent.requests[0].headers["Authorization"] == "Bearer gw"
    bodies = [json.loads(request.content) for request in sent.requests]
    assert [(body["user_id"], body["app_id"], body["project_id"]) for body in bodies] == [
        ("mem-1", "otari", "ws-1"),
        ("workspace", "otari", "ws-1"),
    ]
    assert {body["method"] for body in bodies} == {"hybrid"}
    assert "agent_id" not in bodies[0]


@pytest.mark.asyncio
async def test_without_sharing_only_the_members_own_owner_is_asked(make_provider: Make) -> None:
    memory, sent = make_provider("everos", _router(search=lambda r: _envelope({"episodes": []})))
    await memory.recall(CTX.model_copy(update={"shares": False}), "turn", ["earlier"], limit=3)
    assert [json.loads(request.content)["user_id"] for request in sent.requests] == ["mem-1"]


@pytest.mark.asyncio
async def test_settings_name_the_app_the_workspace_owner_and_the_method(make_provider: Make) -> None:
    memory, sent = make_provider(
        "everos",
        _router(search=lambda r: _envelope({"episodes": []})),
        app_id="acme",
        workspace_owner="team",
        search_method="keyword",
    )
    await memory.search(Context(workspace_id="w", member_id=None), "q", limit=1)
    body = json.loads(sent.requests[0].content)
    assert (body["user_id"], body["app_id"], body["method"]) == ("team", "acme", "keyword")


def test_an_unknown_setting_or_method_is_refused() -> None:
    from any_memory import UnsupportedSettingError

    with pytest.raises(UnsupportedSettingError):
        AnyMemory.create("everos", api_base="http://x", owner_type="agent")
    with pytest.raises(ProviderError):
        AnyMemory.create("everos", api_base="http://x", search_method="magic")


@pytest.mark.asyncio
async def test_add_posts_one_message_then_flushes(make_provider: Make) -> None:
    memory, sent = make_provider(
        "everos",
        _router(
            add=lambda r: _envelope({"message_count": 1, "status": "accumulated"}),
            flush=lambda r: _envelope({"status": "extracted"}),
        ),
    )
    write = Write(
        text="We deploy on Thursdays.",
        kind="decision",
        scope="workspace",
        external=False,
        observed_at=datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
    )
    receipt = await memory.add(CTX, write)
    assert (receipt.state, receipt.id) == ("accepted", None)
    assert sent.paths() == ["/api/v2/memory/add", "/api/v2/memory/flush"]
    add, flush = (json.loads(request.content) for request in sent.requests)
    assert add["project_id"] == "ws-1" and add["app_id"] == "otari"
    assert add["async_mode"] is True
    assert add["messages"] == [
        {"sender_id": "workspace", "role": "user", "timestamp": 1795771800000, "content": "We deploy on Thursdays."}
    ]
    assert flush == {"session_id": add["session_id"], "app_id": "otari", "project_id": "ws-1"}


@pytest.mark.asyncio
async def test_a_member_write_is_owned_by_the_member_and_a_queued_flush_is_pending(make_provider: Make) -> None:
    memory, sent = make_provider(
        "everos",
        _router(
            add=lambda r: _envelope({"status": "queued", "message_count": 1, "pending": 1}, 202),
            flush=lambda r: _envelope({"status": "queued", "message_count": 0, "pending": 2}, 202),
        ),
    )
    write = Write(text="Prefers dark mode", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    assert (await memory.add(CTX, write)).state == "pending"
    assert json.loads(sent.requests[0].content)["messages"][0]["sender_id"] == "mem-1"


@pytest.mark.asyncio
async def test_a_member_write_with_no_member_is_refused(make_provider: Make) -> None:
    memory, sent = make_provider("everos", _router())
    write = Write(text="x", kind="fact", scope="member", external=False, observed_at=datetime.now(UTC))
    with pytest.raises(ProviderError) as raised:
        await memory.add(Context(workspace_id="w"), write)
    assert raised.value.tag == "member_required" and not sent.requests


@pytest.mark.asyncio
async def test_forget_deletes_by_id_for_the_ids_owner_and_refuses_another_owner(make_provider: Make) -> None:
    memory, sent = make_provider("everos", _router(delete_by_ids=lambda r: _envelope({"deleted": 1})))
    assert await memory.forget(CTX, "mem-1_ep_20261127_4") == 1
    assert json.loads(sent.requests[0].content) == {
        "app_id": "otari",
        "project_id": "ws-1",
        "memory_type": "episode",
        "memory_ids": ["mem-1_ep_20261127_4"],
        "user_id": "mem-1",
    }
    for foreign in ("mem-2_ep_20261127_4", "not-an-episode-id"):
        with pytest.raises(ItemNotFoundError):
            await memory.forget(CTX, foreign)
    assert len(sent.requests) == 1


@pytest.mark.asyncio
async def test_a_workspace_owner_is_hidden_when_sharing_is_off(make_provider: Make) -> None:
    memory, sent = make_provider("everos", _router())
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX.model_copy(update={"shares": False}), "workspace_ep_20261127_1")
    assert not sent.requests


@pytest.mark.asyncio
async def test_forget_of_nothing_is_not_found(make_provider: Make) -> None:
    memory, _ = make_provider("everos", _router(delete_by_ids=lambda r: _envelope({"deleted": 0})))
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "mem-1_ep_20261127_9")


@pytest.mark.asyncio
async def test_get_pages_the_owners_episodes_until_it_finds_the_id(make_provider: Make) -> None:
    pages = {
        1: [_episode("mem-1", n) for n in range(100)],
        2: [_episode("mem-1", 100)],
    }

    def get(request: httpx.Request) -> httpx.Response:
        return _envelope({"episodes": pages[json.loads(request.content)["page"]], "total_count": 101})

    memory, sent = make_provider("everos", _router(get=get))
    got = await memory.get(CTX, "mem-1_ep_20261127_100")
    assert got.item.id == "mem-1_ep_20261127_100" and got.versions == ()
    assert len(sent.requests) == 2
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "mem-1_ep_20261127_999")


@pytest.mark.asyncio
async def test_feedback_and_filters_are_refused_before_any_call(make_provider: Make) -> None:
    memory, sent = make_provider("everos", _router())
    with pytest.raises(CapabilityNotSupportedError):
        await memory.confirm(CTX, "mem-1_ep_20261127_1")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.flag(CTX, "mem-1_ep_20261127_1", "wrong")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(since=datetime(2026, 1, 1, tzinfo=UTC)))
    assert not sent.requests


@pytest.mark.asyncio
async def test_erase_purges_the_workspaces_project_and_waits_for_the_job(
    make_provider: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(everos, "_PURGE_POLL_SECONDS", 0.0)
    statuses = iter(["running", "succeeded"])

    def status(request: httpx.Request) -> httpx.Response:
        return _envelope({"job_id": "job1", "status": next(statuses)})

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/memory/purge":
            return _envelope({"nonce": "n" * 20, "scope": "project"})
        if request.url.path == "/api/v2/memory/purge/confirm":
            return _envelope({"job_id": "job1", "status": "queued"}, 202)
        return status(request)

    memory, sent = make_provider("everos", answer)
    await memory.erase("ws-1")
    assert json.loads(sent.requests[0].content) == {"scope": "project", "app_id": "otari", "project_id": "ws-1"}
    assert json.loads(sent.requests[1].content) == {"nonce": "n" * 20}
    assert sent.requests[-1].method == "GET" and sent.requests[-1].url.path == "/api/v2/memory/purge/job1"


@pytest.mark.asyncio
async def test_erase_that_cannot_finish_raises_so_the_host_asks_again(
    make_provider: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(everos, "_PURGE_POLL_SECONDS", 0.0)
    monkeypatch.setattr(everos, "_PURGE_POLLS", 2)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/memory/purge":
            return _envelope({"nonce": "n" * 20})
        return _envelope({"job_id": "job1", "status": "running"}, 202 if request.method == "POST" else 200)

    memory, _ = make_provider("everos", answer)
    with pytest.raises(ProviderError) as raised:
        await memory.erase("ws-1")
    assert raised.value.tag == "purge_pending"

    memory, _ = make_provider(
        "everos", lambda r: _envelope({"nonce": "n" * 20, "job_id": "j", "status": "failed"}, 200)
    )
    with pytest.raises(ProviderError) as failed:
        await memory.erase("ws-1")
    assert failed.value.tag == "purge_failed"


@pytest.mark.asyncio
async def test_everos_errors_carry_its_code_and_never_its_message(make_provider: Make) -> None:
    memory, _ = make_provider("everos", _router(search=lambda r: _error(503, "SESSION_BUSY")))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert (raised.value.status, raised.value.tag) == (503, "SESSION_BUSY")
    assert "text" not in str(raised.value)


@pytest.mark.asyncio
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make) -> None:
    memory, _ = make_provider("everos", _router(search=lambda r: _envelope({"episodes": [{"summary": "no id"}]})))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_only_a_manager_forgets_a_workspace_item(make_provider: Make) -> None:
    memory, sent = make_provider("everos", _router(delete_by_ids=lambda r: _envelope({"deleted": 1})))
    with pytest.raises(ItemNotFoundError):
        await memory.forget(CTX, "workspace_ep_20261127_1")
    assert not sent.requests
    manager = CTX.model_copy(update={"manages_workspace": True})
    assert await memory.forget(manager, "workspace_ep_20261127_1") == 1
    assert json.loads(sent.requests[0].content)["user_id"] == "workspace"


@pytest.mark.asyncio
async def test_probe_checks_the_servers_health_and_never_needs_it_for_capabilities(make_provider: Make) -> None:
    def health(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        return httpx.Response(200, json={"status": "ok", "version": "1"})

    memory, sent = make_provider("everos", health)
    assert await memory.capabilities() == frozenset({Capability.MEMBER_SCOPE}) and not sent.requests
    assert await memory.probe() == frozenset({Capability.MEMBER_SCOPE})
    assert sent.paths() == ["/health"]


@pytest.mark.asyncio
async def test_probe_fails_when_the_server_does_not_answer_properly(make_provider: Make) -> None:
    memory, _ = make_provider("everos", lambda r: httpx.Response(502, text="bad gateway"))
    with pytest.raises(ProviderError) as down:
        await memory.probe()
    assert down.value.tag == "http_502"
    memory, _ = make_provider("everos", lambda r: httpx.Response(200, json={"status": "starting"}))
    with pytest.raises(ProviderError):
        await memory.probe()
