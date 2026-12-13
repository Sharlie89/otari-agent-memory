"""An organization's own memory providers over HTTP: connected by its owners and admins, seen and chosen only by it.

The fake provider type of ``test_memory_providers_api`` is registered for these tests. What is asserted is who sees
and may change such a provider, that its address must be public unless the operator allows otherwise, that the
deployment can stop the feature without losing what organizations stored, and what the request path is handed
when a workspace runs on one.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.core.config import API_ROOT
from gateway.models.memory import MemoryOrganizationSettings, MemoryProvider, MemoryWorkspaceSettings
from gateway.models.tenancy import DashboardSession, Organization, OrganizationMember, User, Workspace
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token

from .test_memory_mcp import memory_client as memory_client  # noqa: F401 - the fixture, used by name
from .test_memory_providers_api import KEY, ORGANIZATION, PROVIDERS, _choose_for_organization, _select, _workspace
from .test_memory_providers_api import client as client  # noqa: F401 - the fixture, used by name

OWNED = f"{API_ROOT}/organizations/me/memory/providers"

pytestmark = pytest.mark.usefixtures("public_dns")


def _connect(client: TestClient, headers: dict[str, str] | None = None, **fields: Any) -> dict[str, Any]:  # noqa: F811
    body: dict[str, Any] = {
        "name": "our-memory",
        "type": "fake",
        "api_base": "https://memory.acme.example/v1",
        "api_key": KEY,
        "routing_locality": "cloud",
        **fields,
    }
    response = client.post(OWNED, json=body, headers=headers or {})
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def _owner_of_another_organization(session_factory: Callable[[], Session]) -> str:
    """The owner of a second organization, holding a dashboard session, and its cookie."""
    with session_factory() as session:
        slug = f"other-{uuid.uuid4().hex[:8]}"
        organization = Organization(name=slug.title(), slug=slug)
        session.add(organization)
        session.flush()
        user = User(email=f"{slug}@example.test", active_organization_id=organization.id)
        session.add(user)
        session.flush()
        session.add(OrganizationMember(organization_id=organization.id, user_id=user.id, role="owner", status="active"))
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


def _configure(client: TestClient, monkeypatch: pytest.MonkeyPatch, **settings: bool) -> None:  # noqa: F811
    """Run the rest of the test on the app's config with ``settings`` changed; put back when it ends."""
    app = cast(FastAPI, client.app)
    monkeypatch.setattr(app.state, "config", app.state.config.model_copy(update=settings))


def test_an_organizations_provider_is_listed_and_offered_to_it_and_never_to_the_operator(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
) -> None:
    created = _connect(client, master_key_header)

    listed = client.get(OWNED, headers=master_key_header).json()
    offered = client.get(ORGANIZATION, headers=master_key_header).json()["options"]
    operator = client.get(PROVIDERS, headers=master_key_header).json()["data"]

    assert [row["id"] for row in listed["data"]] == [created["id"]]
    assert (listed["allowed"], listed["private_hosts_allowed"]) == (True, False)
    assert KEY not in str(listed)
    assert created["is_default"] is False
    assert [(option["name"], option["organization_owned"]) for option in offered] == [
        ("Otari", False),
        ("our-memory", True),
    ]
    assert operator == []
    patch = client.patch(f"{PROVIDERS}/{created['id']}", json={"enabled": False}, headers=master_key_header)
    delete = client.delete(f"{PROVIDERS}/{created['id']}", headers=master_key_header)
    assert (patch.status_code, delete.status_code) == (404, 404)


