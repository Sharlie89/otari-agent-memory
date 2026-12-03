"""Every call to a memory provider Otari does not run is metered: one usage row each, priced only at a set rate.

The provider is the open protocol's reference implementation, served over an httpx ``MockTransport`` as in
``test_memory_provider_wiring.py``. Rows are written by the app's own writer, off the request path; each test
flushes it before reading them back.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT
from gateway.models.tenancy import Organization, Workspace
from gateway.models.usage import MemoryProviderCall
from gateway.services.usage_and_telemetry import MemoryProviderUsageWriter

from .test_memory_mcp import DEPLOY, _call, _key
from .test_memory_mcp import memory_client as memory_client  # noqa: F401 - the fixture, used by name
from .test_memory_provider_wiring import ORGANIZATION, PROVIDERS, _Served
from .test_memory_provider_wiring import served as served  # noqa: F401 - the fixture, used by name
from .test_memory_recall import ASK, _workspace_id
from .test_memory_tool_loop import _chat, _completion, _provider, _switches

USAGE = f"{API_ROOT}/organizations/me/usage/memory-providers"


def _connect(client: TestClient, master: dict[str, str], *, pricing: dict[str, Any] | None = None) -> str:
    """Connect the reference provider, priced as given, and have the organization's workspaces use it."""
    body: dict[str, Any] = {
        "name": "Reference memory",
        "type": "otari-protocol",
        "api_base": "https://memory.example",
        "routing_locality": "private",
    }
    if pricing is not None:
        body["pricing"] = pricing
    created = client.post(PROVIDERS, json=body, headers=master)
    assert created.status_code == 201, created.text
    chosen = client.put(
        ORGANIZATION, json={"mode": "external", "provider_id": created.json()["id"], "moves": "all"}, headers=master
    )
    assert chosen.status_code == 200, chosen.text
    provider_id: str = created.json()["id"]
    return provider_id


def _flush(client: TestClient) -> None:
    """Write what the app's writer has queued, on the app's loop."""
    writer = cast(MemoryProviderUsageWriter, cast(FastAPI, client.app).state.memory_provider_usage)
    portal = client.portal
    assert portal is not None
    portal.call(writer.flush)


def _rows(db_session_factory: Callable[[], Session]) -> list[MemoryProviderCall]:
    with db_session_factory() as session:
        return list(session.scalars(select(MemoryProviderCall).order_by(MemoryProviderCall.created_at)))


