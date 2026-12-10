"""Memory providers over HTTP: the operator connects them, an organization and a workspace choose one.

No provider type ships in this build, so a fake type is registered on the app for these tests: its probe answers
with whatever capabilities a test sets, or refuses. What is asserted is what each level may do, what the dashboard
is told, that no response carries a key, and what the request path is handed when it selects a workspace's
provider.
"""

import uuid
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlmodel import col

from gateway.api.deps import build_memory_provider_service
from gateway.core.config import API_ROOT
from gateway.core.unit_of_work import create_unit_of_work
from gateway.models.memory import MemoryProvider, MemoryWorkspaceSettings
from gateway.models.tenancy import DashboardSession, Organization, OrganizationMember, User, Workspace
from gateway.ports.memory_backend_port import MemoryBackendError, MemoryBackendSetupError, MemoryCapability
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from gateway.services.memory import (
    ExternalProviderConfig,
    MemoryProviderType,
    MemoryProviderTypes,
    ProviderSettingField,
    SelectedMemoryProvider,
)

from .test_memory_mcp import DEPLOY, _call, _consolidate, _key
from .test_memory_mcp import memory_client as memory_client  # noqa: F401 - the fixture, used by name
from .test_memory_tool_loop import _switches

PROVIDERS = f"{API_ROOT}/memory/providers"
ORGANIZATION = f"{API_ROOT}/organizations/me/memory/provider"
KEY = "mem-provider-secret-9876"

# What the fake provider answers its connection test with; None refuses it, and an error is raised as it is.
_answers: dict[str, frozenset[MemoryCapability] | MemoryBackendError | None] = {}


