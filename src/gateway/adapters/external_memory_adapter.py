"""Another company's memory service as a ``MemoryBackend``, through the ``any_memory`` library.

``ExternalMemoryBackend`` maps the port's types and errors onto a provider's,
enforces what the provider declares, bounds every call with a timeout, and
takes tenancy only from the :class:`MemoryContext` it is handed: an agent's text
never names a workspace, member or partition.

Phase 2's provider registry builds one per stored connection with
:func:`build_external_memory_backend`, from its factory hook keyed by provider
type; register ``everos``, ``mcp`` and ``otari-protocol`` (``EXTERNAL_MEMORY_PROVIDER_TYPES``)
to it. Validating the connection's base URL (``validate_provider_api_base``)
belongs to the registry, which saves it.

The provider stores what it is sent as plaintext; Otari seals only its own memory.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Mapping, Sequence
from typing import Any, TypeVar

import httpx

import any_memory
from any_memory import AnyMemory, AnyMemoryError
from gateway.log_config import logger
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
    MemoryBackendSetupError,
    MemoryBackendTimeoutError,
    MemoryCapability,
    MemoryCapabilityError,
    MemoryContext,
    MemoryFlagReason,
    MemoryItem,
    MemoryItemNotFoundError,
    MemoryItemWithHistory,
    MemoryWrite,
    SearchFilters,
    WriteReceipt,
)

EXTERNAL_MEMORY_PROVIDER_TYPES = ("everos", "mcp", "otari-protocol")
DEFAULT_TIMEOUT_S = 5.0
"""Per call, an add to EverOS being two requests; automatic recall is bounded by its caller as well."""

_T = TypeVar("_T")
_OWN_SETTINGS = frozenset({"capabilities", "timeout_seconds"})


def _capabilities_of(names: Sequence[object]) -> frozenset[MemoryCapability]:
    known = {capability.value: capability for capability in MemoryCapability}
    return frozenset(known[str(name)] for name in names if str(name) in known)


def _item(item: any_memory.Item) -> MemoryItem:
    return MemoryItem(
        id=item.id,
        text=item.text,
        kind=item.kind,
        scope=item.scope,
        observed_on=item.observed_on,
        confidence=item.confidence,
        relevance=item.relevance,
        trust=item.trust,
        version=item.version,
        recorded_at=item.recorded_at,
    )


def _feedback(receipt: any_memory.FeedbackReceipt | None) -> FeedbackReceipt | None:
    return None if receipt is None else FeedbackReceipt(confidence=receipt.confidence, status=receipt.status)


def _context(ctx: MemoryContext) -> any_memory.Context:
    return any_memory.Context(
        workspace_id=str(ctx.workspace_id),
        organization_id=None if ctx.organization_id is None else str(ctx.organization_id),
        member_id=None if ctx.member_id is None else str(ctx.member_id),
        session_id=ctx.session_id,
        model=ctx.model,
        manages_workspace=ctx.manages_workspace,
        shares=ctx.shares,
        settings=dict(ctx.settings),
    )


class ExternalMemoryBackend(MemoryBackend):
    """A workspace's memory kept by an external provider."""

    def __init__(
        self,
        provider: AnyMemory,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        declared: frozenset[MemoryCapability] | None = None,
    ) -> None:
        self._provider = provider
        self._timeout = timeout
        fixed = provider.METADATA.capabilities
        self._declared = (
            declared if declared is not None else (None if fixed is None else _capabilities_of(list(fixed)))
        )

    @property
    def name(self) -> str:
        return self._provider.METADATA.name

    @property
    def capabilities(self) -> frozenset[MemoryCapability]:
        """What the provider declares; empty until :meth:`ensure_capabilities` for one that tells at run time."""
        return self._declared or frozenset()

    async def ensure_capabilities(self) -> frozenset[MemoryCapability]:
        """Ask the provider what it supports, once, so ``capabilities`` answers; call it when a connection is tested."""
        if self._declared is None:
            discovered = await self._call(self._provider.capabilities())
            self._declared = _capabilities_of(list(discovered))
        return self._declared

    async def probe(self) -> frozenset[MemoryCapability]:
        """Test the connection: ask the provider now what it declares, and keep the answer.

        This is what a registry calls when a connection is saved or tested. It always makes the
        request, whatever was declared or cached before.

        Raises:
            MemoryBackendError: the provider did not answer, answered an error, or answered nonsense.
        """
        discovered = await self._call(self._provider.probe())
        self._declared = _capabilities_of(list(discovered))
        return self._declared

    async def aclose(self) -> None:
        await self._provider.aclose()

    async def _call(self, call: Awaitable[_T]) -> _T:
        """Await a provider call under the timeout, mapping its failures onto the port's."""
        try:
            async with asyncio.timeout(self._timeout):
                return await call
        except any_memory.ItemNotFoundError:
            raise MemoryItemNotFoundError("No such memory item") from None
        except any_memory.MissingToolError as exc:
            # The names are the ones Otari requires or the operator mapped, never the server's own words.
            logger.warning("Memory backend %s lists none of %s", self.name, ", ".join(exc.tools))
            raise MemoryBackendSetupError(
                f"The memory server does not list the tools it needs: {', '.join(exc.tools)}."
            ) from None
        except any_memory.CapabilityNotSupportedError as exc:
            try:
                raise MemoryCapabilityError(MemoryCapability(exc.capability)) from None
            except ValueError:
                raise MemoryBackendError(f"The {self.name} memory backend does not support this call") from None
        except TimeoutError:
            logger.warning("Memory backend %s timed out", self.name)
            raise MemoryBackendTimeoutError(f"The {self.name} memory backend did not answer in time") from None
        except AnyMemoryError as exc:
            logger.warning("Memory backend %s failed: %s", self.name, exc)
            raise MemoryBackendError(f"The {self.name} memory backend could not answer") from None

    async def _require(self, capability: MemoryCapability) -> None:
        if capability not in await self.ensure_capabilities():
            raise MemoryCapabilityError(capability)

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        items = await self._call(self._provider.recall(_context(ctx), turn, context, limit=limit))
        return [_item(item) for item in items][:limit]

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        narrowed = None
        if filters is not None and (filters.kinds is not None or filters.since or filters.until):
            await self._require(MemoryCapability.SEARCH_FILTERS)
            narrowed = any_memory.SearchFilters(kinds=filters.kinds, since=filters.since, until=filters.until)
        items = await self._call(self._provider.search(_context(ctx), query, limit=limit, filters=narrowed))
        return [_item(item) for item in items][:limit]

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        found = await self._call(self._provider.get(_context(ctx), item_id))
        versions = tuple(_item(version) for version in found.versions)
        return MemoryItemWithHistory(item=_item(found.item), versions=versions)

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        if write.scope == "member":
            await self._require(MemoryCapability.MEMBER_SCOPE)
        receipt = await self._call(
            self._provider.add(
                _context(ctx),
                any_memory.Write(
                    text=write.text,
                    kind=write.kind,
                    scope=write.scope,
                    external=write.external,
                    observed_at=write.observed_at,
                    idempotency_key=write.idempotency_key,
                ),
            )
        )
        return WriteReceipt(state=receipt.state, id=receipt.id)

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        return await self._call(self._provider.forget(_context(ctx), item_id))

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt | None:
        await self._require(MemoryCapability.FEEDBACK)
        return _feedback(await self._call(self._provider.confirm(_context(ctx), item_id)))

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        await self._require(MemoryCapability.FEEDBACK)
        return _feedback(await self._call(self._provider.flag(_context(ctx), item_id, reason)))

    async def erase(self, workspace_id: uuid.UUID) -> None:
        await self._call(self._provider.erase(str(workspace_id)))


