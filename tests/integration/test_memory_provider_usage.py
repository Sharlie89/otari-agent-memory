"""Every call to a memory provider Otari does not run is metered: one usage row each, priced only at a set rate.

The provider is the open protocol's reference implementation, served over an httpx ``MockTransport`` as in
``test_memory_provider_wiring.py``. Rows are written by the app's own writer, off the request path; each test
flushes it before reading them back.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT
from gateway.exceptions.memory_exceptions import BUDGET_EXCEEDED
from gateway.models.api_keys import APIKey
from gateway.models.budgets import SCOPE_WORKSPACE, Budget, ScopedBudget
from gateway.models.tenancy import Organization, Workspace
from gateway.models.usage import MemoryProviderCall
from gateway.models.users import User as BillingUser
from gateway.services.memory import ProviderCall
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


# -- Budgets -----------------------------------------------------------------------


def _budgeted(
    db_session_factory: Callable[[], Session], *, max_budget: str, ceiling: str | None = None
) -> tuple[str, str]:
    """Hold the newest key's billed user to ``max_budget``, and its workspace to ``ceiling``; the user and key ids.

    ``_key`` mints keys exempt from budgets, so the key is made to count first.
    """
    with db_session_factory() as session:
        key = session.scalars(select(APIKey).order_by(APIKey.created_at.desc())).first()
        assert key is not None and key.user_id is not None
        key.exclude_from_budget = False
        budget = Budget(max_budget=Decimal(max_budget))
        session.add(budget)
        session.flush()
        user = session.get(BillingUser, key.user_id)
        assert user is not None
        user.budget_id = budget.budget_id
        if ceiling is not None:
            capped = Budget(max_budget=Decimal(ceiling))
            session.add(capped)
            session.flush()
            session.add(
                ScopedBudget(scope_type=SCOPE_WORKSPACE, scope_id=str(key.workspace_id), budget_id=capped.budget_id)
            )
        session.commit()
        return key.user_id, key.id


def _spend(db_session_factory: Callable[[], Session], user_id: str) -> Decimal:
    with db_session_factory() as session:
        user = session.get(BillingUser, user_id)
        assert user is not None
        return user.spend


def _ceiling_spend(db_session_factory: Callable[[], Session]) -> Decimal:
    with db_session_factory() as session:
        ceiling = session.scalars(select(ScopedBudget).where(ScopedBudget.scope_type == SCOPE_WORKSPACE)).one()
        return ceiling.current_spend


def test_a_priced_call_is_charged_to_the_budgets_of_the_key_that_made_it(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    user_id, key_id = _budgeted(db_session_factory, max_budget="10", ceiling="10")
    _connect(memory_client, master_key_header, pricing={"per_call": 0.25})
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto")

    _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    _call(memory_client, headers, "memory_search", query="deploy", limit=5)
    _flush(memory_client)

    assert _spend(db_session_factory, user_id) == Decimal("0.5")
    assert _ceiling_spend(db_session_factory) == Decimal("0.5")
    rows = _rows(db_session_factory)
    assert all(row.counts_toward_budget and row.api_key_id == key_id for row in rows)
    assert {str(row.member_id) for row in rows} == {user_id}


def test_a_spent_budget_stops_priced_calls_as_it_stops_a_model_request(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    user_id, _ = _budgeted(db_session_factory, max_budget="0.3")
    _connect(memory_client, master_key_header, pricing={"per_call": 0.25})
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto", auto_recall=True)

    assert _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")["isError"] is False
    _flush(memory_client)
    assert _call(memory_client, headers, "memory_search", query="deploy", limit=5)["isError"] is False
    _flush(memory_client)
    assert _spend(db_session_factory, user_id) == Decimal("0.5"), "the call in flight when it ran out is charged"
    asked = len(served.paths)

    refused = _call(memory_client, headers, "memory_search", query="deploy", limit=5)
    with _provider(_completion(None)):
        chat = _chat(memory_client, headers, messages=[{"role": "user", "content": ASK}])
    _flush(memory_client)

    assert refused["isError"] is True
    assert refused["content"][0]["text"] == BUDGET_EXCEEDED
    # The request itself is refused by the same spent budget before memory is asked anything.
    assert chat.status_code == 403
    assert chat.headers["Otari-Error-Code"] == "budget_exceeded"
    assert len(served.paths) == asked, "the provider is not called past the budget"
    assert _rows(db_session_factory)[-1].outcome == "over_budget"
    assert _spend(db_session_factory, user_id) == Decimal("0.5"), "a refused call costs nothing"


def test_an_exempt_key_records_the_cost_and_charges_nothing(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    user_id, _ = _budgeted(db_session_factory, max_budget="0.1")
    with db_session_factory() as session:
        for key in session.scalars(select(APIKey)):
            key.exclude_from_budget = True
        session.commit()
    _connect(memory_client, master_key_header, pricing={"per_call": 0.25})
    _switches(memory_client, db_session_factory, master_key_header, write_policy="auto")

    for _ in range(2):
        assert _call(memory_client, headers, "memory_search", query="deploy", limit=5)["isError"] is False
        _flush(memory_client)

    assert _spend(db_session_factory, user_id) == Decimal(0)
    assert [(row.cost, row.counts_toward_budget) for row in _rows(db_session_factory)] == [
        (Decimal("0.25"), False),
        (Decimal("0.25"), False),
    ]


@pytest.mark.parametrize("exempt", [True, False])
def test_an_approved_write_is_charged_as_the_key_that_proposed_it_stands_now(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
    exempt: bool,
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    user_id, key_id = _budgeted(db_session_factory, max_budget="10")
    _connect(memory_client, master_key_header, pricing={"per_call": 0.25})
    _switches(memory_client, db_session_factory, master_key_header, write_policy="review")
    proposed = _call(memory_client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    assert proposed["structuredContent"]["state"] == "held"
    # The key's exemption changes while the write waits; the approval reads it as it is then.
    with db_session_factory() as session:
        key = session.get(APIKey, key_id)
        assert key is not None
        key.exclude_from_budget = exempt
        session.commit()
    queue = f"{API_ROOT}/workspaces/{_workspace_id(db_session_factory)}/memory/review"
    [held] = memory_client.get(queue, headers=master_key_header).json()["data"]

    approved = memory_client.post(f"{queue}/{held['id']}/approve", headers=master_key_header)
    _flush(memory_client)

    assert approved.status_code == 204, approved.text
    [added] = [row for row in _rows(db_session_factory) if row.operation == "add"]
    assert (added.api_key_id, added.cost, added.counts_toward_budget) == (key_id, Decimal("0.25"), not exempt)
    assert _spend(db_session_factory, user_id) == (Decimal(0) if exempt else Decimal("0.25"))


def _charge(client: TestClient, call: ProviderCall) -> None:
    writer = cast(MemoryProviderUsageWriter, cast(FastAPI, client.app).state.memory_provider_usage)
    writer.record(call)
    _flush(client)


def _provider_call(workspace_id: uuid.UUID, member_id: uuid.UUID | None, cost: str) -> ProviderCall:
    return ProviderCall(
        workspace_id=workspace_id,
        # A removed provider, whose name the row keeps.
        provider_id=None,  # type: ignore[arg-type]
        provider_name="Team memory",
        provider_type="otari-protocol",
        operation="add",
        outcome="ok",
        latency_ms=12,
        results=None,
        api_key_id=None,
        session_id=None,
        cost=Decimal(cost),
        at=datetime.now(UTC),
        member_id=member_id,
    )


def test_a_call_no_key_made_is_charged_to_the_member_it_ran_as_or_else_to_the_workspace(
    memory_client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    _key(memory_client, master_key_header, db_session_factory)
    user_id, _ = _budgeted(db_session_factory, max_budget="10", ceiling="10")
    workspace_id = uuid.UUID(_workspace_id(db_session_factory))
    _charge(memory_client, _provider_call(workspace_id, uuid.UUID(user_id), "0.2"))
    _charge(memory_client, _provider_call(workspace_id, None, "0.3"))

    assert _spend(db_session_factory, user_id) == Decimal("0.2"), "an approval or a dashboard call bills its member"
    assert _ceiling_spend(db_session_factory) == Decimal("0.5"), "a call about the whole workspace bills it alone"


def test_a_charge_after_a_window_ended_lands_in_the_new_window(
    memory_client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    _key(memory_client, master_key_header, db_session_factory)
    user_id, _ = _budgeted(db_session_factory, max_budget="10", ceiling="10")
    workspace_id = uuid.UUID(_workspace_id(db_session_factory))
    ended = datetime.now(UTC) - timedelta(hours=1)
    with db_session_factory() as session:
        user = session.get(BillingUser, user_id)
        assert user is not None
        user.spend = Decimal(9)
        user.next_budget_reset_at = ended
        budget = session.get(Budget, user.budget_id)
        assert budget is not None
        budget.budget_duration_sec = 86_400
        ceiling = session.scalars(select(ScopedBudget).where(ScopedBudget.scope_type == SCOPE_WORKSPACE)).one()
        ceiling.current_spend = Decimal(9)
        ceiling.period_end = ended
        session.get(Budget, ceiling.budget_id).budget_duration_sec = 86_400  # type: ignore[union-attr]
        session.commit()

    _charge(memory_client, _provider_call(workspace_id, uuid.UUID(user_id), "0.2"))

    assert _spend(db_session_factory, user_id) == Decimal("0.2")
    assert _ceiling_spend(db_session_factory) == Decimal("0.2")
    with db_session_factory() as session:
        user = session.get(BillingUser, user_id)
        assert user is not None and user.next_budget_reset_at is not None
        assert user.next_budget_reset_at > datetime.now(UTC)