async def _probe(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
    answer = _answers.get(config.name, frozenset({MemoryCapability.SEARCH_FILTERS}))
    if answer is None:
        raise MemoryBackendError("refused")
    if isinstance(answer, MemoryBackendError):
        raise answer
    return answer


def _build(config: ExternalProviderConfig, settings: Any) -> Any:
    return config


# What each connection test was handed as options, in order.
_probed_options: list[dict[str, Any]] = []


async def _probe_mapped(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
    _probed_options.append(dict(config.options))
    return frozenset({MemoryCapability.TOMBSTONES}) if config.options.get("mode") == "graph" else frozenset()


def _check_mapped(values: Any) -> dict[str, Any]:
    if set(values) != {"mode"} or values["mode"] not in ("graph", "flat"):
        raise ValueError("Mapped memory takes one option, mode: graph or flat.")
    return dict(values)


MAPPED = MemoryProviderType(
    type="mapped", label="Mapped memory", build=_build, probe=_probe_mapped, check_options=_check_mapped
)

TOP_K = ProviderSettingField(name="top_k", label="Results", kind="integer", default=5, minimum=1, maximum=50)
FAKE = MemoryProviderType(
    type="fake",
    label="Fake memory",
    build=_build,
    probe=_probe,
    default_capabilities=frozenset({MemoryCapability.FEEDBACK}),
    settings=(TOP_K,),
)


@pytest.fixture
def client(memory_client: TestClient) -> Generator[TestClient]:  # noqa: F811 - the fixture above, by name
    app = cast(FastAPI, memory_client.app)
    app.state.memory_provider_types = MemoryProviderTypes([FAKE, MAPPED])
    _answers.clear()
    _probed_options.clear()
    try:
        yield memory_client
    finally:
        # The app outlives the test on this worker, so the next test gets the build's own types back.
        del app.state.memory_provider_types


def _create(client: TestClient, headers: dict[str, str], **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "cloud-memory",
        "type": "fake",
        "api_base": "https://memory.example/v1",
        "api_key": KEY,
        "routing_locality": "cloud",
        **fields,
    }
    response = client.post(PROVIDERS, json=body, headers=headers)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def _workspace(db_session_factory: Callable[[], Session]) -> tuple[uuid.UUID, uuid.UUID]:
    with db_session_factory() as session:
        workspace = session.scalars(select(Workspace)).first()
        assert workspace is not None
        return workspace.id, workspace.organization_id


def _workspace_url(workspace_id: uuid.UUID) -> str:
    return f"{API_ROOT}/workspaces/{workspace_id}/memory/provider"


def _choose_for_organization(client: TestClient, headers: dict[str, str], **body: Any) -> dict[str, Any]:
    """Choose for the organization, confirming that every workspace it moves goes along unless told otherwise."""
    response = client.put(ORGANIZATION, json={"moves": "all", **body}, headers=headers)
    assert response.status_code == 200, response.text
    chosen: dict[str, Any] = response.json()
    return chosen


def _select(client: TestClient, organization_id: uuid.UUID, workspace_id: uuid.UUID) -> SelectedMemoryProvider:
    """What the request path would be handed, selected on the app's own loop."""
    app = cast(FastAPI, client.app)
    types = app.state.memory_provider_types

    async def select_now() -> SelectedMemoryProvider:
        async with create_unit_of_work() as uow:
            return await build_memory_provider_service(uow, types, app.state.config).select(
                organization_id, workspace_id
            )

    portal = client.portal
    assert portal is not None
    return portal.call(select_now)


def _member_session(session_factory: Callable[[], Session]) -> str:
    """A plain member of the default organization holding a dashboard session, and its cookie."""
    with session_factory() as session:
        organization_id = session.query(Organization).filter(col(Organization.slug) == "default").one().id
        user = User(email=f"{uuid.uuid4().hex[:8]}@example.test", active_organization_id=organization_id)
        session.add(user)
        session.flush()
        session.add(
            OrganizationMember(organization_id=organization_id, user_id=user.id, role="member", status="active")
        )
        token = f"otari-sess-{user.id}"
        session.add(
            DashboardSession(
                token_hash=hash_session_token(token),
                user_id=user.id,
                created_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(hours=12),
            )
        )
        session.commit()
        return token


# -- The operator ------------------------------------------------------------------


def test_with_nothing_connected_the_list_offers_the_types_this_build_has(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    response = client.get(PROVIDERS, headers=master_key_header)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"] == []
    assert [(t["type"], t["takes_options"]) for t in body["types"]] == [("fake", False), ("mapped", True)]
    assert body["types"][0]["settings"][0]["name"] == "top_k"


def test_anyone_but_the_operator_finds_no_such_surface(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    client.cookies.set(SESSION_COOKIE_NAME, _member_session(db_session_factory))
    try:
        read = client.get(PROVIDERS)
        write = client.post(PROVIDERS, json={"name": "x", "type": "fake", "routing_locality": "cloud"})
    finally:
        client.cookies.clear()

    assert (read.status_code, write.status_code) == (404, 404)
    assert client.get(PROVIDERS).status_code == 401


def test_a_connected_provider_keeps_its_key_encrypted_and_stores_what_it_declared(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    created = _create(client, master_key_header, api_base="https://user:pw@memory.example/v1?token=t")

    assert KEY not in str(created)
    assert (created["api_key_last4"], created["has_api_key"]) == ("9876", True)
    assert created["api_base"] == "https://memory.example/v1"
    assert created["capabilities"] == ["search_filters"]
    assert created["capabilities_checked_at"] is not None
    assert KEY not in client.get(PROVIDERS, headers=master_key_header).text
    with db_session_factory() as session:
        row = session.get(MemoryProvider, uuid.UUID(created["id"]))
        assert row is not None
        assert row.encrypted_api_key is not None and KEY not in row.encrypted_api_key


def test_a_provider_that_does_not_answer_starts_on_its_types_defaults_until_a_test_succeeds(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    _answers["cloud-memory"] = None
    created = _create(client, master_key_header)
    assert (created["capabilities"], created["capabilities_checked_at"]) == (["feedback"], None)

    failed = client.post(f"{PROVIDERS}/{created['id']}/test", headers=master_key_header).json()
    assert (failed["ok"], failed["message"]) == (False, "The provider refused the connection test.")

    _answers["cloud-memory"] = MemoryBackendSetupError(
        "The memory server does not list the tools it needs: memory_erase."
    )
    incomplete = client.post(f"{PROVIDERS}/{created['id']}/test", headers=master_key_header).json()
    assert (incomplete["ok"], incomplete["message"]) == (
        False,
        "The memory server does not list the tools it needs: memory_erase.",
    )

    _answers["cloud-memory"] = frozenset({MemoryCapability.TOMBSTONES, MemoryCapability.HISTORY})
    passed = client.post(f"{PROVIDERS}/{created['id']}/test", headers=master_key_header).json()
    assert (passed["ok"], passed["capabilities"]) == (True, ["history", "tombstones"])
    [row] = client.get(PROVIDERS, headers=master_key_header).json()["data"]
    assert row["capabilities"] == ["history", "tombstones"]


@pytest.mark.parametrize(
    ("fields", "status_code", "problem"),
    [
        ({"type": "not-installed"}, 422, "No memory provider type"),
        ({"api_base": None}, 422, "needs an address"),
        ({"api_base": "ftp://memory.example"}, 422, "http(s)"),
        ({"enabled": False, "is_default": True}, 422, "cannot be the default"),
        ({"routing_locality": "moon"}, 422, ""),
    ],
)
def test_a_provider_that_could_not_work_is_refused(
    client: TestClient, master_key_header: dict[str, str], fields: dict[str, Any], status_code: int, problem: str
) -> None:
    body = {"name": "cloud-memory", "type": "fake", "api_base": "https://memory.example", "routing_locality": "cloud"}
    response = client.post(PROVIDERS, json={**body, **fields}, headers=master_key_header)

    assert response.status_code == status_code, response.text
    assert problem in response.text


def test_a_name_is_taken_once(client: TestClient, master_key_header: dict[str, str]) -> None:
    _create(client, master_key_header)

    response = client.post(
        PROVIDERS,
        json={"name": "cloud-memory", "type": "fake", "api_base": "https://other.example", "routing_locality": "cloud"},
        headers=master_key_header,
    )

    assert response.status_code == 409


def test_one_provider_is_the_default_at_a_time_and_a_new_address_drops_the_key(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    first = _create(client, master_key_header, is_default=True)
    second = _create(client, master_key_header, name="local-memory", routing_locality="local")

    made = client.patch(f"{PROVIDERS}/{second['id']}", json={"is_default": True}, headers=master_key_header)
    assert made.status_code == 200, made.text
    rows = {row["name"]: row for row in client.get(PROVIDERS, headers=master_key_header).json()["data"]}
    assert (rows["cloud-memory"]["is_default"], rows["local-memory"]["is_default"]) == (False, True)

    renamed = client.patch(f"{PROVIDERS}/{first['id']}", json={"name": "renamed"}, headers=master_key_header).json()
    assert renamed["has_api_key"] is True
    moved = client.patch(
        f"{PROVIDERS}/{first['id']}", json={"api_base": "https://elsewhere.example"}, headers=master_key_header
    ).json()
    assert (moved["has_api_key"], moved["api_key_last4"]) == (False, None)


def test_a_provider_is_removed_only_once_nobody_uses_it(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    created = _create(client, master_key_header, is_default=True)
    url = f"{PROVIDERS}/{created['id']}"

    refused_default = client.delete(url, headers=master_key_header)
    assert refused_default.status_code == 409 and "default" in refused_default.text

    client.patch(url, json={"is_default": False}, headers=master_key_header)
    _choose_for_organization(client, master_key_header, mode="external", provider_id=created["id"])
    refused_chosen = client.delete(url, headers=master_key_header)
    assert refused_chosen.status_code == 409 and "1 organization(s)" in refused_chosen.text
    assert client.get(PROVIDERS, headers=master_key_header).json()["data"][0]["organizations"] == 1

    _choose_for_organization(client, master_key_header, mode="inherit")
    assert client.delete(url, headers=master_key_header).status_code == 204
    assert client.delete(url, headers=master_key_header).status_code == 404


# -- The organization ----------------------------------------------------------------


def test_an_organization_inherits_otaris_own_memory_until_it_chooses(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    body = client.get(ORGANIZATION, headers=master_key_header).json()

    assert (body["mode"], body["workspaces_choose_provider"], body["allowed_localities"]) == ("inherit", False, None)
    assert (body["effective"]["kind"], body["effective"]["source"]) == ("builtin", "deployment")
    assert [option["kind"] for option in body["options"]] == ["builtin"]


def test_an_organization_cannot_choose_a_provider_its_own_localities_leave_out(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    created = _create(client, master_key_header)

    refused = client.put(
        ORGANIZATION,
        json={"mode": "external", "provider_id": created["id"], "allowed_localities": ["local"]},
        headers=master_key_header,
    )
    assert refused.status_code == 422 and "does not allow" in refused.text

    chosen = _choose_for_organization(client, master_key_header, mode="external", provider_id=created["id"])
    assert (chosen["effective"]["name"], chosen["effective"]["source"]) == ("cloud-memory", "organization")
    assert chosen["effective"]["routing_locality"] == "cloud"


def test_a_default_the_organizations_localities_leave_out_shows_as_unavailable(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    _create(client, master_key_header, is_default=True)

    chosen = _choose_for_organization(client, master_key_header, mode="inherit", allowed_localities=["local"])

    assert chosen["deployment_default"]["allowed"] is False
    assert (chosen["effective"]["available"], chosen["effective"]["unavailable_reason"]) == (
        False,
        "locality_not_allowed",
    )


# -- The workspace -------------------------------------------------------------------


def test_a_workspace_chooses_only_where_its_organization_lets_it(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, _ = _workspace(db_session_factory)
    created = _create(client, master_key_header)
    url = _workspace_url(workspace_id)

    locked = client.put(url, json={"mode": "external", "provider_id": created["id"]}, headers=master_key_header)
    assert locked.status_code == 403

    _choose_for_organization(client, master_key_header, mode="builtin", workspaces_choose_provider=True)
    chosen = client.put(
        url,
        json={"mode": "external", "provider_id": created["id"], "settings": {"top_k": 9}},
        headers=master_key_header,
    )
    assert chosen.status_code == 200, chosen.text
    body = chosen.json()
    assert (body["effective"]["name"], body["effective"]["source"], body["may_choose"]) == (
        "cloud-memory",
        "workspace",
        True,
    )
    assert body["settings"] == {"top_k": 9}
    assert body["organization_provider"]["kind"] == "builtin"
    assert body["supported_switches"]["recall_min_similarity"] is False


def test_a_workspace_setting_the_provider_does_not_declare_is_refused(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, _ = _workspace(db_session_factory)
    created = _create(client, master_key_header, is_default=True)
    url = _workspace_url(workspace_id)

    unknown = client.put(url, json={"mode": "inherit", "settings": {"depth": 3}}, headers=master_key_header)
    out_of_range = client.put(url, json={"mode": "inherit", "settings": {"top_k": 99}}, headers=master_key_header)
    assert (unknown.status_code, out_of_range.status_code) == (422, 422)

    _choose_for_organization(client, master_key_header, mode="builtin")
    builtin = client.put(url, json={"mode": "inherit", "settings": {"top_k": 3}}, headers=master_key_header)
    assert builtin.status_code == 422 and "takes no provider settings" in builtin.text
    assert created["is_default"] is True


def test_a_switch_the_workspaces_provider_does_not_take_cannot_be_changed_and_tombstone_days_always_can(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, _ = _workspace(db_session_factory)
    switches = f"{API_ROOT}/workspaces/{workspace_id}/memory"
    base = {"enabled": True, "workspace_scope_enabled": True, "write_policy": "auto"}
    assert client.put(switches, json=base, headers=master_key_header).status_code == 200
    _create(client, master_key_header, is_default=True, moves="all")

    as_read = client.put(switches, json={**base, "recall_min_similarity": 0.65}, headers=master_key_header)
    tombstones = client.put(switches, json={**base, "tombstone_days": 30}, headers=master_key_header)
    changed = client.put(switches, json={**base, "recall_min_similarity": 0.8}, headers=master_key_header)

    assert as_read.status_code == 200, as_read.text
    assert tombstones.status_code == 200 and tombstones.json()["tombstone_days"] == 30
    assert changed.status_code == 422
    assert "recall_min_similarity" in changed.text
    supported = client.get(_workspace_url(workspace_id), headers=master_key_header).json()["supported_switches"]
    assert "tombstone_days" not in supported


# -- Moving workspaces takes a confirmation --------------------------------------------


def _second_workspace(db_session_factory: Callable[[], Session], organization_id: uuid.UUID) -> uuid.UUID:
    """Another workspace of the organization that set up memory and holds none."""
    with db_session_factory() as session:
        workspace = Workspace(name=f"Second {uuid.uuid4().hex[:6]}", organization_id=organization_id)
        session.add(workspace)
        session.flush()
        session.add(MemoryWorkspaceSettings(workspace_id=workspace.id, organization_id=organization_id, enabled=True))
        session.commit()
        return workspace.id


def _holding_memory(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    """The default workspace, with memory on and one entry in Otari's own store."""
    headers = _key(client, master_key_header, db_session_factory)
    _switches(client, db_session_factory, master_key_header, write_policy="auto")
    proposed = _call(client, headers, "memory_propose", text=DEPLOY, kind="procedure")
    assert proposed["isError"] is False, proposed
    assert _consolidate(client) == 1


def test_a_new_default_shows_its_impact_and_is_refused_until_confirmed(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    _holding_memory(client, master_key_header, db_session_factory)
    second = _second_workspace(db_session_factory, organization_id)
    created = _create(client, master_key_header)

    impact = client.post(f"{PROVIDERS}/default/impact", json={"provider_id": created["id"]}, headers=master_key_header)
    assert impact.status_code == 200, impact.text
    body = impact.json()
    assert (body["workspaces"], body["workspaces_with_memory"], body["organizations"]) == (2, 1, 1)
    assert (body["organizations_with_memory"], body["requires_confirmation"]) == (1, True)
    [group] = body["groups"]
    assert (group["from_name"], group["to_name"], group["workspaces"]) == ("Otari", "cloud-memory", 2)

    refused = client.patch(f"{PROVIDERS}/{created['id']}", json={"is_default": True}, headers=master_key_header)
    assert refused.status_code == 409 and "2 workspace(s)" in refused.text
    assert client.get(PROVIDERS, headers=master_key_header).json()["data"][0]["is_default"] is False

    kept = client.patch(
        f"{PROVIDERS}/{created['id']}", json={"is_default": True, "moves": "keep_existing"}, headers=master_key_header
    )
    assert kept.status_code == 200, kept.text
    holder = client.get(_workspace_url(workspace_id), headers=master_key_header).json()
    assert (holder["pinned"], holder["mode"], holder["effective"]["kind"]) == (True, "builtin", "builtin")
    moved = client.get(_workspace_url(second), headers=master_key_header).json()
    assert (moved["pinned"], moved["effective"]["name"]) == (False, "cloud-memory")


def test_an_organizations_new_provider_moves_its_workspaces_only_once_confirmed(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    _holding_memory(client, master_key_header, db_session_factory)
    created = _create(client, master_key_header)
    change = {"mode": "external", "provider_id": created["id"]}

    impact = client.post(f"{ORGANIZATION}/impact", json=change, headers=master_key_header).json()
    refused = client.put(ORGANIZATION, json=change, headers=master_key_header)
    assert (impact["workspaces"], impact["workspaces_with_memory"]) == (1, 1)
    assert refused.status_code == 409

    applied = client.put(ORGANIZATION, json={**change, "moves": "all"}, headers=master_key_header)
    assert applied.status_code == 200, applied.text
    workspace = client.get(_workspace_url(workspace_id), headers=master_key_header).json()
    assert (workspace["pinned"], workspace["effective"]["name"]) == (False, "cloud-memory")
    assert organization_id == uuid.UUID(applied.json()["organization_id"])


def test_a_pinned_workspace_keeps_its_choice_when_saving_settings_and_inheriting_ends_the_pin(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, _ = _workspace(db_session_factory)
    _holding_memory(client, master_key_header, db_session_factory)
    created = _create(client, master_key_header)
    _choose_for_organization(
        client, master_key_header, mode="external", provider_id=created["id"], moves="keep_existing"
    )
    url = _workspace_url(workspace_id)

    resent = client.put(url, json={"mode": "builtin"}, headers=master_key_header)
    assert resent.status_code == 200 and resent.json()["pinned"] is True

    inherited = client.put(url, json={"mode": "inherit"}, headers=master_key_header).json()
    assert (inherited["pinned"], inherited["effective"]["name"]) == (False, "cloud-memory")
    assert client.put(url, json={"mode": "builtin"}, headers=master_key_header).status_code == 403


# -- Options a type takes beyond the address and key ---------------------------------


def test_a_types_options_are_checked_by_it_stored_and_handed_to_its_connection_test(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    created = _create(client, master_key_header, type="mapped", options={"mode": "graph"})

    assert (created["options"], created["capabilities"]) == ({"mode": "graph"}, ["tombstones"])
    assert _probed_options == [{"mode": "graph"}]
    assert client.get(PROVIDERS, headers=master_key_header).json()["data"][0]["options"] == {"mode": "graph"}


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"type": "mapped", "options": {"mode": "tree"}}, "Mapped memory takes one option"),
        ({"type": "fake", "options": {"mode": "graph"}}, "Fake memory takes no options."),
        ({"type": "mapped", "options": {"mode": "x" * 20_000}}, "options must be at most"),
    ],
)
def test_options_a_type_refuses_are_refused_before_anything_is_stored(
    client: TestClient, master_key_header: dict[str, str], fields: dict[str, Any], problem: str
) -> None:
    body = {"name": "graph-memory", "api_base": "https://memory.example", "routing_locality": "private", **fields}
    response = client.post(PROVIDERS, json=body, headers=master_key_header)

    assert response.status_code == 422, response.text
    assert problem in response.text
    assert client.get(PROVIDERS, headers=master_key_header).json()["data"] == []


def test_changing_the_options_asks_the_provider_again_and_null_removes_them(
    client: TestClient, master_key_header: dict[str, str]
) -> None:
    created = _create(client, master_key_header, type="mapped", options={"mode": "graph"})
    url = f"{PROVIDERS}/{created['id']}"

    renamed = client.patch(url, json={"name": "renamed"}, headers=master_key_header).json()
    assert (renamed["options"], len(_probed_options)) == ({"mode": "graph"}, 1)

    flat = client.patch(url, json={"options": {"mode": "flat"}}, headers=master_key_header).json()
    assert (flat["options"], flat["capabilities"], _probed_options[-1]) == ({"mode": "flat"}, [], {"mode": "flat"})

    refused = client.patch(url, json={"options": {"mode": "tree"}}, headers=master_key_header)
    assert refused.status_code == 422

    cleared = client.patch(url, json={"options": None}, headers=master_key_header).json()
    assert cleared["options"] is None


def test_selecting_a_provider_hands_over_its_options(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    _create(client, master_key_header, type="mapped", options={"mode": "graph"}, is_default=True, moves="all")
    client.put(
        f"{API_ROOT}/workspaces/{workspace_id}/memory",
        json={"enabled": True, "workspace_scope_enabled": True, "write_policy": "auto", "tombstone_days": 30},
        headers=master_key_header,
    )

    selected = _select(client, organization_id, workspace_id)

    assert selected.config is not None
    assert (selected.config.type, dict(selected.config.options)) == ("mapped", {"mode": "graph"})


# -- What the request path is handed ----------------------------------------------------


def test_selecting_a_workspaces_provider_hands_over_its_decrypted_key_and_settings(
    client: TestClient, master_key_header: dict[str, str], db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    _answers["cloud-memory"] = frozenset({MemoryCapability.TOMBSTONES})
    created = _create(client, master_key_header, is_default=True)
    client.put(
        _workspace_url(workspace_id), json={"mode": "inherit", "settings": {"top_k": 7}}, headers=master_key_header
    )
    client.put(
        f"{API_ROOT}/workspaces/{workspace_id}/memory",
        json={"enabled": True, "workspace_scope_enabled": True, "write_policy": "auto", "tombstone_days": 30},
        headers=master_key_header,
    )

    selected = _select(client, organization_id, workspace_id)

    assert selected.available is True and selected.config is not None
    assert (selected.config.api_key, selected.config.type, str(selected.config.provider_id)) == (
        KEY,
        "fake",
        created["id"],
    )
    assert dict(selected.settings) == {"top_k": 7}

    client.patch(f"{PROVIDERS}/{created['id']}", json={"enabled": False}, headers=master_key_header)
    switched_off = _select(client, organization_id, workspace_id)
    assert (switched_off.available, switched_off.config) == (False, None)
    assert switched_off.effective.unavailable == "provider_disabled"


def test_with_nothing_chosen_selection_is_otaris_own_memory(
    client: TestClient, db_session_factory: Callable[[], Session]
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)

    selected = _select(client, organization_id, workspace_id)

    assert (selected.is_builtin, selected.available, selected.config, dict(selected.settings)) == (
        True,
        True,
        None,
        {},
    )