def test_another_organization_neither_sees_nor_changes_nor_chooses_it(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    created = _connect(client, master_key_header)
    client.cookies.set(SESSION_COOKIE_NAME, _owner_of_another_organization(db_session_factory))
    try:
        listed = client.get(OWNED).json()["data"]
        offered = client.get(ORGANIZATION).json()["options"]
        patch = client.patch(f"{OWNED}/{created['id']}", json={"name": "taken"})
        test = client.post(f"{OWNED}/{created['id']}/test")
        delete = client.delete(f"{OWNED}/{created['id']}")
        chosen = client.put(ORGANIZATION, json={"mode": "external", "provider_id": created["id"], "moves": "all"})
        # The name is the other organization's alone, so this one may use it too.
        _connect(client)
    finally:
        client.cookies.clear()

    assert listed == []
    assert [option["name"] for option in offered] == ["Otari"]
    assert (patch.status_code, test.status_code, delete.status_code) == (404, 404, 404)
    assert chosen.status_code == 422, chosen.text


def test_a_name_is_unique_within_the_organization_and_apart_from_the_deployments(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
) -> None:
    operator = client.post(
        PROVIDERS,
        json={"name": "Shared-Memory", "type": "fake", "api_base": "https://m.example/v1", "routing_locality": "cloud"},
        headers=master_key_header,
    )
    assert operator.status_code == 201, operator.text
    ours = _connect(client, master_key_header)

    twice = client.post(OWNED, json={**_body(), "name": "our-memory"}, headers=master_key_header)
    deployments = client.post(OWNED, json={**_body(), "name": "shared-memory"}, headers=master_key_header)
    renamed = client.patch(f"{OWNED}/{ours['id']}", json={"name": "SHARED-MEMORY"}, headers=master_key_header)

    assert (twice.status_code, deployments.status_code, renamed.status_code) == (409, 409, 409)


def _body() -> dict[str, Any]:
    return {"type": "fake", "api_base": "https://memory.acme.example/v1", "routing_locality": "cloud"}


def test_it_is_never_the_default(client: TestClient, master_key_header: dict[str, str]) -> None:  # noqa: F811
    refused = client.post(OWNED, json={**_body(), "name": "x", "is_default": True}, headers=master_key_header)

    assert refused.status_code == 422


@pytest.mark.parametrize(
    "api_base",
    ["http://127.0.0.1:8040/v1", "http://10.0.0.5/v1", "http://169.254.169.254/latest", "http://[::1]:8040/v1"],
)
def test_a_private_address_is_refused_unless_the_operator_allows_it(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    api_base: str,
) -> None:
    refused = client.post(OWNED, json={**_body(), "name": "inside", "api_base": api_base}, headers=master_key_header)
    _configure(client, monkeypatch, memory_organization_providers_allow_private_hosts=True)
    allowed = client.post(OWNED, json={**_body(), "name": "inside", "api_base": api_base}, headers=master_key_header)

    assert refused.status_code == 422, refused.text
    assert "public" in refused.json()["detail"]
    assert allowed.status_code == 201, allowed.text


def test_an_address_moved_somewhere_private_is_refused_on_update_and_test(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    created = _connect(client, master_key_header)
    moved = client.patch(f"{OWNED}/{created['id']}", json={"api_base": "http://10.1.2.3/v1"}, headers=master_key_header)
    with db_session_factory() as session:
        row = session.get(MemoryProvider, uuid.UUID(created["id"]))
        assert row is not None
        # Written before the operator stopped allowing private hosts, say.
        row.api_base = "http://192.168.1.10/v1"
        session.commit()
    test = client.post(f"{OWNED}/{created['id']}/test", headers=master_key_header)

    assert moved.status_code == 422, moved.text
    assert test.status_code == 200
    assert test.json()["ok"] is False
    assert test.json()["message"] == "The gateway refuses to reach this address."


def test_switched_off_by_the_operator_its_providers_stay_stored_and_serve_nothing(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    chosen = _connect(client, master_key_header)
    spare = _connect(client, master_key_header, name="spare")
    _choose_for_organization(client, master_key_header, mode="external", provider_id=chosen["id"])
    assert _select(client, organization_id, workspace_id).available

    _configure(client, monkeypatch, memory_organization_providers=False)
    listed = client.get(OWNED, headers=master_key_header).json()
    connect = client.post(OWNED, json={**_body(), "name": "more"}, headers=master_key_header)
    change = client.patch(f"{OWNED}/{chosen['id']}", json={"name": "renamed"}, headers=master_key_header)
    selected = _select(client, organization_id, workspace_id)
    removed = client.delete(f"{OWNED}/{spare['id']}", headers=master_key_header)

    assert listed["allowed"] is False
    assert {row["name"] for row in listed["data"]} == {"our-memory", "spare"}
    assert (connect.status_code, change.status_code) == (403, 403)
    assert (selected.available, selected.effective.unavailable) == (False, "provider_disabled")
    assert removed.status_code == 204


def test_a_workspace_on_its_organizations_provider_dials_it_public_only_and_prices_its_calls(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    created = _connect(client, master_key_header, pricing={"per_call": 0.002})
    _choose_for_organization(client, master_key_header, mode="external", provider_id=created["id"])

    selected = _select(client, organization_id, workspace_id)
    _configure(client, monkeypatch, memory_organization_providers_allow_private_hosts=True)
    trusted = _select(client, organization_id, workspace_id)

    assert selected.available
    assert selected.config is not None
    assert (selected.config.public_only, selected.config.api_key) == (True, KEY)
    assert selected.pricing.is_set
    assert trusted.config is not None
    assert trusted.config.public_only is False


def test_a_workspace_may_choose_its_organizations_provider_where_the_organization_lets_it(
    client: TestClient,  # noqa: F811
    master_key_header: dict[str, str],
    db_session_factory: Callable[[], Session],
) -> None:
    workspace_id, organization_id = _workspace(db_session_factory)
    created = _connect(client, master_key_header)
    _choose_for_organization(client, master_key_header, mode="builtin", workspaces_choose_provider=True)

    url = f"{API_ROOT}/workspaces/{workspace_id}/memory/provider"
    offered = client.get(url, headers=master_key_header).json()["options"]
    chosen = client.put(url, json={"mode": "external", "provider_id": created["id"]}, headers=master_key_header)
    in_use = client.delete(f"{OWNED}/{created['id']}", headers=master_key_header)

    assert any(option["provider_id"] == created["id"] and option["organization_owned"] for option in offered)
    assert chosen.status_code == 200, chosen.text
    assert _select(client, organization_id, workspace_id).effective.provider_id == uuid.UUID(created["id"])
    assert in_use.status_code == 409


def test_an_organizations_providers_go_with_it_even_while_chosen(
    client: TestClient,  # noqa: F811
    db_session_factory: Callable[[], Session],
) -> None:
    with db_session_factory() as session:
        slug = f"leaving-{uuid.uuid4().hex[:8]}"
        organization = Organization(name=slug.title(), slug=slug)
        session.add(organization)
        session.flush()
        workspace = Workspace(name="Only", organization_id=organization.id)
        provider = MemoryProvider(
            organization_id=organization.id, name="ours", type="fake", routing_locality="cloud", capabilities=[]
        )
        session.add_all([workspace, provider])
        session.flush()
        session.add_all(
            [
                MemoryOrganizationSettings(
                    organization_id=organization.id, provider_mode="external", provider_id=provider.id
                ),
                MemoryWorkspaceSettings(
                    workspace_id=workspace.id,
                    organization_id=organization.id,
                    provider_mode="external",
                    provider_id=provider.id,
                ),
            ]
        )
        session.commit()
        provider_id = provider.id

        session.delete(organization)
        session.commit()

        assert session.scalars(select(MemoryProvider).where(MemoryProvider.id == provider_id)).first() is None
