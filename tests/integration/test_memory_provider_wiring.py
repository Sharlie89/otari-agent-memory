"""A workspace's memory served by the provider its organization chose, through the one resolver seam.

The provider is the open protocol's reference implementation, served to the real ``otari-protocol`` type over an
httpx ``MockTransport``: connecting it asks its capabilities once, and every tool call and automatic recall after
that reaches it with the capabilities Otari stored, never asking again.
"""

import importlib.util
import sys
import uuid
from collections.abc import Awaitable, Callable, Generator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gateway.adapters.memory_provider_types_adapter import external_memory_provider_types
from gateway.core.config import API_ROOT
from gateway.core.unit_of_work import create_unit_of_work
from gateway.exceptions.memory_exceptions import BACKEND_UNAVAILABLE
from gateway.ports.memory_backend_port import MemoryBackendError, MemoryContext
from gateway.ports.memory_backend_resolver_port import MemoryBackendChooser

from .test_memory_mcp import DEPLOY, _call, _key
from .test_memory_mcp import memory_client as memory_client  # noqa: F401 - the fixture, used by name
from .test_memory_recall import ASK, _last_user_text, _workspace_id
from .test_memory_tool_loop import _chat, _completion, _provider, _switches

PROVIDERS = f"{API_ROOT}/memory/providers"
ORGANIZATION = f"{API_ROOT}/organizations/me/memory/provider"


def _reference() -> Any:
    """The protocol's reference provider the unit suite serves, loaded by path: ``tests/unit`` is no package."""
    path = Path(__file__).parents[1] / "unit" / "_memory_provider_reference.py"
    spec = importlib.util.spec_from_file_location("_memory_provider_reference", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module.ReferenceProvider(capabilities=("member_scope", "search_filters"))


class _Served:
    """The reference provider, and every path it was asked for."""

    def __init__(self) -> None:
        self.provider = _reference()
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        response: httpx.Response = self.provider(request)
        return response


@pytest.fixture
def served(memory_client: TestClient) -> Generator[_Served]:  # noqa: F811 - the fixture above, by name
    server = _Served()
    app = cast(FastAPI, memory_client.app)
    app.state.memory_provider_types = external_memory_provider_types(
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server))
    )
    try:
        yield server
    finally:
        # The app outlives the test on this worker, so the next test gets the build's own types back.
        del app.state.memory_provider_types


def _on_reference_provider(client: TestClient, master: dict[str, str]) -> str:
    """Connect the reference provider and have the organization's workspaces use it; its id."""
    created = client.post(
        PROVIDERS,
        json={
            "name": "Reference memory",
            "type": "otari-protocol",
            "api_base": "https://memory.example",
            "routing_locality": "private",
        },
        headers=master,
    )
    assert created.status_code == 201, created.text
    assert created.json()["capabilities"] == ["member_scope", "search_filters"]
    chosen = client.put(
        ORGANIZATION,
        json={"mode": "external", "provider_id": created.json()["id"], "moves": "all"},
        headers=master,
    )
    assert chosen.status_code == 200, chosen.text
    provider_id: str = created.json()["id"]
    return provider_id