def test_each_call_to_a_priced_provider_is_a_row_priced_at_its_rate(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    provider_id = _connect(
        memory_client, master_key_header, pricing={"per_call": 0.001, "per_operation": {"search": 0.004}}
    )
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto", auto_recall=True)

    assert _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")["isError"] is False
    assert _call(memory_client, headers, "memory_search", query="deploy api", limit=5)["isError"] is False
    with _provider(_completion(None)):
        assert _chat(memory_client, headers, messages=[{"role": "user", "content": ASK}]).status_code == 200
    _flush(memory_client)

    rows = _rows(db_session_factory)
    by_operation = {row.operation: row for row in rows}
    assert {"add", "search", "recall"} <= by_operation.keys()
    assert {str(row.provider_id) for row in rows} == {provider_id}
    assert by_operation["search"].cost == Decimal("0.004")
    assert by_operation["add"].cost == Decimal("0.001")
    assert by_operation["search"].results == 1
    assert all(row.outcome == "ok" and row.workspace_id == uuid.UUID(_workspace_id(db_session_factory)) for row in rows)
    # Only counts and ids: what an agent wrote never lands in a usage row.
    for row in rows:
        assert DEPLOY not in repr(
            {column: getattr(row, column) for column in MemoryProviderCall.__table__.columns.keys()}
        )

    report = memory_client.get(USAGE, headers=master_key_header)
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["totals"]["calls"] == len(rows)
    assert body["totals"]["priced_calls"] == len(rows)
    assert body["totals"]["cost"] == pytest.approx(float(sum((row.cost or Decimal(0)) for row in rows)))
    [provider] = body["providers"]
    assert (provider["provider_id"], provider["provider_name"]) == (provider_id, "Reference memory")
    assert {operation["operation"] for operation in provider["operations"]} >= {"add", "search", "recall"}

    narrowed = memory_client.get(
        USAGE, params={"workspace_id": _workspace_id(db_session_factory)}, headers=master_key_header
    )
    assert narrowed.json()["totals"] == body["totals"]
    foreign = memory_client.get(USAGE, params={"workspace_id": str(uuid.uuid4())}, headers=master_key_header)
    assert foreign.status_code == 404


def test_a_provider_with_no_rate_is_counted_and_timed_and_never_priced(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _connect(memory_client, master_key_header)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto")

    _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    _call(memory_client, headers, "memory_search", query="deploy", limit=5)
    _flush(memory_client)

    rows = _rows(db_session_factory)
    assert len(rows) == 2
    assert all(row.cost is None and row.latency_ms >= 0 for row in rows)
    totals = memory_client.get(USAGE, headers=master_key_header).json()["totals"]
    assert (totals["calls"], totals["cost"], totals["priced_calls"], totals["unpriced_calls"]) == (2, None, 0, 2)


def test_otaris_own_memory_writes_no_provider_rows(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto")

    _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    _flush(memory_client)

    assert _rows(db_session_factory) == []
    assert memory_client.get(USAGE, headers=master_key_header).json()["providers"] == []


def test_the_read_covers_the_callers_organization_and_no_other(
    memory_client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    assert memory_client.get(f"{API_ROOT}/organizations/me", headers=master_key_header).status_code == 200
    own = uuid.UUID(_workspace_id(db_session_factory))
    with db_session_factory() as session:
        other = Organization(name="Elsewhere", slug=f"elsewhere-{uuid.uuid4().hex[:6]}")
        session.add(other)
        session.commit()
        foreign = Workspace(name="Elsewhere one", organization_id=other.id)
        session.add(foreign)
        session.commit()
        for workspace_id, name in ((own, "Ours"), (foreign.id, "Theirs")):
            session.add(
                MemoryProviderCall(
                    workspace_id=workspace_id,
                    provider_id=None,
                    provider_name=name,
                    provider_type="otari-protocol",
                    operation="recall",
                    outcome="timeout",
                    latency_ms=3000,
                    created_at=datetime.now(UTC),
                )
            )
        session.commit()

    body = memory_client.get(USAGE, headers=master_key_header).json()

    assert [provider["provider_name"] for provider in body["providers"]] == ["Ours"]
    assert body["totals"]["outcomes"] == {"timeout": 1}
    assert body["totals"]["failures"] == 1
    assert body["totals"]["cost"] is None


def test_a_providers_rate_is_kept_returned_and_removed(
    memory_client: TestClient, served: _Served, master_key_header: dict[str, str]
) -> None:
    provider_id = _connect(memory_client, master_key_header, pricing={"per_operation": {"recall": 0.0005}})
    [listed] = memory_client.get(PROVIDERS, headers=master_key_header).json()["data"]
    assert listed["pricing"] == {"per_call": None, "per_operation": {"recall": 0.0005}}

    changed = memory_client.patch(
        f"{PROVIDERS}/{provider_id}", json={"pricing": {"per_call": 0.002}}, headers=master_key_header
    )
    assert changed.json()["pricing"] == {"per_call": 0.002, "per_operation": {}}
    kept = memory_client.patch(f"{PROVIDERS}/{provider_id}", json={"enabled": True}, headers=master_key_header)
    assert kept.json()["pricing"] == {"per_call": 0.002, "per_operation": {}}, "a patch without pricing keeps it"
    removed = memory_client.patch(f"{PROVIDERS}/{provider_id}", json={"pricing": None}, headers=master_key_header)
    assert removed.json()["pricing"] is None


@pytest.mark.parametrize(
    "pricing",
    [{"per_call": -0.01}, {"per_call": 101}, {"per_operation": {"summarize": 0.1}}, {"per_call": "lots"}],
)
def test_a_rate_out_of_bounds_is_refused(
    memory_client: TestClient, served: _Served, master_key_header: dict[str, str], pricing: dict[str, Any]
) -> None:
    created = memory_client.post(
        PROVIDERS,
        json={
            "name": "Priced memory",
            "type": "otari-protocol",
            "api_base": "https://memory.example",
            "routing_locality": "private",
            "pricing": pricing,
        },
        headers=master_key_header,
    )
    assert created.status_code == 422, created.text
