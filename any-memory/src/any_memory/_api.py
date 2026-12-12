"""The provider interface."""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from types import TracebackType
from typing import Any, ClassVar, Self

import httpx

from any_memory import _registry
from any_memory._errors import CapabilityNotSupportedError, MissingSettingError, UnsupportedSettingError
from any_memory._http import ProviderHttp
from any_memory._types import (
    Capability,
    Context,
    FeedbackReceipt,
    FlagReason,
    Item,
    ItemWithHistory,
    ProviderMetadata,
    Receipt,
    SearchFilters,
    Write,
)

DEFAULT_TIMEOUT = 10.0
"""Seconds per request when the caller names no timeout."""


class AnyMemory(ABC):
    """An agent memory provider. Build one with ``AnyMemory.create``.

    The public calls check what a provider declares before calling it: a
    ``search`` with filters on a provider without ``search_filters``, an ``add``
    to the member scope without ``member_scope``, and ``confirm`` or ``flag``
    without ``feedback`` raise ``CapabilityNotSupportedError``. A provider
    implements the underscored calls.

    The ``Context`` is the only source of tenancy: a provider derives every
    partition, owner and project it sends from it and never takes one from the
    text of a write or a query.
    """

    METADATA: ClassVar[ProviderMetadata]

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.AsyncClient | None = None,
        capabilities: Iterable[Capability] | None = None,
        **settings: Any,
    ) -> None:
        name = self.METADATA.name
        unknown = sorted(set(settings) - set(self.METADATA.settings))
        if unknown:
            raise UnsupportedSettingError(name, unknown[0])
        if not api_base:
            raise MissingSettingError(name, "api_base")
        if self.METADATA.requires_api_key and not api_key:
            raise MissingSettingError(name, "api_key")
        self._api_key = api_key or None
        self._api_base = api_base.rstrip("/")
        self._settings = settings
        self._declared = None if capabilities is None else frozenset(Capability(name) for name in capabilities)
        self._http = ProviderHttp(name, client, timeout)

    @classmethod
    def create(cls, provider: str, **kwargs: Any) -> "AnyMemory":
        """Build a provider by name.

        Takes ``api_base`` (the service's URL, required), ``api_key`` (sent as
        a bearer credential where the provider takes one), ``timeout`` in
        seconds per request, ``client`` (an ``httpx.AsyncClient`` the caller
        owns, never closed or reconfigured), ``capabilities`` (what the host
        takes the provider to declare, such as what a connection test found,
        instead of asking it) and the provider's own settings by name.
        """
        return _registry.create(provider, **kwargs)

    @classmethod
    def get_supported_providers(cls) -> list[str]:
        """Return the names of every provider this package serves."""
        return _registry.get_supported_providers()

    @classmethod
    def get_provider_class(cls, provider: str) -> type["AnyMemory"]:
        """Return a provider's class without building it."""
        return _registry.get_provider_class(provider)

    @classmethod
    def get_provider_metadata(cls, provider: str) -> ProviderMetadata:
        """Return a provider's metadata."""
        return _registry.get_provider_metadata(provider)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the client the provider opened, if it opened one."""
        await self._http.aclose()

    async def capabilities(self) -> frozenset[Capability]:
        """What the provider does beyond the required calls: the host's ``capabilities`` if given, else its own."""
        if self._declared is None:
            self._declared = await self._discover_capabilities()
        return self._declared

    async def probe(self) -> frozenset[Capability]:
        """Ask the provider what it declares now, whatever was cached or given, and keep the answer.

        It is the connection test: it raises ``ProviderError`` when the provider does not answer.
        """
        self._declared = await self._discover_capabilities()
        return self._declared

    @abstractmethod
    async def _discover_capabilities(self) -> frozenset[Capability]:
        """What the provider declares; one that asks the service does so here, once."""

    async def _require(self, capability: Capability) -> None:
        if capability not in await self.capabilities():
            raise CapabilityNotSupportedError(self.METADATA.name, capability.value)

    async def recall(self, ctx: Context, turn: str, previous_turns: Sequence[str] = (), *, limit: int) -> list[Item]:
        """The items worth handing the model for this turn, best first, at most ``limit``."""
        return (await self._recall(ctx, turn, previous_turns, limit))[:limit]

    async def search(self, ctx: Context, query: str, *, limit: int, filters: SearchFilters | None = None) -> list[Item]:
        """The items that best match ``query``, best first, at most ``limit``."""
        if filters is not None and (filters.kinds is not None or filters.since or filters.until):
            await self._require(Capability.SEARCH_FILTERS)
        return (await self._search(ctx, query, limit, filters))[:limit]

    async def get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        """One item the member may see, with the versions it replaced where the provider keeps them."""
        return await self._get(ctx, item_id)

    async def add(self, ctx: Context, write: Write) -> Receipt:
        """Offer memory one item. ``item_id`` of the receipt is None where the provider does not say."""
        if write.scope == "member":
            await self._require(Capability.MEMBER_SCOPE)
        return await self._add(ctx, write)

    async def forget(self, ctx: Context, item_id: str) -> int:
        """Delete an item and every version it replaced; how many versions went."""
        return await self._forget(ctx, item_id)

    async def confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        """Say an item held up in use; what it left the item at, or None where the provider does not say."""
        await self._require(Capability.FEEDBACK)
        return await self._confirm(ctx, item_id)

    async def flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        """Say an item is wrong, stale, a duplicate or unsafe; what it left the item at, or None."""
        await self._require(Capability.FEEDBACK)
        return await self._flag(ctx, item_id, reason)

    async def erase(self, workspace_id: str) -> None:
        """Delete everything the provider keeps for the workspace."""
        await self._erase(workspace_id)

    @abstractmethod
    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]: ...

    @abstractmethod
    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]: ...

    @abstractmethod
    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory: ...

    @abstractmethod
    async def _add(self, ctx: Context, write: Write) -> Receipt: ...

    @abstractmethod
    async def _forget(self, ctx: Context, item_id: str) -> int: ...

    @abstractmethod
    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None: ...

    @abstractmethod
    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None: ...

    @abstractmethod
    async def _erase(self, workspace_id: str) -> None: ...
