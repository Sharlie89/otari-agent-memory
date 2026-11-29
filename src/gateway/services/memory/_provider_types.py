"""The kinds of memory provider a deployment can connect, and what each one needs to build its backend.

A provider type is registered once per process, by the composition root: its name (``everos``), how to build a
:class:`~gateway.ports.memory_backend_port.MemoryBackend` from a stored provider's configuration, how to ask the
provider what it can do, and the settings a workspace may choose for it. Otari's own memory is not a type here:
it is always there, and the factory that builds backends builds it apart.
"""

import math
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from gateway.ports.memory_backend_port import MemoryBackend, MemoryCapability

SettingKind = Literal["string", "integer", "number", "boolean"]
SettingValue = str | int | float | bool

# Names a provider type is never registered under: they name Otari's own memory.
RESERVED_TYPE_NAMES = frozenset({"otari", "builtin", "inherit"})
_TYPE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SETTING_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SETTING_STRING_MAX_LENGTH = 512
SETTINGS_MAX_FIELDS = 32

# The workspace switches only some providers take: each needs the capability named, or, where None, Otari's own
# memory, whose ranking and retention they tune. Every other switch is Otari's, whatever the provider. A provider
# declaring the capability gets the switch's value in ``MemoryContext.settings`` under the switch's name, so no
# provider type declares a setting of that name.
BACKEND_SWITCHES: Final[Mapping[str, MemoryCapability | None]] = {
    "tombstone_days": MemoryCapability.TOMBSTONES,
    "retention_days": None,
    "recall_min_similarity": None,
    "recall_rerank": None,
    "recall_min_relevance": None,
    "recall_rerank_skip_similarity": None,
}


@dataclass(frozen=True)
class ExternalProviderConfig:
    """A stored provider as its type's builder and probe receive it, its key decrypted. Never logged."""

    provider_id: uuid.UUID
    name: str
    type: str
    api_base: str | None
    api_key: str | None = field(repr=False)
    routing_locality: str
    capabilities: frozenset[MemoryCapability]


@dataclass(frozen=True)
class ProviderSettingField:
    """One setting a workspace may choose for a provider type, handed to its backend in ``MemoryContext.settings``."""

    name: str
    label: str
    kind: SettingKind
    default: SettingValue
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None

    def check(self, value: object) -> SettingValue:
        """``value`` as this setting keeps it.

        Raises:
            ValueError: ``value`` is not of the setting's kind, or falls outside its bounds.
        """
        if self.kind == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"{self.label} must be true or false.")
            return value
        if self.kind == "string":
            if not isinstance(value, str) or len(value) > SETTING_STRING_MAX_LENGTH:
                raise ValueError(f"{self.label} must be text of at most {SETTING_STRING_MAX_LENGTH} characters.")
            return value
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{self.label} must be a number.")
        if self.kind == "integer":
            if isinstance(value, float) and not value.is_integer():
                raise ValueError(f"{self.label} must be a whole number.")
            value = int(value)
        elif not math.isfinite(value):
            raise ValueError(f"{self.label} must be a number.")
        if (self.minimum is not None and value < self.minimum) or (self.maximum is not None and value > self.maximum):
            raise ValueError(f"{self.label} must be between {self.minimum} and {self.maximum}.")
        return value


BuildBackend = Callable[[ExternalProviderConfig], MemoryBackend]
ProbeCapabilities = Callable[[ExternalProviderConfig], Awaitable[frozenset[MemoryCapability]]]


@dataclass(frozen=True)
class MemoryProviderType:
    """A kind of memory provider: how to build its backend, ask what it can do, and what a workspace may set.

    ``probe`` asks the provider for the capabilities it declares, and raises
    :class:`~gateway.ports.memory_backend_port.MemoryBackendError` when it cannot answer. ``default_capabilities``
    are assumed until it first does.
    """

    type: str
    label: str
    build: BuildBackend
    probe: ProbeCapabilities
    description: str = ""
    default_capabilities: frozenset[MemoryCapability] = frozenset()
    settings: tuple[ProviderSettingField, ...] = ()
    requires_api_base: bool = True
    requires_api_key: bool = False

    def check_settings(self, values: Mapping[str, object]) -> dict[str, SettingValue]:
        """``values`` kept to this type's settings, each checked; a setting left out keeps its default.

        Raises:
            ValueError: a name this type does not declare, or a value its setting refuses.
        """
        fields = {setting.name: setting for setting in self.settings}
        unknown = sorted(set(values) - fields.keys())
        if unknown:
            raise ValueError(f"{self.label} has no setting named {', '.join(unknown)}.")
        return {name: fields[name].check(value) for name, value in values.items()}

    def settings_with_defaults(self, chosen: Mapping[str, object]) -> dict[str, SettingValue]:
        """Every setting of this type: the workspace's choice where it made one and still holds, else the default."""
        merged: dict[str, SettingValue] = {}
        for setting in self.settings:
            if setting.name in chosen:
                try:
                    merged[setting.name] = setting.check(chosen[setting.name])
                    continue
                except ValueError:
                    pass
            merged[setting.name] = setting.default
        return merged


class MemoryProviderTypes:
    """The provider types this process can build, by name. The composition root registers them at start."""

    def __init__(self, types: Iterable[MemoryProviderType] = ()) -> None:
        self._types: dict[str, MemoryProviderType] = {}
        for provider_type in types:
            self.register(provider_type)

    def register(self, provider_type: MemoryProviderType) -> None:
        """Make a provider type buildable.

        Raises:
            ValueError: the name is malformed, reserved or taken, or a setting is malformed or names a switch
                Otari owns.
        """
        name = provider_type.type
        if not _TYPE_NAME.match(name) or name in RESERVED_TYPE_NAMES:
            raise ValueError(f"{name!r} cannot name a memory provider type")
        if name in self._types:
            raise ValueError(f"memory provider type {name!r} is registered already")
        if len(provider_type.settings) > SETTINGS_MAX_FIELDS:
            raise ValueError(f"memory provider type {name!r} declares more than {SETTINGS_MAX_FIELDS} settings")
        seen: set[str] = set()
        for setting in provider_type.settings:
            if not _SETTING_NAME.match(setting.name) or setting.name in seen:
                raise ValueError(f"memory provider type {name!r} declares a malformed or repeated setting")
            if setting.name in BACKEND_SWITCHES:
                raise ValueError(f"memory provider type {name!r} declares {setting.name!r}, which Otari owns")
            setting.check(setting.default)
            seen.add(setting.name)
        self._types[name] = provider_type

    def get(self, name: str) -> MemoryProviderType | None:
        """The type registered under ``name``, or None where this process cannot build it."""
        return self._types.get(name)

    def all(self) -> list[MemoryProviderType]:
        """Every registered type, by name."""
        return [self._types[name] for name in sorted(self._types)]

    def __contains__(self, name: object) -> bool:
        return name in self._types
