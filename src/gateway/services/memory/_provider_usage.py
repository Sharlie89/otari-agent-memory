"""What each call to a memory provider Otari does not run is metered as: its operation, outcome, latency and cost.

Every backend the factory builds for a stored provider is wrapped in :class:`MeteredMemoryBackend`, which times
the call and hands one :class:`ProviderCall` to a :class:`ProviderCallMeter`. The meter only queues it: the usage
domain implements it and writes the rows in batches, off the request path, so automatic recall waits on its
provider and never on its own metering.

A call is priced only where the operator set the provider a rate (:class:`ProviderCallPricing`), and only when
the provider answered: a call that timed out, failed, was cancelled or was refused before it left costs nothing,
since the provider billed nothing for it as far as Otari can tell. With no rate the call is still counted and
timed, and its cost is None, never a guess.

A priced call is charged to the budgets of whoever caused it when its row is written, after the fact and with no
hold, as a batch's results are. A call the meter says is over budget is not made: it is refused before it leaves,
as a model request would be, and memory goes on without it.
"""

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Protocol

from gateway.models.memory import (
    MEMORY_PROVIDER_BILLED_OUTCOMES,
    MEMORY_PROVIDER_MAX_CALL_PRICE,
    MEMORY_PROVIDER_OPERATIONS,
    MemoryProviderCallOutcome,
    MemoryProviderOperation,
)
from gateway.models.money import to_usd
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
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

MAX_CALL_PRICE: Final = Decimal(MEMORY_PROVIDER_MAX_CALL_PRICE)
BILLED_OUTCOMES: Final = frozenset(MEMORY_PROVIDER_BILLED_OUTCOMES)


@dataclass(frozen=True)
class ProviderCallPricing:
    """What the operator says one call to a provider costs, in USD: per operation, else ``per_call``."""

    per_call: Decimal | None = None
    per_operation: Mapping[MemoryProviderOperation, Decimal] = field(default_factory=dict)

    @property
    def is_set(self) -> bool:
        return self.per_call is not None or bool(self.per_operation)

    def price(self, operation: MemoryProviderOperation, outcome: MemoryProviderCallOutcome) -> Decimal | None:
        """What one call cost, or None where it is not priced: no rate for it, or no answer to bill."""
        if outcome not in BILLED_OUTCOMES:
            return None
        return self.per_operation.get(operation, self.per_call)

    def stored(self) -> dict[str, Any] | None:
        """As the provider's row keeps it, rates as decimal strings; None where no rate is set."""
        if not self.is_set:
            return None
        return {
            "per_call": None if self.per_call is None else str(self.per_call),
            "per_operation": {operation: str(rate) for operation, rate in sorted(self.per_operation.items())},
        }

    @classmethod
    def checked(
        cls,
        per_call: Decimal | float | None,
        per_operation: Mapping[MemoryProviderOperation, Decimal | float] | None,
    ) -> "ProviderCallPricing":
        """A pricing from what an operator sent, each rate widened to USD and held to bounds.

        Raises:
            ValueError: a rate is not a number, is negative or above ``MAX_CALL_PRICE``, or names no operation.
        """

        def rate(value: Decimal | float, label: str) -> Decimal:
            try:
                usd = to_usd(value)
            except (InvalidOperation, ValueError, TypeError):
                raise ValueError(f"The price {label} must be a number.") from None
            if not usd.is_finite() or usd < 0 or usd > MAX_CALL_PRICE:
                raise ValueError(f"The price {label} must be between 0 and {MAX_CALL_PRICE} USD.")
            return usd

        operations: dict[MemoryProviderOperation, Decimal] = {}
        for name, value in (per_operation or {}).items():
            if name not in MEMORY_PROVIDER_OPERATIONS:
                raise ValueError(f"No memory operation is named {name!r}.")
            operations[name] = rate(value, f"of {name}")
        return cls(None if per_call is None else rate(per_call, "per call"), operations)

    @classmethod
    def from_stored(cls, stored: Mapping[str, Any] | None) -> "ProviderCallPricing":
        """The pricing a provider's row keeps; a value that does not read is left out rather than guessed."""
        if not stored:
            return cls()

        def read(value: object) -> Decimal | None:
            try:
                usd = Decimal(str(value))
            except InvalidOperation:
                return None
            return usd if usd.is_finite() and 0 <= usd <= MAX_CALL_PRICE else None

        per_call = read(stored["per_call"]) if stored.get("per_call") is not None else None
        raw = stored.get("per_operation")
        operations: dict[MemoryProviderOperation, Decimal] = {}
        if isinstance(raw, Mapping):
            for name, value in raw.items():
                usd = read(value)
                if name in MEMORY_PROVIDER_OPERATIONS and usd is not None:
                    operations[name] = usd
        return cls(per_call, operations)


@dataclass(frozen=True)
class ProviderCall:
    """One call to a memory provider, as its usage row keeps it. No content, no credential."""

    workspace_id: uuid.UUID
    provider_id: uuid.UUID
    provider_name: str
    provider_type: str
    operation: MemoryProviderOperation
    outcome: MemoryProviderCallOutcome
    latency_ms: int
    results: int | None
    api_key_id: str | None
    session_id: str | None
    cost: Decimal | None
    at: datetime
    member_id: uuid.UUID | None = None
    """The member the call ran as, whose budgets its cost is charged to; None for a call about a whole workspace."""
    counts_toward_budget: bool = True
    """False for a key exempt from budgets: the cost is recorded and not charged."""


