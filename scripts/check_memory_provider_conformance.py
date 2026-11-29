"""Check a running memory provider against the published contract.

    uv run python scripts/check_memory_provider_conformance.py --base-url http://localhost:8090

The contract is `docs/memory-provider-protocol.md`, with the schemas in
`docs/public/memory-provider-openapi.yaml`; this drives a live provider through
it, so a company that implements the protocol can show that Otari will connect.

The seven required operations failing means non-conforming. The operations a
provider's capabilities make optional run only when it declares them, and
report as skipped otherwise. Every request is validated against the spec on the
way out and every response on the way in, which keeps this script from drifting
from the spec it checks against.

The checks write into workspaces of their own, with fresh ids, and erase them
at the end. A provider that extracts or consolidates asynchronously gets
`--settle-seconds` for a write to become searchable.

The spec is YAML and its schemas are JSON Schema, so this needs `pyyaml` and
`jsonschema`, which are dev dependencies of this repo rather than runtime ones.
Outside a synced checkout, run with
`uv run --with jsonschema,pyyaml,httpx python scripts/...`.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml
from jsonschema import Draft202012Validator

SPEC_PATH = Path(__file__).resolve().parent.parent / "docs" / "public" / "memory-provider-openapi.yaml"

PASS = "pass"
FAIL = "fail"
SKIP = "skip"

_DEFAULT_SETTLE_SECONDS = 10.0
_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class Check:
    """One contract requirement, and how the provider answered it."""

    name: str
    status: str
    detail: str = ""


def load_spec(path: Path = SPEC_PATH) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        spec: dict[str, Any] = yaml.safe_load(handle)
    return spec


def schema_errors(spec: dict[str, Any], schema_name: str, payload: Any) -> list[str]:
    """What is wrong with a payload against one named schema; the spec's own refs resolve inside it."""
    validator = Draft202012Validator({"$ref": f"#/components/schemas/{schema_name}", "components": spec["components"]})
    return [
        f"{'.'.join(str(part) for part in error.absolute_path) or '(root)'}: {error.message}"
        for error in validator.iter_errors(payload)
    ]


class _Failure(Exception):
    """A requirement the provider did not meet."""


