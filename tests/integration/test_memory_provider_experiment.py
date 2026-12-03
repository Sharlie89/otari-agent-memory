"""The experiment that compares memory providers: starting it, serving the challenger arm, and its report.

The challenger is a real provider of the registry: the open protocol's reference provider, served to the
``otari-protocol`` type over an httpx ``MockTransport``, so the comparison goes through the same chooser,
``MemoryAccess`` and external write path as a workspace's own external provider.
"""

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT, CONVERSATION_HEADER
from gateway.models.pricing import ModelPricing
from gateway.services.memory import SessionUsage
from gateway.services.usage_and_telemetry import MemoryUsageLedger

from .test_memory_mcp import DEPLOY, _key
from .test_memory_mcp import memory_client as memory_client  # noqa: F401 - the fixture, used by name
from .test_memory_provider_wiring import ORGANIZATION, PROVIDERS, _Served
from .test_memory_provider_wiring import served as served  # noqa: F401 - the fixture, used by name
from .test_memory_recall import ASK, _last_user_text, _workspace_id
from .test_memory_tool_loop import _chat, _completion, _provider, _switches

SESSIONS = 16


def _url(db_session_factory: Callable[[], Session]) -> str:
    return f"{API_ROOT}/workspaces/{_workspace_id(db_session_factory)}/memory"


def _connect(client: TestClient, master: dict[str, str], *, workspaces_choose: bool = True) -> str:
    """Connect the reference provider beside Otari's own memory, which the organization keeps; its id."""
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
    chosen = client.put(
        ORGANIZATION, json={"mode": "builtin", "workspaces_choose_provider": workspaces_choose}, headers=master
    )
    assert chosen.status_code == 200, chosen.text
    provider_id: str = created.json()["id"]
    return provider_id


def _seed(served: _Served, workspace_id: str) -> None:
    """One item in the provider's own store, which only a session it serves can recall."""
    served.provider.items["seeded"] = {
        "id": "seeded",
        "workspace_id": workspace_id,
        "member_id": None,
        "text": "the challenger remembers: " + DEPLOY,
        "kind": "procedure",
        "scope": "workspace",
    }


def _compare(client: TestClient, master: dict[str, str], url: str, provider: str, **body: Any) -> Any:
    return client.put(f"{url}/experiment", json={"challenger_provider": provider, **body}, headers=master)


def _ask(
    client: TestClient, headers: dict[str, str], sessions: Sequence[str]
) -> tuple[list[Any], list[dict[str, Any]]]:
    with _provider(*(_completion(None) for _ in sessions)) as sent:
        responses = [
            _chat(client, {**headers, CONVERSATION_HEADER: session}, messages=[{"role": "user", "content": ASK}])
            for session in sessions
        ]
    return responses, sent


def _activity(report: dict[str, Any], arm: str) -> dict[str, Any]:
    found: dict[str, Any] = next(item for item in report["activity"] if item["arm"] == arm)
    return found


def test_a_comparison_serves_the_challenger_arm_through_the_registry_and_reports_both_arms(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, auto_recall=True)
    provider = _connect(memory_client, master_key_header)
    _seed(served, _workspace_id(db_session_factory))
    url = _url(db_session_factory)

    started = _compare(memory_client, master_key_header, url, provider, holdout_percent=0)
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["mode"] == "provider_comparison" and body["challenger_provider"] == provider
    assert body["baseline_provider"] == "otari" and body["comparison_blocked"] is None
    assert [(choice["id"], choice["label"]) for choice in body["available_providers"]] == [
        (provider, "Reference memory")
    ]

    responses, sent = _ask(memory_client, headers, [f"task-{index}" for index in range(SESSIONS)])

    arms = [response.headers["Otari-Memory-Arm"] for response in responses]
    assert set(arms) == {"memory", "challenger"}, "no holdout, so no control arm"
    for arm, response, call in zip(arms, responses, sent, strict=True):
        assert ("the challenger remembers" in _last_user_text(call)) is (arm == "challenger")
        assert response.headers["Otari-Memory-Recalled"] == ("1" if arm == "challenger" else "0")
    assert served.paths.count("/v1/recall") == arms.count("challenger")

    report = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    assert report["memory"]["sessions"] == arms.count("memory")
    assert report["challenger"]["sessions"] == arms.count("challenger")
    assert report["tokens"] is None and report["provider_tokens"] is None, "sixteen sessions are too few"
    challenger = _activity(report, "challenger")
    assert challenger["provider"] == provider
    assert challenger["recall"]["calls"] == challenger["recall"]["with_results"] == arms.count("challenger")
    assert challenger["recall"]["mean_latency_ms"] is not None and challenger["fallbacks"] == 0
    own = _activity(report, "memory")
    assert own["provider"] == "otari" and own["recall"]["calls"] == arms.count("memory")
    assert own["recall"]["with_results"] == 0, "nothing is stored in Otari's own memory"


