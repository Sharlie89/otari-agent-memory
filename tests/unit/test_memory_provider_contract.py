"""Keep the memory provider contract's faces in agreement.

The contract is published in `docs/memory-provider-protocol.md` (prose for
someone building a provider) and `docs/public/memory-provider-openapi.yaml` (the
IDL they generate from), and `any_memory` speaks it. Nothing but a test stops
those drifting apart: every operation, path and status code in the doc has to be
in the spec, the spec's examples validate against its own schemas, and the
library's types parse them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

from any_memory import Capability, Item
from any_memory.providers.mcp import REQUIRED_TOOLS, TOOLS
from gateway.services.memory._tools import TOOL_NAMES

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOC_PATH = _REPO_ROOT / "docs" / "memory-provider-protocol.md"
_SPEC_PATH = _REPO_ROOT / "docs" / "public" / "memory-provider-openapi.yaml"

_REQUIRED = {"GetCapabilities", "Recall", "Search", "AddItem", "GetItem", "ForgetItem", "EraseWorkspace"}
_OPTIONAL = {"ConfirmItem", "FlagItem"}
_HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
_SCHEMA_PREFIX = "#/components/schemas/"
_CODE_SPAN = re.compile(r"`([^`]+)`")
_TABLE_ROW = re.compile(r"^\|(?P<cells>.+)\|\s*$")


@pytest.fixture(scope="module")
def doc() -> str:
    return _DOC_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    with _SPEC_PATH.open(encoding="utf-8") as handle:
        loaded: dict[str, Any] = yaml.safe_load(handle)
    return loaded


def _table_rows(doc: str, *, after: str) -> list[list[str]]:
    """The rows of the first markdown table following a heading or line."""
    assert after in doc, f"{_DOC_PATH.name} no longer contains {after!r}, so its table cannot be checked"
    rows: list[list[str]] = []
    for line in doc.split(after, 1)[1].splitlines():
        match = _TABLE_ROW.match(line)
        if match is None:
            if rows:
                break
            continue
        cells = [cell.strip() for cell in match.group("cells").split("|")]
        if all(set(cell) <= {"-", ":"} for cell in cells):
            continue
        rows.append(cells)
    assert rows, f"no table found after {after!r} in {_DOC_PATH.name}"
    return rows[1:]


def _operations(spec: dict[str, Any]) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for path, item in spec["paths"].items():
        for method in _HTTP_METHODS:
            if (operation := item.get(method)) is not None:
                found[operation["operationId"]] = (method.upper(), path)
    return found


def _declared_operations(spec: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for item in spec["paths"].values():
        for method in _HTTP_METHODS:
            if (operation := item.get(method)) is not None:
                yield operation


def _validator(spec: dict[str, Any], schema_name: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"{_SCHEMA_PREFIX}{schema_name}", "components": spec["components"]})


def _walk(node: Any) -> Iterator[Any]:
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _refs_in(node: Any) -> set[str]:
    return {found["$ref"] for found in _walk(node) if isinstance(found, dict) and isinstance(found.get("$ref"), str)}


def _resolve_ref(spec: dict[str, Any], ref: str) -> Any:
    target: Any = spec
    for part in ref.removeprefix("#/").split("/"):
        if not isinstance(target, dict) or part not in target:
            return None
        target = target[part]
    return target


def test_spec_is_openapi_31(spec: dict[str, Any]) -> None:
    # 3.1 so its schemas are JSON Schema 2020-12 and a plain validator checks payloads.
    assert spec["openapi"] == "3.1.0"
    assert spec["components"]["schemas"]


def test_spec_version_is_the_contract_version(doc: str, spec: dict[str, Any]) -> None:
    match = re.search(r"\*\*Contract version: (\d+)\.\*\*", doc)
    assert match is not None, "the doc no longer states a contract version"
    assert spec["info"]["version"] == match.group(1)


def test_documented_operations_are_the_spec_operations(doc: str, spec: dict[str, Any]) -> None:
    documented = {
        span.group(1) for row in _table_rows(doc, after="## Operations") if (span := _CODE_SPAN.search(row[0]))
    }
    assert documented == _REQUIRED | _OPTIONAL
    assert set(_operations(spec)) == documented


def test_documented_binding_matches_the_spec_paths(doc: str, spec: dict[str, Any]) -> None:
    operations = _operations(spec)
    for row in _table_rows(doc, after="## HTTP/JSON binding"):
        operation, binding = _CODE_SPAN.search(row[0]), _CODE_SPAN.search(row[1])
        assert operation is not None and binding is not None, f"unparsable binding row: {row}"
        method, _, path = binding.group(1).partition(" ")
        assert operations[operation.group(1)] == (method, path)


# Each operation's key in the library's table of MCP tools.
_MCP_OPERATION_KEYS = {
    "GetCapabilities": "capabilities",
    "Recall": "recall",
    "Search": "search",
    "AddItem": "add",
    "GetItem": "get",
    "ForgetItem": "forget",
    "ConfirmItem": "confirm",
    "FlagItem": "flag",
    "EraseWorkspace": "erase",
}


def test_the_mcp_binding_names_the_tools_the_library_calls_and_otari_offers(doc: str) -> None:
    rows = _table_rows(doc, after="## MCP binding")
    bound: dict[str, str] = {}
    required: set[str] = set()
    for row in rows:
        operation, tool = _CODE_SPAN.search(row[0]), _CODE_SPAN.search(row[1])
        assert operation is not None and tool is not None, f"unparsable binding row: {row}"
        bound[operation.group(1)] = tool.group(1)
        if row[2] == "Yes":
            required.add(tool.group(1))

    assert set(bound) == _REQUIRED | _OPTIONAL
    assert {_MCP_OPERATION_KEYS[operation]: tool for operation, tool in bound.items()} == TOOLS
    assert required == set(REQUIRED_TOOLS)
    # A server that offers Otari's own memory tools is the binding: every one of them is in it.
    assert TOOL_NAMES <= set(bound.values())


def test_the_feedback_operations_are_the_optional_ones(spec: dict[str, Any]) -> None:
    """The conformance script and the library read this marker, so it is contract data."""
    optional = set()
    for operation in _declared_operations(spec):
        if operation.get("x-otari-optional"):
            optional.add(operation["operationId"])
            assert "Optional." in operation["description"]
    assert optional == _OPTIONAL


def test_documented_status_codes_are_the_spec_status_codes(doc: str, spec: dict[str, Any]) -> None:
    documented = {
        code for row in _table_rows(doc, after="Status codes:") for code in re.findall(r"\b(\d{3})\b", row[1])
    }
    declared = {status for operation in _declared_operations(spec) for status in operation["responses"]}
    assert documented == declared


def test_every_operation_declares_unauthorized_and_unavailable(spec: dict[str, Any]) -> None:
    """The credential and the provider's health are deployment properties, so any operation can answer them."""
    missing = [
        operation["operationId"]
        for operation in _declared_operations(spec)
        if operation["responses"].get("401", {}).get("$ref") != "#/components/responses/Unauthorized"
        or operation["responses"].get("503", {}).get("$ref") != "#/components/responses/Unavailable"
    ]
    assert not missing, f"operation(s) missing a 401 or 503: {missing}"