def build_external_memory_backend(
    provider_type: str,
    base_url: str,
    credential: str | None,
    settings: Mapping[str, Any],
    *,
    client: httpx.AsyncClient | None = None,
) -> ExternalMemoryBackend:
    """Build the backend for one stored connection.

    ``provider_type`` is one of ``EXTERNAL_MEMORY_PROVIDER_TYPES``. ``credential``
    is the decrypted bearer credential, if the connection has one. ``settings``
    holds the connection's own settings: ``timeout_seconds`` (a call's bound),
    ``capabilities`` (names to take as declared instead of asking the provider)
    and the provider's own (EverOS: ``app_id``, ``workspace_owner``,
    ``search_method``; MCP: ``mapping`` and ``auth_header``). A name nothing takes raises ``ValueError``, so a mistake
    fails when the connection is saved rather than at the first call.
    ``client`` is an ``httpx.AsyncClient`` the caller owns and shares, which the
    backend sends through and never closes; None opens one of its own.

    Raises:
        ValueError: unknown provider type, or an unusable setting or URL.
    """
    if provider_type not in EXTERNAL_MEMORY_PROVIDER_TYPES:
        raise ValueError(
            f"unknown memory provider type {provider_type!r}; supported: {', '.join(EXTERNAL_MEMORY_PROVIDER_TYPES)}"
        )
    timeout = settings.get("timeout_seconds", DEFAULT_TIMEOUT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise ValueError("timeout_seconds must be a positive number")
    names = settings.get("capabilities")
    if names is not None and (
        not isinstance(names, list | tuple) or _capabilities_of(names) != {MemoryCapability(str(n)) for n in names}
    ):
        raise ValueError("capabilities must be a list of known capability names")
    provider_settings = {key: value for key, value in settings.items() if key not in _OWN_SETTINGS}
    try:
        provider = AnyMemory.create(
            provider_type,
            api_base=base_url,
            api_key=credential or None,
            timeout=float(timeout),
            capabilities=None if names is None else [any_memory.Capability(str(name)) for name in names],
            client=client,
            **provider_settings,
        )
    except AnyMemoryError as exc:
        raise ValueError(str(exc)) from None
    return ExternalMemoryBackend(
        provider,
        timeout=float(timeout),
        declared=None if names is None else _capabilities_of(names),
    )
