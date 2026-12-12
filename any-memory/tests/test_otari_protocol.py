"""The otari-protocol provider: what it sends, how it reads answers, how it maps errors."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from _any_memory_recorder import Recorder

from any_memory import (
    AnyMemory,
    CapabilityNotSupportedError,
    Context,
    ItemNotFoundError,
    MissingSettingError,
    ProviderError,
    SearchFilters,
    Write,
)

CTX = Context(
    workspace_id="w1",
    organization_id="o1",
    member_id="m1",
    session_id="s1",
    model="gpt",
    shares=False,
    manages_workspace=True,
)
WRITE = Write(
    text="Thursdays", kind="fact", scope="workspace", external=True, observed_at=datetime(2026, 11, 27, tzinfo=UTC)
)
ITEM = {"id": "i1", "text": "Thursdays", "kind": "fact", "scope": "workspace", "extra": "ignored"}
Make = Callable[..., tuple[AnyMemory, Recorder]]


def _json(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def _caps(*names: str, version: str = "1") -> httpx.Response:
    return _json({"protocol_version": version, "name": "acme", "capabilities": list(names)})


def _router(**routes: Callable[[httpx.Request], httpx.Response]) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        return routes[request.url.path.removeprefix("/v1/").replace("/", "_")](request)

    return answer


@pytest.mark.asyncio
async def test_the_context_is_the_only_tenancy_a_call_carries(make_provider: Make) -> None:
    memory, sent = make_provider("otari-protocol", _router(search=lambda r: _json({"items": [ITEM]})), api_key="k")
    items = await memory.search(CTX, "when", limit=3)
    assert [item.id for item in items] == ["i1"]
    assert sent.body() == {
        "context": {
            "organization_id": "o1",
            "workspace_id": "w1",
            "member_id": "m1",
            "session_id": "s1",
            "model": "gpt",
            "manages_workspace": True,
            "shares": False,
            "settings": {},
        },
        "query": "when",
        "limit": 3,
    }
    request = sent.requests[0]
    assert request.headers["Authorization"] == "Bearer k"
    assert request.headers["User-Agent"].startswith("any-memory/")
    assert request.headers["Otari-Request-Id"]
    assert "Idempotency-Key" not in request.headers


@pytest.mark.asyncio
async def test_no_credential_sends_no_authorization(make_provider: Make) -> None:
    memory, sent = make_provider("otari-protocol", _router(recall=lambda r: _json({"items": []})))
    assert await memory.recall(CTX, "turn", ["earlier"], limit=2) == []
    assert "Authorization" not in sent.requests[0].headers
    assert sent.body()["previous_turns"] == ["earlier"]


@pytest.mark.asyncio
async def test_a_write_carries_an_idempotency_key_and_reads_the_receipt(make_provider: Make) -> None:
    memory, sent = make_provider("otari-protocol", _router(items=lambda r: _json({"state": "pending", "id": None})))
    receipt = await memory.add(CTX, WRITE)
    assert (receipt.state, receipt.id) == ("pending", None)
    assert sent.requests[0].headers["Idempotency-Key"]
    assert sent.body()["item"] == {
        "text": "Thursdays",
        "kind": "fact",
        "scope": "workspace",
        "external": True,
        "observed_at": "2026-11-27T00:00:00+00:00",
    }
    await memory.add(CTX, WRITE)
    assert sent.requests[0].headers["Idempotency-Key"] != sent.requests[1].headers["Idempotency-Key"]


@pytest.mark.asyncio
async def test_a_write_that_names_its_idempotency_key_sends_that_key_every_time(make_provider: Make) -> None:
    memory, sent = make_provider("otari-protocol", _router(items=lambda r: _json({"state": "accepted", "id": "x"})))
    key = "8d5e1f0a-4b7c-5d2e-9f3a-1b2c3d4e5f60"
    named = Write(**{**WRITE.model_dump(), "idempotency_key": key})

    await memory.add(CTX, named)
    await memory.add(CTX, named)

    assert [request.headers["Idempotency-Key"] for request in sent.requests] == [key, key]
    assert "idempotency_key" not in sent.body()["item"], "the key travels as the header, not in the item"


@pytest.mark.asyncio
async def test_get_reads_the_versions_and_forget_the_count(make_provider: Make) -> None:
    memory, sent = make_provider(
        "otari-protocol",
        _router(
            items_get=lambda r: _json({"item": ITEM, "versions": [{**ITEM, "id": "i0"}]}),
            items_forget=lambda r: _json({"deleted": 2}),
        ),
    )
    got = await memory.get(CTX, "i1")
    assert (got.item.id, [version.id for version in got.versions]) == ("i1", ["i0"])
    assert await memory.forget(CTX, "i1") == 2
    assert sent.requests[1].headers["Idempotency-Key"]


@pytest.mark.asyncio
async def test_erase_sends_the_workspace_alone(make_provider: Make) -> None:
    memory, sent = make_provider("otari-protocol", _router(erase=lambda r: httpx.Response(204)))
    await memory.erase("w1")
    assert sent.body() == {"workspace_id": "w1"}
    assert sent.requests[0].headers["Idempotency-Key"]


@pytest.mark.asyncio
async def test_capabilities_are_asked_once_and_unknown_names_ignored(make_provider: Make) -> None:
    memory, sent = make_provider(
        "otari-protocol",
        _router(
            capabilities=lambda r: _caps("feedback", "telepathy"),
            items_confirm=lambda r: httpx.Response(204),
            items_flag=lambda r: httpx.Response(204),
        ),
    )
    await memory.confirm(CTX, "i1")
    await memory.flag(CTX, "i1", "stale")
    assert sent.paths().count("/v1/capabilities") == 1
    assert [capability.value for capability in await memory.capabilities()] == ["feedback"]
    assert sent.body()["reason"] == "stale"


@pytest.mark.asyncio
async def test_an_undeclared_capability_is_refused_without_calling_the_service(make_provider: Make) -> None:
    memory, sent = make_provider("otari-protocol", _router(capabilities=lambda r: _caps()))
    with pytest.raises(CapabilityNotSupportedError):
        await memory.confirm(CTX, "i1")
    with pytest.raises(CapabilityNotSupportedError):
        await memory.add(CTX, WRITE.model_copy(update={"scope": "member"}))
    with pytest.raises(CapabilityNotSupportedError):
        await memory.search(CTX, "q", limit=1, filters=SearchFilters(kinds=frozenset({"fact"})))
    assert sent.paths() == ["/v1/capabilities"]


@pytest.mark.asyncio
async def test_filters_are_sent_only_when_declared(make_provider: Make) -> None:
    memory, sent = make_provider(
        "otari-protocol", _router(capabilities=lambda r: _caps("search_filters"), search=lambda r: _json({"items": []}))
    )
    since = datetime(2026, 1, 1, tzinfo=UTC)
    await memory.search(CTX, "q", limit=1, filters=SearchFilters(kinds=frozenset({"fact", "decision"}), since=since))
    assert sent.body()["filters"] == {"kinds": ["decision", "fact"], "since": since.isoformat(), "until": None}


@pytest.mark.asyncio
async def test_a_newer_major_version_is_refused(make_provider: Make) -> None:
    memory, _ = make_provider("otari-protocol", _router(capabilities=lambda r: _caps(version="2.0")))
    with pytest.raises(ProviderError) as raised:
        await memory.capabilities()
    assert raised.value.tag == "unsupported_protocol_version"


@pytest.mark.asyncio
async def test_limit_is_enforced_on_what_the_service_returns(make_provider: Make) -> None:
    many = [{**ITEM, "id": f"i{n}"} for n in range(5)]
    memory, _ = make_provider("otari-protocol", _router(search=lambda r: _json({"items": many})))
    assert len(await memory.search(CTX, "q", limit=2)) == 2


@pytest.mark.asyncio
async def test_errors_map_to_the_library_errors_without_leaking_the_body(make_provider: Make) -> None:
    def fail(status: int, code: str) -> Callable[[httpx.Request], httpx.Response]:
        return lambda r: _json({"error": {"code": code, "message": "secret text of an item"}}, status)

    memory, _ = make_provider(
        "otari-protocol",
        _router(
            items_get=fail(404, "not_found"),
            search=fail(503, "unavailable"),
            recall=fail(501, "capability_not_supported"),
            items=fail(401, "unauthorized"),
        ),
    )
    with pytest.raises(ItemNotFoundError):
        await memory.get(CTX, "x")
    with pytest.raises(ProviderError) as unavailable:
        await memory.search(CTX, "q", limit=1)
    assert (unavailable.value.status, unavailable.value.tag) == (503, "unavailable")
    assert "secret" not in str(unavailable.value)
    with pytest.raises(CapabilityNotSupportedError):
        await memory.recall(CTX, "t", limit=1)
    with pytest.raises(ProviderError) as unauthorized:
        await memory.add(CTX, WRITE)
    assert unauthorized.value.status == 401


@pytest.mark.asyncio
async def test_an_error_body_that_is_not_a_code_gets_a_status_tag(make_provider: Make) -> None:
    memory, _ = make_provider("otari-protocol", _router(search=lambda r: httpx.Response(500, text="<html>boom</html>")))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "http_500"


@pytest.mark.asyncio
async def test_a_wrong_shape_is_an_unexpected_response(make_provider: Make) -> None:
    memory, _ = make_provider("otari-protocol", _router(search=lambda r: _json({"items": [{"text": "no id"}]})))
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "unexpected_response"


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed_and_not_trusted(make_provider: Make) -> None:
    memory, sent = make_provider(
        "otari-protocol",
        _router(search=lambda r: httpx.Response(302, headers={"Location": "https://evil.example/"})),
        api_key="k",
    )
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "http_error"
    assert len(sent.requests) == 1


@pytest.mark.asyncio
async def test_a_transport_failure_carries_no_url() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("could not reach https://memory.example.com/v1/search")

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    memory = AnyMemory.create("otari-protocol", api_base="https://memory.example.com", client=client)
    with pytest.raises(ProviderError) as raised:
        await memory.search(CTX, "q", limit=1)
    assert raised.value.tag == "network"
    assert "memory.example.com" not in str(raised.value)


def test_the_service_url_is_required_and_a_trailing_slash_stripped() -> None:
    with pytest.raises(MissingSettingError):
        AnyMemory.create("otari-protocol")
    provider = AnyMemory.create("otari-protocol", api_base="https://m.example/")
    assert provider._api_base == "https://m.example"


@pytest.mark.asyncio
async def test_feedback_reads_where_the_item_now_stands_or_nothing(make_provider: Make) -> None:
    memory, _ = make_provider(
        "otari-protocol",
        _router(
            capabilities=lambda r: _caps("feedback"),
            items_confirm=lambda r: _json({"confidence": 0.9, "status": "active", "extra": 1}),
            items_flag=lambda r: httpx.Response(204),
        ),
    )
    receipt = await memory.confirm(CTX, "not-a-uuid/1")
    assert receipt is not None and (receipt.confidence, receipt.status) == (0.9, "active")
    assert await memory.flag(CTX, "not-a-uuid/1", "unsafe") is None


@pytest.mark.asyncio
async def test_item_ids_are_opaque_strings_and_recorded_at_is_read(make_provider: Make) -> None:
    item = {"id": "weird id/42?x=1", "text": "t", "recorded_at": "2026-11-02T14:05:00Z"}
    memory, sent = make_provider(
        "otari-protocol",
        _router(items_get=lambda r: _json({"item": item}), items_forget=lambda r: _json({"deleted": 1})),
    )
    got = await memory.get(CTX, "weird id/42?x=1")
    assert got.item.id == "weird id/42?x=1" and got.item.recorded_at is not None
    assert sent.body()["item_id"] == "weird id/42?x=1"


@pytest.mark.asyncio
async def test_probe_always_asks_and_replaces_what_was_given(make_provider: Make) -> None:
    memory, sent = make_provider(
        "otari-protocol", _router(capabilities=lambda r: _caps("history")), capabilities=["feedback"]
    )
    assert [c.value for c in await memory.capabilities()] == ["feedback"] and not sent.requests
    assert [c.value for c in await memory.probe()] == ["history"]
    assert [c.value for c in await memory.capabilities()] == ["history"]
    assert sent.paths() == ["/v1/capabilities"]
