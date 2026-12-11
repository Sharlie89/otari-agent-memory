"""How an MCP server whose tools have names and shapes of their own is mapped onto memory's operations.

A mapping is data, checked when it is built: each operation names one tool,
each of its arguments is fed from a fixed list of sources (what the call is
about) or is a constant, and each result is read by plain paths. Nothing in it
is evaluated, so a mapping can only send what a source holds, where it says.

A path is dot-separated: a name selects an object's member and a number a
list's element, so ``entities.0.name`` reads, or builds, ``{"entities":
[{"name": ...}]}``.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from any_memory._types import Capability

Source = Literal[
    "query",
    "turn",
    "limit",
    "kinds",
    "since",
    "until",
    "text",
    "kind",
    "scope",
    "external",
    "observed_at",
    "write_id",
    "item_id",
    "reason",
    "workspace_id",
    "organization_id",
    "member_id",
    "session_id",
    "model",
]

# What every call knows: who it is for.
_CONTEXT: Final = frozenset({"workspace_id", "organization_id", "member_id", "session_id", "model"})
# What each operation knows besides, so a mapping cannot feed a tool something its call never has.
_SOURCES: Final[Mapping[str, frozenset[str]]] = {
    "search": _CONTEXT | {"query", "limit", "kinds", "since", "until"},
    "recall": _CONTEXT | {"turn", "limit"},
    "add": _CONTEXT | {"text", "kind", "scope", "external", "observed_at", "write_id"},
    "get": _CONTEXT | {"item_id"},
    "forget": _CONTEXT | {"item_id"},
    "confirm": _CONTEXT | {"item_id"},
    "flag": _CONTEXT | {"item_id", "reason"},
    "erase": frozenset({"workspace_id"}),
}
# Capabilities a mapping can stand behind. ``history`` and ``review`` need answers a mapped tool is not read for.
MAPPABLE_CAPABILITIES: Final = frozenset(
    {
        Capability.MEMBER_SCOPE,
        Capability.FEEDBACK,
        Capability.SEARCH_FILTERS,
        Capability.TOMBSTONES,
        Capability.CONSOLIDATION,
    }
)

# Argument names a credential goes by, compared without case, ``-`` or ``_``. A credential is the provider's key,
# stored encrypted and sent as a header; a mapping is not secret, so a constant under one of these is refused.
_CREDENTIAL_NAMES: Final = frozenset(
    {
        "accesstoken",
        "apikey",
        "apitoken",
        "auth",
        "authorization",
        "authtoken",
        "bearer",
        "bearertoken",
        "clientsecret",
        "credential",
        "credentials",
        "passwd",
        "password",
        "privatekey",
        "secret",
        "secretkey",
        "token",
        "xapikey",
    }
)

_SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}|[0-9]|1[0-5]")
_MAX_DEPTH = 5

ToolName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_./-]{1,128}$")]
Path = Annotated[str, StringConstraints(min_length=1, max_length=256)]


def _segments(path: str) -> list[str | int]:
    """A path's segments, numbers as list indexes.

    Raises:
        ValueError: a segment is neither a name nor an index below 16, or the path is deeper than five.
    """
    parts = path.split(".")
    if len(parts) > _MAX_DEPTH or not all(_SEGMENT.fullmatch(part) for part in parts):
        raise ValueError(f"{path!r} is not a path: names and indexes below 16, joined by dots, at most five deep")
    return [int(part) if part.isdigit() else part for part in parts]


def read_path(value: Any, path: str) -> Any:
    """What ``path`` selects in ``value``, or None where any step of it is missing."""
    for segment in _segments(path):
        if isinstance(segment, int):
            if not isinstance(value, list) or segment >= len(value):
                return None
            value = value[segment]
        else:
            if not isinstance(value, dict):
                return None
            value = value.get(segment)
    return value


def _place(target: dict[str, Any], path: str, value: Any) -> None:
    """Put ``value`` at ``path`` in ``target``, building the objects and lists on the way.

    Raises:
        ValueError: the path runs through a value another path already put, or skips a list element.
    """
    segments = _segments(path)
    if isinstance(segments[0], int):
        raise ValueError(f"{path!r} must start with an argument name")
    node: Any = target
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        following = None if last else segments[index + 1]
        empty: Any = None if last else ([] if isinstance(following, int) else {})
        if isinstance(segment, int):
            if not isinstance(node, list) or segment > len(node):
                raise ValueError(f"{path!r} skips an element or runs through a value")
            if segment == len(node):
                node.append(value if last else empty)
            elif last:
                raise ValueError(f"{path!r} is set twice")
            node = node[segment]
        else:
            if not isinstance(node, dict):
                raise ValueError(f"{path!r} runs through a value")
            if segment not in node:
                node[segment] = value if last else empty
            elif last:
                raise ValueError(f"{path!r} is set twice")
            node = node[segment]
        if not last and not isinstance(node, dict | list):
            raise ValueError(f"{path!r} runs through a value")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Constant(_Strict):
    """An argument sent as it is written, the same on every call."""

    value: Annotated[str, StringConstraints(max_length=256)] | int | float | bool


class ToolCall(_Strict):
    """One tool, and where each of its arguments comes from, by the argument's path."""

    tool: ToolName
    arguments: dict[Path, Source | Constant] = Field(default_factory=dict, max_length=32)

    def sources(self) -> set[str]:
        """The sources the arguments are fed from."""
        return {source for source in self.arguments.values() if isinstance(source, str)}

    def build(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """The tool's arguments for one call; a source the call has no value for is left out."""
        arguments: dict[str, Any] = {}
        for path in sorted(self.arguments, key=_segments_key):
            source = self.arguments[path]
            value = source.value if isinstance(source, Constant) else values.get(source)
            if value is not None:
                _place(arguments, path, value)
        return arguments


def _segments_key(path: str) -> list[tuple[int, str | int]]:
    # Indexes in order, so ``a.0`` is placed before ``a.1``.
    return [(0, part) if isinstance(part, int) else (1, part) for part in _segments(path)]


class ItemFields(_Strict):
    """Where a result holds its items, and where each item holds what memory reads of it."""

    items: Path | None = Field(
        default=None,
        description="The list of items; unset, the result is the list. A get may hold one object there instead.",
    )
    id: Path = "id"
    text: Path = Field(default="text", description="A string, or a list of strings joined by new lines.")
    relevance: Path | None = None
    recorded_at: Path | None = None
    scope: Path | None = Field(default=None, description="workspace or member; unset, every item is a workspace's.")


class ReadCall(ToolCall):
    """A tool that answers items: search, recall or get."""

    results: ItemFields = Field(default_factory=ItemFields)


class WriteCall(ToolCall):
    """The tool that writes, and what its success means."""

    id: Path | None = Field(default=None, description="Where the result holds the new item's id, if it does.")
    state: Literal["accepted", "pending"] = Field(
        default="accepted",
        description="What a success means: accepted when the item is kept, pending when the server decides later.",
    )


class McpMapping(_Strict):
    """The tools of an MCP memory server with names of its own, mapped onto memory's operations.

    ``search``, ``add`` and ``erase`` are required, ``erase`` because deleting a
    workspace's data cannot depend on what the server chose to offer; an
    operation left out fails when it is called. A constant may not stand where a
    credential goes: the key is the provider's, stored encrypted.
    ``capabilities`` are declared here, by hand, and each needs the calls and
    arguments it stands for. Unless ``shared_by_all_workspaces`` says
    the server keeps one memory every workspace shares, every tool is sent the
    workspace id, which the server must keep workspaces apart by.
    """

    search: ReadCall
    add: WriteCall
    recall: ReadCall | None = Field(default=None, description="Unset, recall searches with the turn as the query.")
    get: ReadCall | None = None
    forget: ToolCall | None = None
    confirm: ToolCall | None = None
    flag: ToolCall | None = None
    erase: ToolCall
    capabilities: list[Capability] = Field(default_factory=list, max_length=len(Capability))
    shared_by_all_workspaces: bool = False

    def calls(self) -> dict[str, ToolCall]:
        """Every mapped operation, by name."""
        mapped: dict[str, ToolCall | None] = {
            "search": self.search,
            "add": self.add,
            "recall": self.recall,
            "get": self.get,
            "forget": self.forget,
            "confirm": self.confirm,
            "flag": self.flag,
            "erase": self.erase,
        }
        return {name: call for name, call in mapped.items() if call is not None}

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        calls = self.calls()
        for name, call in calls.items():
            unknown = sorted(call.sources() - _SOURCES[name])
            if unknown:
                raise ValueError(f"{name} has no {', '.join(unknown)} to send")
            call.build(_SAMPLE)
            for path in _read_paths(call):
                _segments(path)
            for path, source in call.arguments.items():
                if isinstance(source, Constant) and _looks_like_credential(path):
                    raise ValueError(
                        f"{name} sends a constant as {path!r}, which names a credential: put the key in the "
                        "provider's key field, never in a mapping, which is not secret"
                    )
            if name == "erase" and "workspace_id" not in call.sources():
                raise ValueError("erase must send workspace_id: it deletes one workspace's memory, never everyone's")
            if not self.shared_by_all_workspaces and "workspace_id" not in call.sources():
                raise ValueError(
                    f"{name} must send workspace_id, which keeps workspaces apart, unless shared_by_all_workspaces"
                )
        declared = set(self.capabilities)
        if declared - MAPPABLE_CAPABILITIES:
            names = ", ".join(sorted(capability.value for capability in declared - MAPPABLE_CAPABILITIES))
            raise ValueError(f"a mapping cannot declare {names}")
        if Capability.FEEDBACK in declared and not ({"confirm", "flag"} <= calls.keys()):
            raise ValueError("feedback needs confirm and flag")
        if Capability.SEARCH_FILTERS in declared and not ({"kinds", "since", "until"} <= self.search.sources()):
            raise ValueError("search_filters needs search to send kinds, since and until")
        if Capability.MEMBER_SCOPE in declared:
            readers = [self.search, *([self.recall] if self.recall else [])]
            if not {"scope", "member_id"} <= self.add.sources() or any(
                "member_id" not in reader.sources() for reader in readers
            ):
                raise ValueError("member_scope needs add to send scope and member_id, and search and recall member_id")
        return self


def _looks_like_credential(path: str) -> bool:
    last = path.rsplit(".", 1)[-1]
    return last.lower().replace("-", "").replace("_", "") in _CREDENTIAL_NAMES


def _read_paths(call: ToolCall) -> list[str]:
    if isinstance(call, ReadCall):
        fields = call.results
        paths = [fields.items, fields.id, fields.text, fields.relevance, fields.recorded_at, fields.scope]
        return [path for path in paths if path is not None]
    if isinstance(call, WriteCall) and call.id is not None:
        return [call.id]
    return []


# A value of every source, to build each mapped call once when the mapping is checked.
_SAMPLE: Final[Mapping[str, Any]] = {
    "query": "q",
    "turn": "t",
    "limit": 1,
    "kinds": ["fact"],
    "since": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
    "until": datetime(2026, 1, 2, tzinfo=UTC).isoformat(),
    "text": "t",
    "kind": "fact",
    "scope": "workspace",
    "external": False,
    "observed_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
    "write_id": "w",
    "item_id": "i",
    "reason": "wrong",
    "workspace_id": "w",
    "organization_id": "o",
    "member_id": "m",
    "session_id": "s",
    "model": "m",
}


def joined_text(value: Any) -> str | None:
    """An item's text: a string, or a list of strings joined by new lines; None for anything else."""
    if isinstance(value, str):
        return value
    if isinstance(value, Sequence) and value and all(isinstance(part, str) for part in value):
        return "\n".join(value)
    return None