class _Run:
    """One pass over a provider, with the workspaces it writes into."""

    def __init__(self, client: httpx.Client, spec: dict[str, Any], settle_seconds: float, check_auth: bool) -> None:
        self.client = client
        self.spec = spec
        self.settle_seconds = settle_seconds
        self.check_auth = check_auth
        self.checks: list[Check] = []
        run = uuid.uuid4().hex[:12]
        self.marker = f"conformance-{run}"
        self.workspace = str(uuid.uuid4())
        self.other_workspace = str(uuid.uuid4())
        self.member = str(uuid.uuid4())
        self.other_member = str(uuid.uuid4())
        self.capabilities: set[str] = set()
        self.item_id: str | None = None

    def context(self, *, workspace: str | None = None, member: str | None = None) -> dict[str, Any]:
        return {"workspace_id": workspace or self.workspace, "member_id": member or self.member, "shares": True}

    def send(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        *,
        request_schema: str | None,
        key: str | None = None,
        authenticated: bool = True,
    ) -> httpx.Response:
        if body is not None and request_schema is not None:
            errors = schema_errors(self.spec, request_schema, body)
            if errors:  # pragma: no cover - a bug in this script, not in a provider
                raise AssertionError(f"conformance script built a non-conforming {request_schema}: {errors}")
        headers = {"Idempotency-Key": key} if key else {}
        if not authenticated:
            headers["Authorization"] = ""
        return self.client.request(method, path, json=body, headers=headers or None)

    def expect(self, response: httpx.Response, status: int, schema: str | None) -> Any:
        if response.status_code != status:
            raise _Failure(f"expected HTTP {status}, got {response.status_code}")
        if schema is None:
            return None
        try:
            payload = response.json()
        except ValueError:
            raise _Failure("the body is not JSON") from None
        errors = schema_errors(self.spec, schema, payload)
        if errors:
            raise _Failure(f"the body violates {schema}: {'; '.join(errors[:3])}")
        return payload

    def expect_feedback(self, response: httpx.Response) -> None:
        """A confirm or flag answers 204, or 200 with where the item now stands."""
        if response.status_code == httpx.codes.NO_CONTENT:
            return
        self.expect(response, 200, "FeedbackReceipt")

    def expect_error(self, response: httpx.Response, status: int) -> None:
        self.expect(response, status, "ErrorResponse")

    def step(self, name: str, action: Callable[[], None]) -> bool:
        try:
            action()
        except _Failure as failure:
            self.checks.append(Check(name, FAIL, str(failure)))
            return False
        except httpx.HTTPError as exc:
            self.checks.append(Check(name, FAIL, f"provider not reachable: {type(exc).__name__}"))
            return False
        self.checks.append(Check(name, PASS))
        return True

    def skip(self, name: str, why: str) -> None:
        self.checks.append(Check(name, SKIP, why))

    def search_until(
        self, query: str, *, workspace: str | None = None, member: str | None = None, wait: bool = True
    ) -> list[dict[str, Any]]:
        """Search until the marker is found or the settle time passes; return the last items.

        A search that must come back without the marker (``wait`` false) runs once: the
        write it must not see was already shown searchable to its own owner.
        """
        deadline = time.monotonic() + (self.settle_seconds if wait else 0.0)
        while True:
            body = {"context": self.context(workspace=workspace, member=member), "query": query, "limit": 10}
            payload = self.expect(
                self.send("POST", "/v1/search", body, request_schema="SearchRequest"), 200, "ItemsResponse"
            )
            items: list[dict[str, Any]] = payload["items"]
            if any(self.marker in item["text"] for item in items) or time.monotonic() >= deadline:
                return items
            time.sleep(_POLL_SECONDS)

    def add(self, text: str, scope: str, *, workspace: str | None = None, member: str | None = None) -> dict[str, Any]:
        body = {
            "context": self.context(workspace=workspace, member=member),
            "item": {
                "text": text,
                "kind": "fact",
                "scope": scope,
                "external": False,
                "observed_at": "2026-11-27T09:30:00Z",
            },
        }
        key = str(uuid.uuid4())
        first = self.expect(
            self.send("POST", "/v1/items", body, request_schema="AddRequest", key=key), 200, "AddResponse"
        )
        again = self.expect(
            self.send("POST", "/v1/items", body, request_schema="AddRequest", key=key), 200, "AddResponse"
        )
        if first.get("id") and first["id"] != again.get("id"):
            raise _Failure("the same Idempotency-Key stored the write twice")
        added: dict[str, Any] = first
        return added

    # The required operations.

    def check_capabilities(self) -> None:
        def action() -> None:
            payload = self.expect(
                self.send("GET", "/v1/capabilities", None, request_schema=None), 200, "CapabilitiesResponse"
            )
            if payload["protocol_version"].split(".")[0] != "1":
                raise _Failure(f"protocol_version {payload['protocol_version']!r} is not contract version 1")
            self.capabilities = set(payload["capabilities"])

        self.step("GetCapabilities", action)

    def check_authentication(self) -> None:
        if not self.check_auth:
            self.skip("Unauthenticated call is refused", "pass --check-auth for a provider that requires a credential")
            return

        def action() -> None:
            response = self.send("GET", "/v1/capabilities", None, request_schema=None, authenticated=False)
            self.expect_error(response, 401)

        self.step("Unauthenticated call is refused", action)

    def check_write_and_read(self) -> bool:
        written = {"ok": False}

        def add_action() -> None:
            self.add(f"{self.marker} the workspace deploys on Thursdays", "workspace")
            written["ok"] = True

        if not self.step("AddItem (workspace scope, idempotent)", add_action):
            return False

        def search_action() -> None:
            items = self.search_until(self.marker)
            found = [item for item in items if self.marker in item["text"]]
            if not found:
                raise _Failure(f"the write was not searchable within {self.settle_seconds:g}s")
            if len(items) > 10:
                raise _Failure("Search returned more than limit")
            self.item_id = found[0]["id"]

        if not self.step("Search finds what was added", search_action):
            return False

        def recall_action() -> None:
            body = {
                "context": self.context(),
                "turn": f"what do we know about {self.marker}",
                "previous_turns": [],
                "limit": 3,
            }
            payload = self.expect(
                self.send("POST", "/v1/recall", body, request_schema="RecallRequest"), 200, "ItemsResponse"
            )
            if len(payload["items"]) > 3:
                raise _Failure("Recall returned more than limit")

        self.step("Recall answers within its limit", recall_action)
        return True

    def check_get(self) -> None:
        def action() -> None:
            assert self.item_id is not None
            body = {"context": self.context(), "item_id": self.item_id}
            payload = self.expect(
                self.send("POST", "/v1/items/get", body, request_schema="ItemRequest"), 200, "GetItemResponse"
            )
            if payload["item"]["id"] != self.item_id:
                raise _Failure("GetItem answered another item")

        self.step("GetItem returns the item", action)

        def missing() -> None:
            body = {"context": self.context(), "item_id": f"missing-{self.marker}"}
            self.expect_error(self.send("POST", "/v1/items/get", body, request_schema="ItemRequest"), 404)

        self.step("GetItem answers 404 for an unknown id", missing)

    def check_isolation(self) -> None:
        def workspace_action() -> None:
            items = self.search_until(self.marker, workspace=self.other_workspace, wait=False)
            if any(self.marker in item["text"] for item in items):
                raise _Failure("another workspace's search returned this workspace's item")

        self.step("A workspace never sees another workspace's items", workspace_action)

        def foreign_get() -> None:
            assert self.item_id is not None
            body = {"context": self.context(workspace=self.other_workspace), "item_id": self.item_id}
            self.expect_error(self.send("POST", "/v1/items/get", body, request_schema="ItemRequest"), 404)

        if self.item_id is not None:
            self.step("GetItem answers 404 for an id of another workspace", foreign_get)

        if "member_scope" not in self.capabilities:
            self.skip("A member's own item is recalled by that member alone", "member_scope not declared")
            return

        def member_action() -> None:
            private = f"{self.marker}-private the member prefers dark mode"
            self.add(private, "member")
            own = self.search_until(f"{self.marker}-private")
            if not any(f"{self.marker}-private" in item["text"] for item in own):
                raise _Failure("the member's own item was not searchable by that member")
            others = self.search_until(f"{self.marker}-private", member=self.other_member, wait=False)
            if any(f"{self.marker}-private" in item["text"] for item in others):
                raise _Failure("a member's own item was returned to another member")

        self.step("A member's own item is recalled by that member alone", member_action)

    def check_filters(self) -> None:
        if "search_filters" not in self.capabilities:
            self.skip("Search narrows by kind", "search_filters not declared")
            return

        def action() -> None:
            body = {
                "context": self.context(),
                "query": self.marker,
                "limit": 10,
                "filters": {"kinds": ["procedure"]},
            }
            payload = self.expect(
                self.send("POST", "/v1/search", body, request_schema="SearchRequest"), 200, "ItemsResponse"
            )
            if any(item.get("kind") not in (None, "procedure") for item in payload["items"]):
                raise _Failure("a kind outside the filter was returned")

        self.step("Search narrows by kind", action)

    def check_feedback(self) -> None:
        if "feedback" not in self.capabilities or self.item_id is None:
            self.skip("ConfirmItem and FlagItem", "feedback not declared")
            return

        def action() -> None:
            assert self.item_id is not None
            body = {"context": self.context(), "item_id": self.item_id}
            confirm = self.send("POST", "/v1/items/confirm", body, request_schema="ItemRequest")
            self.expect_feedback(confirm)
            flag = {**body, "reason": "stale"}
            self.expect_feedback(self.send("POST", "/v1/items/flag", flag, request_schema="FlagRequest"))
            unknown = {"context": self.context(), "item_id": f"missing-{self.marker}"}
            self.expect_error(self.send("POST", "/v1/items/confirm", unknown, request_schema="ItemRequest"), 404)

        self.step("ConfirmItem and FlagItem", action)

    def check_forget(self) -> None:
        if self.item_id is None:
            self.skip("ForgetItem", "no item to forget")
            return

        def action() -> None:
            assert self.item_id is not None
            body = {"context": self.context(), "item_id": self.item_id}
            payload = self.expect(
                self.send("POST", "/v1/items/forget", body, request_schema="ItemRequest", key=str(uuid.uuid4())),
                200,
                "ForgetResponse",
            )
            if payload["deleted"] < 1:
                raise _Failure("ForgetItem reported nothing deleted")
            self.expect_error(self.send("POST", "/v1/items/get", body, request_schema="ItemRequest"), 404)
            self.expect_error(self.send("POST", "/v1/items/forget", body, request_schema="ItemRequest"), 404)

        self.step("ForgetItem deletes, and the item is gone", action)

    def check_bad_request(self) -> None:
        def action() -> None:
            response = self.send("POST", "/v1/recall", {"turn": "no context"}, request_schema=None)
            self.expect_error(response, 400)

        self.step("A request without a context is 400", action)

    def check_erase(self) -> None:
        def action() -> None:
            self.add(f"{self.marker}-erase to be erased", "workspace", workspace=self.other_workspace)
            body = {"workspace_id": self.other_workspace}
            key = str(uuid.uuid4())
            self.expect(self.send("POST", "/v1/erase", body, request_schema="EraseRequest", key=key), 204, None)
            self.expect(self.send("POST", "/v1/erase", body, request_schema="EraseRequest", key=key), 204, None)
            body_search = {"context": self.context(workspace=self.other_workspace), "query": self.marker, "limit": 10}
            payload = self.expect(
                self.send("POST", "/v1/search", body_search, request_schema="SearchRequest"), 200, "ItemsResponse"
            )
            if payload["items"]:
                raise _Failure("the workspace still has items after EraseWorkspace")

        self.step("EraseWorkspace deletes everything, and repeats", action)

    def cleanup(self) -> None:
        for workspace in (self.workspace, self.other_workspace):
            try:
                self.send("POST", "/v1/erase", {"workspace_id": workspace}, request_schema="EraseRequest")
            except httpx.HTTPError:
                pass


