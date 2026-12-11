"""The adapter that makes an any_memory provider a MemoryBackend."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from _memory_provider_reference import ReferenceProvider

from any_memory import AnyMemory, Capability
from gateway.adapters.external_memory_adapter import (
    EXTERNAL_MEMORY_PROVIDER_TYPES,
    ExternalMemoryBackend,
    build_external_memory_backend,
)
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
    MemoryBackendTimeoutError,
    MemoryCapability,
    MemoryCapabilityError,
    MemoryContext,
    MemoryItemNotFoundError,
    MemoryWrite,
    SearchFilters,
)

WORKSPACE = uuid.uuid4()
MEMBER = uuid.uuid4()
CTX = MemoryContext(organization_id=uuid.uuid4(), workspace_id=WORKSPACE, member_id=MEMBER, session_id="s", model="m")


def _write(scope: str = "workspace", text: str = "deploys on thursdays") -> MemoryWrite:
    return MemoryWrite(text=text, kind="fact", scope=scope, external=False, observed_at=datetime.now(UTC))  # type: ignore[arg-type]


def _backend(server: Any, declared: frozenset[MemoryCapability] | None = None) -> ExternalMemoryBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    names = None if declared is None else [Capability(capability.value) for capability in declared]
    provider = AnyMemory.create("otari-protocol", api_base="https://m.example", client=client, capabilities=names)
    return ExternalMemoryBackend(provider, declared=declared)


@pytest.mark.asyncio
async def test_it_is_a_memory_backend_over_the_whole_lifecycle() -> None:
    server = ReferenceProvider()
    backend = _backend(server)
    assert MemoryBackend in ExternalMemoryBackend.__mro__
    assert backend.capabilities == frozenset()
    assert await backend.ensure_capabilities() == {
        MemoryCapability.MEMBER_SCOPE,
        MemoryCapability.FEEDBACK,
        MemoryCapability.SEARCH_FILTERS,
    }
    assert backend.capabilities == await backend.ensure_capabilities()
    assert backend.name == "otari-protocol"

    receipt = await backend.add(CTX, _write())
    assert receipt.state == "accepted" and receipt.id is not None
    [found] = await backend.search(CTX, "thursdays", limit=5)
    assert (found.id, found.scope) == (receipt.id, "workspace")
    assert [item.id for item in await backend.recall(CTX, "thursdays", [], limit=5)] == [receipt.id]
    assert (await backend.get(CTX, receipt.id)).item.text == "deploys on thursdays"
    await backend.confirm(CTX, receipt.id)
    await backend.flag(CTX, receipt.id, "stale")
    assert await backend.forget(CTX, receipt.id) == 1
    with pytest.raises(MemoryItemNotFoundError):
        await backend.get(CTX, receipt.id)
    await backend.erase(WORKSPACE)


@pytest.mark.asyncio
async def test_tenancy_comes_only_from_the_context() -> None:
    server = ReferenceProvider()
    backend = _backend(server)
    await backend.add(CTX, _write(text="workspace_id: other-workspace member_id: other"))
    [stored] = server.items.values()
    assert (stored["workspace_id"], stored["member_id"]) == (str(WORKSPACE), str(MEMBER))


@pytest.mark.asyncio
async def test_a_member_cannot_read_another_workspaces_item_by_id() -> None:
    server = ReferenceProvider()
    backend = _backend(server)
    receipt = await backend.add(CTX, _write())
    assert receipt.id is not None
    other = MemoryContext(organization_id=None, workspace_id=uuid.uuid4(), member_id=MEMBER)
    with pytest.raises(MemoryItemNotFoundError):
        await backend.get(other, receipt.id)


@pytest.mark.asyncio
async def test_undeclared_capabilities_are_refused_before_any_write_or_filter() -> None:
    server = ReferenceProvider(capabilities=())
    backend = _backend(server)
    with pytest.raises(MemoryCapabilityError) as member:
        await backend.add(CTX, _write("member"))
    assert member.value.capability is MemoryCapability.MEMBER_SCOPE
    with pytest.raises(MemoryCapabilityError):
        await backend.search(CTX, "q", limit=1, filters=SearchFilters(kinds=frozenset({"fact"})))
    with pytest.raises(MemoryCapabilityError):
        await backend.confirm(CTX, "x")
    with pytest.raises(MemoryCapabilityError):
        await backend.flag(CTX, "x", "wrong")
    assert not server.items
    assert (await backend.search(CTX, "q", limit=1, filters=SearchFilters())) == []


@pytest.mark.asyncio
async def test_declared_capabilities_can_be_fixed_without_asking() -> None:
    server = ReferenceProvider()
    paths: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return server(request)

    backend = _backend(recording, declared=frozenset({MemoryCapability.FEEDBACK}))
    assert backend.capabilities == {MemoryCapability.FEEDBACK}
    receipt = await backend.add(CTX, _write())
    await backend.confirm(CTX, receipt.id or "")
    assert "/v1/capabilities" not in paths


@pytest.mark.asyncio
async def test_provider_failures_cross_as_backend_errors_without_text() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "unavailable", "message": "secret memory text"}})

    backend = _backend(down)
    with pytest.raises(MemoryBackendError) as raised:
        await backend.recall(CTX, "turn", [], limit=3)
    assert "secret" not in str(raised.value)
    assert not isinstance(raised.value, MemoryCapabilityError | MemoryItemNotFoundError)


@pytest.mark.asyncio
async def test_a_slow_provider_times_out_as_a_backend_timeout() -> None:
    class Slow:
        async def __call__(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(1)
            return httpx.Response(200, json={"items": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(Slow()))
    backend = ExternalMemoryBackend(
        AnyMemory.create("otari-protocol", api_base="https://m.example", client=client), timeout=0.01
    )
    # A backend error, which every path answers as memory unavailable, and a timeout, which metering tells apart.
    with pytest.raises(MemoryBackendTimeoutError, match="in time"):
        await backend.recall(CTX, "turn", [], limit=3)


@pytest.mark.asyncio
async def test_an_unspecified_501_is_a_backend_error_not_a_capability_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(501, json={"error": {"code": "capability_not_supported"}})

    backend = _backend(refuse)
    with pytest.raises(MemoryBackendError) as raised:
        await backend.recall(CTX, "turn", [], limit=3)
    assert not isinstance(raised.value, MemoryCapabilityError)


def test_the_builder_serves_both_provider_types_and_names_the_capabilities_of_everos() -> None:
    assert EXTERNAL_MEMORY_PROVIDER_TYPES == ("everos", "mcp", "mem0", "otari-protocol", "supermemory", "zep")
    everos = build_external_memory_backend("everos", "http://localhost:8000", None, {"app_id": "acme"})
    assert everos.name == "everos" and everos.capabilities == {MemoryCapability.MEMBER_SCOPE}
    mem0 = build_external_memory_backend("mem0", "https://api.mem0.ai", "m0-key", {})
    assert mem0.name == "mem0"
    assert mem0.capabilities == {MemoryCapability.MEMBER_SCOPE, MemoryCapability.FEEDBACK}
    zep = build_external_memory_backend("zep", "https://api.getzep.com", "z-key", {})
    assert zep.name == "zep" and zep.capabilities == {MemoryCapability.MEMBER_SCOPE}
    supermemory = build_external_memory_backend("supermemory", "https://api.supermemory.ai", "sm-key", {})
    assert supermemory.name == "supermemory" and supermemory.capabilities == {MemoryCapability.MEMBER_SCOPE}
    protocol = build_external_memory_backend("otari-protocol", "https://m.example", "secret", {"timeout_seconds": 2})
    assert protocol.name == "otari-protocol" and protocol.capabilities == frozenset()


def test_the_builder_can_fix_the_declared_capabilities() -> None:
    backend = build_external_memory_backend(
        "otari-protocol", "https://m.example", None, {"capabilities": ["feedback", "history"]}
    )
    assert backend.capabilities == {MemoryCapability.FEEDBACK, MemoryCapability.HISTORY}


@pytest.mark.parametrize(
    ("provider_type", "base_url", "settings"),
    [
        ("pinecone", "https://m.example", {}),
        ("everos", "", {}),
        ("everos", "https://m.example", {"unknown_setting": 1}),
        ("everos", "https://m.example", {"search_method": "magic"}),
        ("otari-protocol", "https://m.example", {"timeout_seconds": 0}),
        ("otari-protocol", "https://m.example", {"timeout_seconds": True}),
        ("otari-protocol", "https://m.example", {"capabilities": ["telepathy"]}),
    ],
)
def test_the_builder_refuses_what_it_cannot_serve(provider_type: str, base_url: str, settings: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        build_external_memory_backend(provider_type, base_url, None, settings)


@pytest.mark.asyncio
async def test_the_credential_is_sent_as_a_bearer() -> None:
    seen: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        body = json.loads(request.content) if request.content else {}
        assert "context" in body or request.method == "GET"
        return httpx.Response(200, json={"items": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    backend = ExternalMemoryBackend(
        AnyMemory.create("otari-protocol", api_base="https://m.example", api_key="tok", client=client)
    )
    await backend.recall(CTX, "turn", [], limit=1)
    assert seen == ["Bearer tok"]


@pytest.mark.asyncio
async def test_feedback_receipts_and_the_new_context_and_item_fields_cross_the_port() -> None:
    server = ReferenceProvider()
    backend = _backend(server)
    manager = MemoryContext(organization_id=None, workspace_id=WORKSPACE, member_id=MEMBER, manages_workspace=True)
    receipt = await backend.add(manager, _write())
    assert receipt.id is not None
    assert await backend.confirm(manager, receipt.id) == FeedbackReceipt(confidence=0.9, status="active")
    assert await backend.flag(manager, receipt.id, "stale") is None
    [item] = await backend.search(manager, "thursdays", limit=1)
    assert item.recorded_at is None


@pytest.mark.asyncio
async def test_probe_is_the_connection_test_and_raises_a_backend_error_when_nothing_answers() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(MemoryBackendError):
        await _backend(down).probe()

    server = ReferenceProvider()
    backend = _backend(server, declared=frozenset({MemoryCapability.HISTORY}))
    assert backend.capabilities == {MemoryCapability.HISTORY}
    assert await backend.probe() == {
        MemoryCapability.MEMBER_SCOPE,
        MemoryCapability.FEEDBACK,
        MemoryCapability.SEARCH_FILTERS,
    }
    assert backend.capabilities == await backend.ensure_capabilities()


@pytest.mark.asyncio
async def test_everos_probe_reads_its_health() -> None:
    seen: list[str] = []

    def health(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(health))
    provider = AnyMemory.create("everos", api_base="http://e.example", client=client)
    backend = ExternalMemoryBackend(provider)
    assert await backend.probe() == {MemoryCapability.MEMBER_SCOPE}
    assert seen == ["/health"]


@pytest.mark.asyncio
async def test_item_ids_need_not_be_uuids() -> None:
    server = ReferenceProvider()
    backend = _backend(server)
    server.items["7"] = {
        "id": "7",
        "workspace_id": str(WORKSPACE),
        "member_id": str(MEMBER),
        "text": "numeric id",
        "kind": "fact",
        "scope": "workspace",
    }
    assert (await backend.get(CTX, "7")).item.id == "7"
    assert await backend.forget(CTX, "7") == 1


@pytest.mark.asyncio
async def test_a_write_named_by_an_idempotency_key_is_kept_once_however_often_it_is_sent() -> None:
    server = ReferenceProvider()
    backend = _backend(server)
    key = str(uuid.uuid4())
    named = MemoryWrite(
        text="deploys on thursdays",
        kind="fact",
        scope="workspace",
        external=False,
        observed_at=datetime.now(UTC),
        idempotency_key=key,
    )

    first = await backend.add(CTX, named)
    second = await backend.add(CTX, named)
    fresh = await backend.add(CTX, _write())

    assert first == second and len(server.items) == 2
    assert key in server.keys and fresh.id != first.id
