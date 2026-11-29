"""Unit tests for the memory provider conformance script.

The script is what a third party runs to show its service implements contract
version 1, so a checker that passes a non-conforming provider is worse than none.
Each test serves one deliberately broken provider and asserts the script catches
it, and the `any_memory` client is run against the same conforming provider to
show the two agree.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from _memory_provider_reference import ReferenceProvider

from any_memory import AnyMemory, Context, Write
from any_memory.providers.otari_protocol import OtariProtocolProvider

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check_memory_provider_conformance.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_memory_provider_conformance", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


conformance = _load()
_SPEC = conformance.load_spec()


def _run(provider: ReferenceProvider, *, check_auth: bool = False, token: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(
        base_url="http://provider.test", transport=httpx.MockTransport(provider), headers=headers
    ) as client:
        checks = conformance.run_checks(client, _SPEC, settle_seconds=0.0, check_auth=check_auth)
    return {check.name: check.status for check in checks}


def _failed(results: dict[str, str]) -> set[str]:
    return {name for name, status in results.items() if status == conformance.FAIL}


def test_a_conforming_provider_passes_every_check() -> None:
    results = _run(ReferenceProvider())
    assert _failed(results) == set()
    assert set(results.values()) == {conformance.PASS, conformance.SKIP}
    assert results["Unauthenticated call is refused"] == conformance.SKIP


def test_a_provider_without_optional_capabilities_still_conforms_and_skips_them() -> None:
    results = _run(ReferenceProvider(capabilities=()))
    assert _failed(results) == set()
    assert results["Search narrows by kind"] == conformance.SKIP
    assert results["ConfirmItem and FlagItem"] == conformance.SKIP
    assert results["A member's own item is recalled by that member alone"] == conformance.SKIP


def test_authentication_is_checked_on_request() -> None:
    provider = ReferenceProvider(token="secret")
    assert _failed(_run(provider, check_auth=True, token="secret")) == set()
    open_provider = ReferenceProvider()
    assert _failed(_run(open_provider, check_auth=True)) == {"Unauthenticated call is refused"}


@pytest.mark.parametrize(
    ("knob", "failing"),
    [
        ({"leak_across_workspaces": True}, "A workspace never sees another workspace's items"),
        ({"leak_across_members": True}, "A member's own item is recalled by that member alone"),
        ({"duplicate_on_repeat_key": True}, "AddItem (workspace scope, idempotent)"),
        ({"forget_leaves_item": True}, "ForgetItem deletes, and the item is gone"),
        ({"erase_leaves_items": True}, "EraseWorkspace deletes everything, and repeats"),
        ({"answer_404_as_200": True}, "GetItem answers 404 for an unknown id"),
        ({"protocol_version": "2"}, "GetCapabilities"),
    ],
)
def test_a_broken_provider_fails_the_check_that_names_it(knob: dict[str, object], failing: str) -> None:
    assert failing in _failed(_run(ReferenceProvider(**knob)))  # type: ignore[arg-type]


def test_a_malformed_item_fails_the_read_checks() -> None:
    assert "Search finds what was added" in _failed(_run(ReferenceProvider(bad_item_shape=True)))


def test_an_unreachable_provider_is_reported_not_raised() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with httpx.Client(base_url="http://provider.test", transport=httpx.MockTransport(refuse)) as client:
        checks = conformance.run_checks(client, _SPEC, settle_seconds=0.0)
    assert any(check.status == conformance.FAIL and "not reachable" in check.detail for check in checks)
    assert conformance.report(checks) == 1


def test_report_exit_code_follows_the_checks(capsys: pytest.CaptureFixture[str]) -> None:
    assert conformance.report([conformance.Check("a", conformance.PASS)]) == 0
    assert conformance.report([conformance.Check("a", conformance.FAIL, "why")]) == 1
    assert "does not conform" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_the_any_memory_client_speaks_to_a_conforming_provider() -> None:
    from datetime import UTC, datetime

    provider = ReferenceProvider(token="secret")
    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    memory = AnyMemory.create("otari-protocol", api_base="http://provider.test", api_key="secret", client=client)
    assert isinstance(memory, OtariProtocolProvider)
    ctx = Context(workspace_id="w1", member_id="m1")
    receipt = await memory.add(
        ctx,
        Write(text="Thursday deploys", kind="fact", scope="workspace", external=False, observed_at=datetime.now(UTC)),
    )
    assert receipt.state == "accepted" and receipt.id is not None
    [found] = await memory.search(ctx, "thursday", limit=3)
    assert found.id == receipt.id
    assert (await memory.get(ctx, receipt.id)).item.text == "Thursday deploys"
    assert await memory.forget(ctx, receipt.id) == 1
    await memory.erase("w1")
    await client.aclose()
