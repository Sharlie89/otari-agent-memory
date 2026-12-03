"""Otari's own memory as a :class:`MemoryBackend`, and the resolvers that answer a workspace's backend.

:class:`ProviderMemoryBackendResolver` is the core binding: it answers the provider the deployment, the
workspace's organization and the workspace chose, Otari's own memory included. :class:`BuiltinMemoryBackendResolver`
answers Otari's own memory for every workspace, for a build that connects no other provider.

:class:`OtariMemoryBackend` runs each call on the memory service of one Unit of
Work: entries sealed in this deployment's database, consolidated by its own
models, reviewed by the workspace's admins. Item ids are entry ids as text.

Errors cross as the port names them: an entry the member may not see as
:class:`MemoryItemNotFoundError`, a database failure as
:class:`MemoryBackendError`, and every other refusal of the memory domain as
:class:`MemoryRefusal`, which carries the domain's own words for the agent.
"""

import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC

from gateway.core.database import DATABASE_ERRORS, describe_database_error
from gateway.exceptions import TenancyError
from gateway.exceptions.memory_exceptions import MemoryEntryNotFoundError
from gateway.log_config import logger
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
    MemoryCapability,
    MemoryContext,
    MemoryFlagReason,
    MemoryItem,
    MemoryItemNotFoundError,
    MemoryItemWithHistory,
    MemoryWrite,
    SearchFilters,
    WriteReceipt,
)
from gateway.ports.memory_backend_resolver_port import (
    MemoryBackendChoices,
    MemoryBackendChooser,
    MemoryBackendOption,
)
from gateway.services.memory import (
    MemoryBackendFactory,
    MemoryCaller,
    MemoryProviderService,
    MemoryRefusal,
    MemoryService,
    OpenedEntry,
    SelectedMemoryProvider,
    SignalReceipt,
)


class OtariMemoryBackend(MemoryBackend):
    """Otari's own memory, on one Unit of Work's memory service."""

    def __init__(self, service: MemoryService) -> None:
        self._service = service

    @property
    def name(self) -> str:
        return MemoryService.BACKEND_NAME

    @property
    def capabilities(self) -> frozenset[MemoryCapability]:
        return frozenset(MemoryCapability)

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        earlier = "\n\n".join(reversed(context)) or None
        found = await _run(self._service.recall(_caller(ctx), turn, context=earlier))
        return [_item(recalled.entry, recalled.relevance) for recalled in found[:limit]]

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        filters = filters or SearchFilters()
        found = await _run(
            self._service.search(
                _caller(ctx), query, limit=limit, kinds=filters.kinds, since=filters.since, until=filters.until
            )
        )
        return [_item(recalled.entry, recalled.relevance) for recalled in found]

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        found = await _run(self._service.get(_caller(ctx), _entry_id(item_id)))
        return MemoryItemWithHistory(_item(found.entry), tuple(_item(version) for version in found.versions))

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        proposal_id = await _run(
            self._service.propose(
                _caller(ctx),
                text=write.text,
                kind=write.kind,
                scope=write.scope,
                external=write.external,
                observed_at=write.observed_at,
            )
        )
        return WriteReceipt(state="pending", id=str(proposal_id))

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        return await _run(self._service.forget(_caller(ctx), _entry_id(item_id)))

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt:
        return _receipt(await _run(self._service.confirm(_caller(ctx), _entry_id(item_id))))

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt:
        return _receipt(await _run(self._service.flag(_caller(ctx), _entry_id(item_id), reason)))

    async def erase(self, workspace_id: uuid.UUID) -> None:
        await _run(self._service.erase_workspace(workspace_id))


