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
from typing import Any, Final, Literal

from gateway.ports.memory_backend_port import MemoryBackend, MemoryCapability

SettingKind = Literal["string", "integer", "number", "boolean"]
SettingValue = str | int | float | bool

# Names a provider type is never registered under: they name Otari's own memory.
RESERVED_TYPE_NAMES = frozenset({"otari", "builtin", "inherit"})
_TYPE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SETTING_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SETTING_STRING_MAX_LENGTH = 512
SETTINGS_MAX_FIELDS = 32

# The workspace switches only Otari's own memory takes: they tune its ranking and its retention, which another
# provider does for itself. Every other switch is Otari's whatever the provider, ``tombstone_days`` included, since
# Otari keeps the tombstones of what a workspace forgot for every provider.
BUILTIN_ONLY_SWITCHES: Final = (
    "retention_days",
    "recall_min_similarity",
    "recall_rerank",
    "recall_min_relevance",
    "recall_rerank_skip_similarity",
)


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
    # What the operator configured beyond the address and key, as the type's ``check_options`` kept it.
    options: Mapping[str, Any] = field(default_factory=dict)
    # An organization's own provider: every connection resolves its host and dials only a public address.
    public_only: bool = False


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
    # For a string setting, the only values it takes; empty takes any text.
    choices: tuple[str, ...] = ()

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
            if self.choices and value not in self.choices:
                raise ValueError(f"{self.label} must be one of {', '.join(self.choices)}.")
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


BuildBackend = Callable[[ExternalProviderConfig, Mapping[str, "SettingValue"]], MemoryBackend]
ProbeCapabilities = Callable[[ExternalProviderConfig], Awaitable[frozenset[MemoryCapability]]]
CheckOptions = Callable[[Mapping[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class MemoryProviderType:
    """A kind of memory provider: how to build its backend, ask what it can do, and what a workspace may set.

    ``build`` takes the stored provider and the workspace's settings for it, and makes no call: the backend it
    builds answers ``capabilities`` from ``config.capabilities``, what the provider declared when last asked.
    ``probe`` asks the provider for the capabilities it declares, and raises
    :class:`~gateway.ports.memory_backend_port.MemoryBackendError` when it cannot answer. ``default_capabilities``
    are assumed until it first does. ``check_options`` takes what an operator configured for one provider of the
    type beyond its address and key, and returns it as it is stored, raising ``ValueError`` with a message for the
    operator where it is wrong; a type without one takes no options.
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
    check_options: CheckOptions | None = None

    def options_of(self, values: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """``values`` as a provider of this type stores them; None where there are none.

        Raises:
            ValueError: the type takes no options and some were given, or its check refuses them.
        """
        if not values:
            return None
        if self.check_options is None:
            raise ValueError(f"{self.label} takes no options.")
        return self.check_options(values) or None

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
            ValueError: the name is malformed, reserved or taken, or a setting is malformed.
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