def run_checks(
    client: httpx.Client,
    spec: dict[str, Any],
    *,
    settle_seconds: float = _DEFAULT_SETTLE_SECONDS,
    check_auth: bool = False,
) -> list[Check]:
    """Drive one provider through the contract.

    A provider that answers badly produces a failing check, not an exception; one
    that stops answering produces one too, so the checks that did run are still
    reported.
    """
    run = _Run(client, spec, settle_seconds, check_auth)
    try:
        run.check_capabilities()
        run.check_authentication()
        if run.check_write_and_read():
            run.check_get()
            run.check_isolation()
            run.check_filters()
            run.check_feedback()
            run.check_forget()
        run.check_bad_request()
        run.check_erase()
    finally:
        run.cleanup()
    return run.checks


def report(checks: list[Check]) -> int:
    """Print one line per check and return the process exit code."""
    labels = {PASS: "PASS", FAIL: "FAIL", SKIP: "SKIP"}
    for check in checks:
        detail = f"  ({check.detail})" if check.detail else ""
        print(f"[{labels[check.status]}] {check.name}{detail}")

    failed = sum(1 for check in checks if check.status == FAIL)
    skipped = sum(1 for check in checks if check.status == SKIP)
    passed = len(checks) - failed - skipped
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    if failed:
        print("This provider does not conform to memory provider contract version 1.")
        return 1
    print("This provider conforms to memory provider contract version 1.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True, help="Base URL of the provider, e.g. http://localhost:8090")
    parser.add_argument("--auth-token", default=None, help="Bearer credential, where the provider requires one.")
    parser.add_argument(
        "--check-auth", action="store_true", help="Also check that a call without the credential is refused with 401."
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=_DEFAULT_SETTLE_SECONDS,
        help=f"How long a write may take to become searchable (default: {_DEFAULT_SETTLE_SECONDS:g}).",
    )
    parser.add_argument("--spec", type=Path, default=SPEC_PATH, help="Path to the contract's OpenAPI document.")
    args = parser.parse_args(argv)

    spec = load_spec(args.spec)
    headers = {"Authorization": f"Bearer {args.auth_token}"} if args.auth_token else {}
    with httpx.Client(base_url=args.base_url.rstrip("/"), headers=headers, timeout=30.0) as client:
        checks = run_checks(client, spec, settle_seconds=args.settle_seconds, check_auth=args.check_auth)
    return report(checks)


if __name__ == "__main__":
    sys.exit(main())