def test_item_operations_declare_not_found(spec: dict[str, Any]) -> None:
    item_operations = {"GetItem", "ForgetItem", "ConfirmItem", "FlagItem"}
    for operation in _declared_operations(spec):
        declares = "404" in operation["responses"]
        assert declares == (operation["operationId"] in item_operations), operation["operationId"]


def test_writes_take_an_idempotency_key(spec: dict[str, Any]) -> None:
    keyed = {
        operation["operationId"]
        for operation in _declared_operations(spec)
        if {"$ref": "#/components/parameters/IdempotencyKey"} in operation.get("parameters", [])
    }
    assert keyed == {"AddItem", "ForgetItem", "EraseWorkspace"}


def test_documented_capabilities_are_the_ones_the_library_knows(doc: str) -> None:
    documented = {
        span.group(1) for row in _table_rows(doc, after="## Capabilities") if (span := _CODE_SPAN.search(row[0]))
    }
    assert documented == {capability.value for capability in Capability}


def test_documented_example_is_the_spec_example(doc: str, spec: dict[str, Any]) -> None:
    block = re.search(r"```json\n(.*?)```", doc, re.DOTALL)
    assert block is not None, "the doc no longer carries a worked example"
    assert json.loads(block.group(1)) == spec["components"]["schemas"]["AddRequest"]["examples"][0]


@pytest.mark.parametrize(
    "schema_name",
    [
        "CapabilitiesResponse",
        "Item",
        "RecallRequest",
        "SearchRequest",
        "ItemsResponse",
        "AddRequest",
        "AddResponse",
        "ItemRequest",
        "GetItemResponse",
        "ForgetResponse",
        "FeedbackReceipt",
        "EraseRequest",
        "ErrorResponse",
    ],
)
def test_spec_examples_validate_against_their_schemas(spec: dict[str, Any], schema_name: str) -> None:
    validator = _validator(spec, schema_name)
    examples = spec["components"]["schemas"][schema_name]["examples"]
    assert examples, f"{schema_name} carries no example"
    for example in examples:
        assert not list(validator.iter_errors(example)), f"{schema_name} example violates its own schema: {example}"


def test_the_library_parses_the_spec_examples(spec: dict[str, Any]) -> None:
    schemas = spec["components"]["schemas"]
    assert Item.model_validate(schemas["Item"]["examples"][0]).id == "mem_8c2f"
    capabilities = schemas["CapabilitiesResponse"]["examples"][0]["capabilities"]
    assert {Capability(name) for name in capabilities} == {Capability.MEMBER_SCOPE, Capability.SEARCH_FILTERS}


def test_object_schemas_tolerate_unknown_fields(spec: dict[str, Any]) -> None:
    """The extension policy, spelled out where a generator can read it."""
    offenders = [
        name
        for name, schema in spec["components"]["schemas"].items()
        if schema.get("type") == "object" and schema.get("additionalProperties") is not True
    ]
    assert not offenders, f"schemas that would reject an additive field: {offenders}"


def test_capability_is_not_a_closed_enum(spec: dict[str, Any]) -> None:
    """A capability added later must not make an older client reject the answer."""
    capability = spec["components"]["schemas"]["Capability"]
    assert "enum" not in capability and "const" not in capability


def test_every_ref_resolves(spec: dict[str, Any]) -> None:
    broken = []
    for ref in _refs_in(spec):
        assert ref.startswith("#/"), f"the spec must stay self-contained, found {ref}"
        if _resolve_ref(spec, ref) is None:
            broken.append(ref)
    assert not broken, f"unresolvable reference(s): {broken}"


def test_no_orphan_schemas(spec: dict[str, Any]) -> None:
    """Every schema is reachable from an operation, traced outward from `paths`."""
    frontier = _refs_in(spec["paths"])
    reached: set[str] = set()
    while frontier:
        ref = frontier.pop()
        if ref in reached:
            continue
        reached.add(ref)
        target = _resolve_ref(spec, ref)
        if target is not None:
            frontier |= _refs_in(target)
    reachable = {ref.removeprefix(_SCHEMA_PREFIX) for ref in reached if ref.startswith(_SCHEMA_PREFIX)}
    assert reachable
    orphans = set(spec["components"]["schemas"]) - reachable
    assert not orphans, f"schema(s) no operation reaches: {orphans}"