class BuiltinMemoryBackendResolver(MemoryBackendChooser):
    """Answers Otari's own memory for every workspace, with nothing to compare it with."""

    def __init__(self, backend: MemoryBackend) -> None:
        self._backend = backend

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        return self._backend

    async def backend_for_provider(self, ctx: MemoryContext, provider_id: uuid.UUID | None) -> MemoryBackend:
        if provider_id is not None:
            raise MemoryBackendError("this deployment connects no other memory provider")
        return self._backend

    async def choices(self, ctx: MemoryContext) -> MemoryBackendChoices:
        own = MemoryBackendOption(None, "Otari", None, self._backend.capabilities)
        return MemoryBackendChoices(current=own, challengers=())


class ProviderMemoryBackendResolver(MemoryBackendChooser):
    """Answers the backend of the provider a workspace's levels chose, built from what was stored.

    ``providers`` selects on the call's Unit of Work, ``factory`` builds a stored provider's backend, and
    ``builtin`` Otari's own. A selection that cannot serve raises ``MemoryProviderUnavailableError``, which every
    memory path already answers as memory being unavailable.
    """

    def __init__(
        self,
        providers: MemoryProviderService,
        factory: MemoryBackendFactory,
        builtin: Callable[[], MemoryBackend],
    ) -> None:
        self._providers = providers
        self._factory = factory
        self._builtin = builtin

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        return self._factory.build(
            await _selected(self._providers.select(ctx.organization_id, ctx.workspace_id)), self._builtin
        )

    async def backend_for_provider(self, ctx: MemoryContext, provider_id: uuid.UUID | None) -> MemoryBackend:
        selected = await _selected(self._providers.select_provider(ctx.organization_id, ctx.workspace_id, provider_id))
        return self._factory.build(selected, self._builtin)

    async def choices(self, ctx: MemoryContext) -> MemoryBackendChoices:
        try:
            return await self._providers.choices(ctx.organization_id, ctx.workspace_id)
        except DATABASE_ERRORS as exc:
            logger.warning("Memory providers could not be read: %s", describe_database_error(exc))
            raise MemoryBackendError("the memory providers could not be read") from exc


async def _selected(selection: Awaitable[SelectedMemoryProvider]) -> SelectedMemoryProvider:
    try:
        return await selection
    except DATABASE_ERRORS as exc:
        logger.warning("The memory provider could not be selected: %s", describe_database_error(exc))
        raise MemoryBackendError("the memory provider could not be selected") from exc


def _caller(ctx: MemoryContext) -> MemoryCaller:
    """The memory service's caller for ``ctx``, which Otari already authorized."""
    if ctx.member_id is None:
        msg = "a memory call names no member"
        raise MemoryBackendError(msg)
    return MemoryCaller(
        workspace_id=ctx.workspace_id,
        member_id=ctx.member_id,
        is_manager=ctx.manages_workspace,
        can_write=ctx.can_write,
        key_may_write=ctx.can_write,
        api_key_id=ctx.api_key_id,
        session_id=ctx.session_id,
        model=ctx.model,
    )


def _entry_id(item_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(item_id)
    except ValueError:
        raise MemoryItemNotFoundError(item_id) from None


def _item(entry: OpenedEntry, relevance: float | None = None) -> MemoryItem:
    return MemoryItem(
        id=str(entry.id),
        text=entry.text,
        kind=entry.kind,
        scope=entry.scope,
        observed_on=entry.observed_at.astimezone(UTC).date(),
        confidence=entry.confidence,
        relevance=relevance,
        trust=entry.trust,
        version=entry.version,
        recorded_at=entry.created_at,
    )


def _receipt(receipt: SignalReceipt) -> FeedbackReceipt:
    return FeedbackReceipt(confidence=receipt.confidence, status=receipt.status)


async def _run[T](call: Awaitable[T]) -> T:
    """``call``'s answer, its errors crossing the port as the port names them."""
    try:
        return await call
    except MemoryEntryNotFoundError as exc:
        raise MemoryItemNotFoundError(exc.message) from exc
    except TenancyError as exc:
        raise MemoryRefusal(exc) from exc
    except DATABASE_ERRORS as exc:
        logger.warning("Otari's memory failed on the database: %s", describe_database_error(exc))
        raise MemoryBackendError("the memory database did not answer") from exc