def test_a_challengers_writes_are_held_by_otari_like_a_workspaces_own_external_provider(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, write_policy="review")
    provider = _connect(memory_client, master_key_header)
    url = _url(db_session_factory)
    assert _compare(memory_client, master_key_header, url, provider).status_code == 200
    propose = ("memory_propose", {"text": DEPLOY, "kind": "procedure"})

    arms: list[str] = []
    for index in range(SESSIONS):
        with _provider(_completion(propose), _completion(None)):
            response = _chat(
                memory_client,
                {**headers, CONVERSATION_HEADER: f"writer-{index}"},
                tools=[{"type": "otari_memory"}],
            )
        assert response.status_code == 200, response.text
        arms.append(response.headers["Otari-Memory-Arm"])

    challenger_writes = arms.count("challenger")
    assert challenger_writes > 0
    assert served.provider.items == {}, "the workspace reviews writes and the provider cannot: Otari holds them"
    queue = memory_client.get(f"{url}/review", headers=master_key_header).json()["data"]
    assert len(queue) >= challenger_writes
    report = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    assert _activity(report, "challenger")["add"]["calls"] == challenger_writes
    assert _activity(report, "challenger")["writes_held"] == challenger_writes
    assert _activity(report, "memory")["writes_pending"] == arms.count("memory")


def test_a_challenger_that_stops_answering_costs_its_session_nothing_but_counts_as_a_fallback(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, auto_recall=True)
    provider = _connect(memory_client, master_key_header)
    url = _url(db_session_factory)
    assert _compare(memory_client, master_key_header, url, provider).status_code == 200
    off = memory_client.patch(f"{PROVIDERS}/{provider}", json={"enabled": False}, headers=master_key_header)
    assert off.status_code == 200, off.text

    responses, _ = _ask(memory_client, headers, [f"later-{index}" for index in range(SESSIONS)])

    assert all(response.status_code == 200 for response in responses), "the request goes on without memory"
    arms = [response.headers["Otari-Memory-Arm"] for response in responses]
    assert "/v1/recall" not in served.paths
    report = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    challenger = _activity(report, "challenger")
    assert challenger["recall"]["errors"] == challenger["fallbacks"] == arms.count("challenger") > 0
    assert challenger["recall"]["with_results"] == 0
    assert report["challenger"]["sessions"] == arms.count("challenger"), "its sessions still count as arm B"