def test_a_workspace_on_a_connected_provider_gets_its_tools_and_recall_served_by_it(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _on_reference_provider(memory_client, master_key_header)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto", auto_recall=True)
    asked_capabilities = served.paths.count("/v1/capabilities")

    proposed = _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    assert proposed["isError"] is False, proposed
    [stored] = served.provider.items.values()
    assert (stored["text"], stored["scope"]) == (DEPLOY, "workspace")

    found = _call(memory_client, headers, "memory_search", query="deploy api", limit=5)
    assert found["isError"] is False, found
    assert [item["text"] for item in found["structuredContent"]["results"]] == [DEPLOY]
    narrowed = _call(memory_client, headers, "memory_search", query="deploy", kind="procedure")
    assert narrowed["isError"] is False, "the provider's stored search_filters let the call through"

    with _provider(_completion(None)) as sent:
        response = _chat(memory_client, headers, messages=[{"role": "user", "content": ASK}])
    assert response.status_code == 200, response.text
    assert DEPLOY in _last_user_text(sent[0])
    assert "/v1/recall" in served.paths

    assert served.paths.count("/v1/capabilities") == asked_capabilities, "no call asks the provider again"


def test_a_switched_off_provider_leaves_the_workspace_with_memory_unavailable(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    provider_id = _on_reference_provider(memory_client, master_key_header)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto")
    off = memory_client.patch(f"{PROVIDERS}/{provider_id}", json={"enabled": False}, headers=master_key_header)
    assert off.status_code == 200, off.text
    calls = len(served.paths)

    found = _call(memory_client, headers, "memory_search", query="deploy")

    assert found["isError"] is True
    assert found["content"][0]["text"] == BACKEND_UNAVAILABLE
    assert len(served.paths) == calls, "nothing reaches a provider that is off"
    assert not any(stored for stored in served.provider.items.values() if stored["text"] == DEPLOY)


def test_otaris_own_memory_still_serves_a_workspace_whose_organization_chose_nothing(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto")

    proposed = _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")

    assert proposed["isError"] is False
    assert served.paths == []
    assert uuid.UUID(proposed["structuredContent"]["proposal_id"])


def test_approving_a_held_write_hands_it_to_the_provider_the_resolver_selects(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _on_reference_provider(memory_client, master_key_header)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="review")
    proposed = _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    assert proposed["structuredContent"]["state"] == "held"
    assert served.provider.items == {}
    workspace_id = _workspace_id(db_session_factory)
    queue = f"{API_ROOT}/workspaces/{workspace_id}/memory/review"

    [held] = memory_client.get(queue, headers=master_key_header).json()["data"]
    approved = memory_client.post(f"{queue}/{held['id']}/approve", headers=master_key_header)

    assert approved.status_code == 204, approved.text
    assert [stored["text"] for stored in served.provider.items.values()] == [DEPLOY]


def _on_chooser(
    client: TestClient, workspace_id: str, call: Callable[[MemoryBackendChooser, MemoryContext], Awaitable[Any]]
) -> Any:
    """``call`` on the chooser the app's container builds, on a Unit of Work of its own, on the app's loop."""
    app = cast(FastAPI, client.app)

    async def run() -> Any:
        async with create_unit_of_work() as uow:
            chooser = app.state.container.resolve(MemoryBackendChooser, None, uow=uow)
            return await call(chooser, MemoryContext(None, uuid.UUID(workspace_id), None))

    portal = client.portal
    assert portal is not None
    return portal.call(run)


def test_a_session_can_be_served_by_a_challenger_the_workspace_could_choose_and_no_other(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    _key(memory_client, master_key_header, db_session_factory)
    workspace_id = _workspace_id(db_session_factory)
    reference = _on_reference_provider(memory_client, master_key_header)
    cloud = memory_client.post(
        PROVIDERS,
        json={
            "name": "Cloud memory",
            "type": "otari-protocol",
            "api_base": "https://cloud.example",
            "routing_locality": "cloud",
        },
        headers=master_key_header,
    ).json()["id"]

    locked = _on_chooser(memory_client, workspace_id, lambda chooser, ctx: chooser.choices(ctx))
    assert (str(locked.current.provider_id), locked.challengers) == (reference, ())

    opened = memory_client.put(
        ORGANIZATION,
        json={
            "mode": "external",
            "provider_id": reference,
            "workspaces_choose_provider": True,
            "allowed_localities": ["local", "private"],
            "moves": "all",
        },
        headers=master_key_header,
    )
    assert opened.status_code == 200, opened.text
    choices = _on_chooser(memory_client, workspace_id, lambda chooser, ctx: chooser.choices(ctx))
    # Otari's own memory may challenge; the cloud provider is outside the organization's localities.
    assert [challenger.provider_id for challenger in choices.challengers] == [None]

    builtin = _on_chooser(memory_client, workspace_id, lambda chooser, ctx: chooser.backend_for_provider(ctx, None))
    assert builtin.name == "otari"
    with pytest.raises(MemoryBackendError, match="locality_not_allowed"):
        _on_chooser(
            memory_client, workspace_id, lambda chooser, ctx: chooser.backend_for_provider(ctx, uuid.UUID(cloud))
        )