class ProviderCallMeter(Protocol):
    """Where calls to memory providers are kept as usage and charged to budgets. The usage domain implements it."""

    def record(self, call: ProviderCall) -> None:
        """Queue one call to be written and charged. Never blocks on the database and never raises."""
        ...

    def over_budget(self, workspace_id: uuid.UUID, member_id: uuid.UUID | None, api_key_id: str | None) -> bool:
        """Whether a priced call for this caller would go over a budget that is already used up. Never blocks."""
        ...


class MemoryBudgetExceededError(MemoryBackendError):
    """A priced call was not made: a budget of the key, member or workspace that would pay for it is used up."""


@dataclass(frozen=True)
class MeteredProvider:
    """Which stored provider a metered backend calls, and its rate."""

    provider_id: uuid.UUID
    name: str
    type: str
    pricing: ProviderCallPricing = field(default_factory=ProviderCallPricing)


class MeteredMemoryBackend(MemoryBackend):
    """A stored provider's backend whose every call is timed and handed to ``meter``, whatever it answered."""

    def __init__(
        self,
        backend: MemoryBackend,
        provider: MeteredProvider,
        meter: ProviderCallMeter,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._backend = backend
        self._provider = provider
        self._meter = meter
        self._now = now

    @property
    def name(self) -> str:
        return self._backend.name

    @property
    def capabilities(self) -> frozenset[MemoryCapability]:
        return self._backend.capabilities

    async def _measured[T](
        self,
        operation: MemoryProviderOperation,
        workspace_id: uuid.UUID,
        ctx: MemoryContext | None,
        call: Callable[[], Awaitable[T]],
        judge: Callable[[T], tuple[MemoryProviderCallOutcome, int | None]],
    ) -> T:
        started = time.monotonic()
        outcome: MemoryProviderCallOutcome = "error"
        results: int | None = None
        member_id = ctx.member_id if ctx is not None else None
        api_key_id = ctx.api_key_id if ctx is not None else None
        charged = ctx is None or not ctx.budget_exempt
        try:
            # Only a call that would be charged is held to a budget; a provider with no rate costs nothing.
            if (
                charged
                and self._provider.pricing.price(operation, "ok") is not None
                and self._meter.over_budget(workspace_id, member_id, api_key_id)
            ):
                outcome = "over_budget"
                raise MemoryBudgetExceededError("a budget that pays for this memory provider is used up")
            answer = await call()
            outcome, results = judge(answer)
            return answer
        except MemoryItemNotFoundError:
            outcome = "not_found"
            raise
        except MemoryCapabilityError:
            outcome = "unsupported"
            raise
        except MemoryBackendTimeoutError:
            outcome = "timeout"
            raise
        except asyncio.CancelledError:
            # Automatic recall's own bound, or the client going away, ended the wait.
            outcome = "cancelled"
            raise
        finally:
            self._meter.record(
                ProviderCall(
                    workspace_id=workspace_id,
                    provider_id=self._provider.provider_id,
                    provider_name=self._provider.name,
                    provider_type=self._provider.type,
                    operation=operation,
                    outcome=outcome,
                    latency_ms=max(0, round((time.monotonic() - started) * 1000)),
                    results=results,
                    api_key_id=api_key_id,
                    session_id=ctx.session_id if ctx is not None else None,
                    cost=self._provider.pricing.price(operation, outcome),
                    at=self._now(),
                    member_id=member_id,
                    counts_toward_budget=charged,
                )
            )

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        return await self._measured(
            "recall", ctx.workspace_id, ctx, lambda: self._backend.recall(ctx, turn, context, limit=limit), _found
        )

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        return await self._measured(
            "search",
            ctx.workspace_id,
            ctx,
            lambda: self._backend.search(ctx, query, limit=limit, filters=filters),
            _found,
        )

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        return await self._measured("get", ctx.workspace_id, ctx, lambda: self._backend.get(ctx, item_id), _answered)

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        return await self._measured("add", ctx.workspace_id, ctx, lambda: self._backend.add(ctx, write), _written)

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        return await self._measured(
            "forget", ctx.workspace_id, ctx, lambda: self._backend.forget(ctx, item_id), _answered
        )

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt | None:
        return await self._measured(
            "confirm", ctx.workspace_id, ctx, lambda: self._backend.confirm(ctx, item_id), _answered
        )

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        return await self._measured(
            "flag", ctx.workspace_id, ctx, lambda: self._backend.flag(ctx, item_id, reason), _answered
        )

    async def erase(self, workspace_id: uuid.UUID) -> None:
        await self._measured("erase", workspace_id, None, lambda: self._backend.erase(workspace_id), _answered)


def _found(items: list[MemoryItem]) -> tuple[MemoryProviderCallOutcome, int | None]:
    return "ok", len(items)


def _answered(_: object) -> tuple[MemoryProviderCallOutcome, int | None]:
    return "ok", None


def _written(receipt: WriteReceipt) -> tuple[MemoryProviderCallOutcome, int | None]:
    return ("ok" if receipt.state == "accepted" else receipt.state), None