def test_a_comparison_starts_only_with_a_challenger_the_workspace_could_choose_and_says_why_not(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    member = _key(memory_client, master_key_header, db_session_factory, memory_on=False)
    url = _url(db_session_factory)
    assert _compare(memory_client, master_key_header, url, str(uuid.uuid4())).status_code in (401, 403)

    _switches(memory_client, db_session_factory, master_key_header)
    default = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    assert default["comparison_blocked"] == "workspaces_may_not_choose", "the organization's default is no choice"
    opened = memory_client.put(
        ORGANIZATION, json={"mode": "builtin", "workspaces_choose_provider": True}, headers=master_key_header
    )
    assert opened.status_code == 200, opened.text
    nothing = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    assert nothing["mode"] is None and nothing["available_providers"] == []
    assert nothing["comparison_blocked"] == "no_other_provider"
    refused = _compare(memory_client, master_key_header, url, "otari")
    assert refused.status_code == 422 and "No other memory provider" in refused.json()["detail"]

    provider = _connect(memory_client, master_key_header, workspaces_choose=False)
    locked = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    assert locked["available_providers"] == [] and locked["comparison_blocked"] == "workspaces_may_not_choose"
    assert "does not let workspaces choose" in locked["comparison_blocked_message"]
    policy = _compare(memory_client, master_key_header, url, provider)
    assert policy.status_code == 422 and "does not let workspaces choose" in policy.json()["detail"]

    allowed = memory_client.put(
        ORGANIZATION, json={"mode": "builtin", "workspaces_choose_provider": True}, headers=master_key_header
    )
    assert allowed.status_code == 200, allowed.text
    assert _compare(memory_client, master_key_header, url, str(uuid.uuid4())).status_code == 422, "not a provider"
    assert memory_client.put(f"{url}/experiment", json={}, headers=master_key_header).status_code == 422
    assert (
        memory_client.put(f"{url}/experiment", json={"holdout_percent": 60}, headers=master_key_header).status_code
        == 422
    )
    assert _compare(memory_client, member, url, provider).status_code in (401, 403), "a member is not a manager"
    assert _compare(memory_client, master_key_header, url, provider).status_code == 200


def test_a_comparison_is_started_stopped_and_left_alone_by_the_switches(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header)
    provider = _connect(memory_client, master_key_header)
    url = _url(db_session_factory)

    first = _compare(memory_client, master_key_header, url, provider, holdout_percent=10).json()
    again = _compare(memory_client, master_key_header, url, provider, holdout_percent=10).json()
    assert again["started_at"] == first["started_at"], "the same comparison keeps running"

    # A switches change that names no holdout leaves a running comparison alone.
    kept = memory_client.put(url, json={"enabled": True}, headers=master_key_header).json()
    assert kept["experiment_challenger_provider"] == provider and kept["experiment_ended_at"] is None
    assert kept["experiment_holdout_percent"] == 10

    stopped = memory_client.delete(f"{url}/experiment", headers=master_key_header)
    assert stopped.status_code == 200 and stopped.json()["ended_at"] is not None
    assert stopped.json()["mode"] == "provider_comparison", "its results stay on show"
    twice = memory_client.delete(f"{url}/experiment", headers=master_key_header).json()
    assert twice["ended_at"] == stopped.json()["ended_at"], "stopping twice changes nothing"

    plain = memory_client.put(f"{url}/experiment", json={"holdout_percent": 20}, headers=master_key_header).json()
    assert plain["mode"] == "memory_vs_none" and plain["challenger_provider"] is None and plain["ended_at"] is None
    restarted = _compare(memory_client, master_key_header, url, provider, holdout_percent=0).json()
    assert restarted["started_at"] != plain["started_at"] and restarted["challenger_provider"] == provider


def test_memory_calls_are_priced_so_cost_can_be_compared_net_of_them(
    memory_client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, auto_recall=True)
    url = _url(db_session_factory)
    started = memory_client.put(f"{url}/experiment", json={"holdout_percent": 50}, headers=master_key_header)
    assert started.status_code == 200, started.text
    _ask(memory_client, headers, [f"priced-{index}" for index in range(8)])

    async def rate(*args: Any, **kwargs: Any) -> ModelPricing:
        return ModelPricing(
            model_key="openai:embed",
            effective_at=datetime(2026, 1, 1, tzinfo=UTC),
            input_price_per_million=Decimal(1),
            output_price_per_million=Decimal(2),
        )

    with patch("gateway.services.usage_and_telemetry._memory_usage.find_model_pricing", new=rate):
        priced = memory_client.get(f"{url}/experiment", headers=master_key_header).json()
    unpriced = memory_client.get(f"{url}/experiment", headers=master_key_header).json()

    assert priced["memory_call_tokens_per_session"] > 0
    assert priced["memory_call_cost_per_session"] > 0
    assert all(call["cost"] > 0 for call in priced["memory_calls"].values())
    assert unpriced["memory_call_cost_per_session"] is None, "a call with no rate leaves the cost unpriced"
    assert unpriced["cost_includes_memory_calls"] is False
    assert json.dumps(priced)


def _flush_provider_calls(client: TestClient) -> None:
    writer = cast(FastAPI, client.app).state.memory_provider_usage
    portal = client.portal
    assert portal is not None
    portal.call(writer.flush)


@pytest.mark.parametrize("pricing", [None, {"per_operation": {"recall": 0.25}}])
def test_a_priced_challengers_calls_are_charged_to_the_sessions_they_served(
    memory_client: TestClient,
    served: _Served,
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
    pricing: dict[str, Any] | None,
) -> None:
    headers = _key(memory_client, master_key_header, db_session_factory)
    _switches(memory_client, db_session_factory, master_key_header, auto_recall=True)
    provider = _connect(memory_client, master_key_header)
    priced = memory_client.patch(f"{PROVIDERS}/{provider}", json={"pricing": pricing}, headers=master_key_header)
    assert priced.status_code == 200, priced.text
    url = _url(db_session_factory)
    assert _compare(memory_client, master_key_header, url, provider, holdout_percent=0).status_code == 200
    responses, _ = _ask(memory_client, headers, [f"task-{index}" for index in range(SESSIONS)])
    _flush_provider_calls(memory_client)
    original = MemoryUsageLedger.sessions

    async def free_model_calls(self: MemoryUsageLedger, *args: Any) -> dict[str, SessionUsage]:
        # The test's chat model has no rate; a known zero leaves only the provider's calls in each session's cost.
        return {label: replace(usage, cost=0.0) for label, usage in (await original(self, *args)).items()}

    with patch.object(MemoryUsageLedger, "sessions", new=free_model_calls):
        report = memory_client.get(f"{url}/experiment", headers=master_key_header).json()

    assert any(response.headers["Otari-Memory-Arm"] == "challenger" for response in responses)
    assert report["memory"]["cost_per_session"] == 0.0, "Otari's own memory makes no provider calls"
    if pricing is None:
        assert report["challenger"]["cost_per_session"] == 0.0
        assert report["cost_includes_provider_calls"] is False, "the challenger answered with no rate"
    else:
        assert report["challenger"]["cost_per_session"] == pytest.approx(0.25), "one priced recall per session"
        assert report["cost_includes_provider_calls"] is True
