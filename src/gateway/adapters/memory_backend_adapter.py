"""Otari's own memory as a :class:`MemoryBackend`, and the resolver that answers it for every workspace.

:class:`OtariMemoryBackend` runs each call on the memory service of one Unit of
Work: entries sealed in this deployment's database, consolidated by its own
models, reviewed by the workspace's admins. Item ids are entry ids as text.

Errors cross as the port names them: an entry the member may not see as
:class:`MemoryItemNotFoundError`, a database failure as
:class:`MemoryBackendError`, and every other refusal of the memory domain as
:class:`MemoryRefusal`, which carries the domain's own words for the agent.
"""

import uuid
from collections.abc import Awaitable, Sequence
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
from gateway.ports.memory_backend_resolver_port import MemoryBackendResolver
from gateway.services.memory import MemoryCaller, MemoryRefusal, MemoryService, OpenedEntry, SignalReceipt

OTARI_BACKEND = "otari"


class OtariMemoryBackend(MemoryBackend):
    """Otari's own memory, on one Unit of Work's memory service."""

    def __init__(self, service: MemoryService) -> None:
        self._service = service

    @property
    def name(self) -> str:
        return OTARI_BACKEND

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


class BuiltinMemoryBackendResolver(MemoryBackendResolver):
    """Answers Otari's own memory for every workspace: the core binding of :class:`MemoryBackendResolver`."""

    def __init__(self, backend: MemoryBackend) -> None:
        self._backend = backend

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        return self._backend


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
