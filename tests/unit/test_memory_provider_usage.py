"""Metering calls to a memory provider Otari does not run: the rate, the wrapper and the report."""

import asyncio
import dataclasses
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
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
from gateway.repositories.usage_and_telemetry import ProviderCallGroup
from gateway.services.memory import (
    EffectiveMemoryProvider,
    ExternalProviderConfig,
    MemoryBackendFactory,
    MemoryBudgetExceededError,
    MemoryProviderType,
    MemoryProviderTypes,
    MeteredMemoryBackend,
    MeteredProvider,
    ProviderCall,
    ProviderCallCost,
    ProviderCallPricing,
    SelectedMemoryProvider,
    SessionUsage,
    StoredProvider,
)
from gateway.services.usage_and_telemetry._memory_provider_usage import provider_usage_report

WORKSPACE = uuid.uuid4()
PROVIDER = uuid.uuid4()
SECRET_TEXT = "the deploy key is in vault path ops/prod"
CTX = MemoryContext(
    organization_id=uuid.uuid4(), workspace_id=WORKSPACE, member_id=uuid.uuid4(), api_key_id="key-1", session_id="s-1"
)
WRITE = MemoryWrite(text=SECRET_TEXT, kind="fact", scope="workspace", external=False, observed_at=datetime.now(UTC))


class _Meter:
    def __init__(self, *, spent: bool = False) -> None:
        self.calls: list[ProviderCall] = []
        self.spent = spent
        self.asked: list[tuple[uuid.UUID, uuid.UUID | None, str | None]] = []

    def record(self, call: ProviderCall) -> None:
        self.calls.append(call)

    def over_budget(self, workspace_id: uuid.UUID, member_id: uuid.UUID | None, api_key_id: str | None) -> bool:
        self.asked.append((workspace_id, member_id, api_key_id))
        return self.spent


class _Backend:
    """A provider that answers as told, or raises what it is told to."""

    def __init__(self, *, fails: BaseException | None = None, state: str = "accepted", delay: float = 0.0) -> None:
        self.fails = fails
        self.state = state
        self.delay = delay

    @property
    def name(self) -> str:
        return "everos"

    @property
    def capabilities(self) -> frozenset[MemoryCapability]:
        return frozenset({MemoryCapability.FEEDBACK})

    async def _answer(self) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fails is not None:
            raise self.fails

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        await self._answer()
        return [MemoryItem(id="a", text=SECRET_TEXT, kind="fact", scope="workspace")]

    async def search(
        self, ctx: MemoryContext, query: str, *, limit: int, filters: SearchFilters | None = None
    ) -> list[MemoryItem]:
        await self._answer()
        return []

    async def get(self, ctx: MemoryContext, item_id: str) -> MemoryItemWithHistory:
        await self._answer()
        return MemoryItemWithHistory(MemoryItem(id=item_id, text=SECRET_TEXT, kind="fact", scope="workspace"))

    async def add(self, ctx: MemoryContext, write: MemoryWrite) -> WriteReceipt:
        await self._answer()
        return WriteReceipt(state=self.state, id="b")  # type: ignore[arg-type]

    async def forget(self, ctx: MemoryContext, item_id: str) -> int:
        await self._answer()
        return 1

    async def confirm(self, ctx: MemoryContext, item_id: str) -> FeedbackReceipt | None:
        await self._answer()
        return None

    async def flag(self, ctx: MemoryContext, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        await self._answer()
        return None

    async def erase(self, workspace_id: uuid.UUID) -> None:
        await self._answer()


def _metered(
    backend: _Backend, pricing: ProviderCallPricing | None = None, *, spent: bool = False
) -> tuple[MeteredMemoryBackend, _Meter]:
    meter = _Meter(spent=spent)
    provider = MeteredProvider(PROVIDER, "Team memory", "everos", pricing or ProviderCallPricing())
    return MeteredMemoryBackend(backend, provider, meter), meter


# -- The rate ------------------------------------------------------------------


def test_an_operations_own_rate_wins_over_the_per_call_one_and_only_an_answer_is_priced() -> None:
    pricing = ProviderCallPricing.checked(0.001, {"search": 0.004})

    assert pricing.price("search", "ok") == Decimal("0.004")
    assert pricing.price("recall", "ok") == Decimal("0.001")
    assert pricing.price("add", "pending") == Decimal("0.001")
    assert pricing.price("get", "not_found") == Decimal("0.001"), "the provider answered"
    for outcome in ("timeout", "error", "cancelled", "unsupported"):
        assert pricing.price("recall", outcome) is None, outcome


def test_no_rate_prices_nothing() -> None:
    assert ProviderCallPricing().price("recall", "ok") is None
    assert ProviderCallPricing.checked(None, {"recall": 0.002}).price("search", "ok") is None
    assert ProviderCallPricing().stored() is None


def test_a_rate_survives_its_row_exactly_and_a_row_that_does_not_read_prices_nothing() -> None:
    pricing = ProviderCallPricing.checked(0.0001, {"recall": 0.0025})

    assert ProviderCallPricing.from_stored(pricing.stored()) == pricing
    garbled = ProviderCallPricing.from_stored({"per_call": "lots", "per_operation": {"recall": "-1", "summarize": "1"}})
    assert not garbled.is_set


@pytest.mark.parametrize(
    ("per_call", "per_operation"),
    [(-0.01, None), (100.01, None), (float("nan"), None), (None, {"summarize": 0.1}), (None, {"recall": -1})],
)
def test_a_rate_out_of_bounds_is_refused(per_call: float | None, per_operation: dict[str, float] | None) -> None:
    with pytest.raises(ValueError):
        ProviderCallPricing.checked(per_call, per_operation)  # type: ignore[arg-type]


# -- The wrapper ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_recall_is_metered_with_its_results_and_its_price_and_no_content() -> None:
    backend, meter = _metered(_Backend(), ProviderCallPricing.checked(0.002, None))

    found = await backend.recall(CTX, SECRET_TEXT, (), limit=3)

    assert [item.text for item in found] == [SECRET_TEXT]
    [call] = meter.calls
    assert (call.operation, call.outcome, call.results, call.cost) == ("recall", "ok", 1, Decimal("0.002"))
    assert (call.workspace_id, call.provider_id, call.api_key_id, call.session_id) == (
        WORKSPACE,
        PROVIDER,
        "key-1",
        "s-1",
    )
    assert call.latency_ms >= 0
    assert SECRET_TEXT not in repr(call)


@pytest.mark.parametrize(
    ("fails", "outcome"),
    [
        (MemoryBackendTimeoutError("slow"), "timeout"),
        (MemoryItemNotFoundError("gone"), "not_found"),
        (MemoryCapabilityError(MemoryCapability.FEEDBACK), "unsupported"),
        (MemoryBackendError("down"), "error"),
    ],
)
@pytest.mark.asyncio
async def test_a_failure_is_metered_by_what_it_was_and_still_raised(fails: Exception, outcome: str) -> None:
    backend, meter = _metered(_Backend(fails=fails), ProviderCallPricing.checked(0.002, None))

    with pytest.raises(type(fails)):
        await backend.get(CTX, "a")

    [call] = meter.calls
    assert call.outcome == outcome
    assert call.cost == (Decimal("0.002") if outcome == "not_found" else None)


@pytest.mark.asyncio
async def test_a_call_its_caller_stopped_waiting_for_is_metered_as_cancelled() -> None:
    backend, meter = _metered(_Backend(delay=5))

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await backend.recall(CTX, "deploy", (), limit=3)

    [call] = meter.calls
    assert (call.operation, call.outcome, call.cost) == ("recall", "cancelled", None)


@pytest.mark.asyncio
async def test_a_write_is_metered_by_what_became_of_it_and_every_operation_is_named() -> None:
    backend, meter = _metered(_Backend(state="pending"))

    await backend.add(CTX, WRITE)
    await backend.search(CTX, "deploy", limit=5)
    await backend.forget(CTX, "a")
    await backend.confirm(CTX, "a")
    await backend.flag(CTX, "a", "stale")
    await backend.erase(WORKSPACE)

    assert [(call.operation, call.outcome) for call in meter.calls] == [
        ("add", "pending"),
        ("search", "ok"),
        ("forget", "ok"),
        ("confirm", "ok"),
        ("flag", "ok"),
        ("erase", "ok"),
    ]
    assert meter.calls[1].results == 0
    assert meter.calls[-1].api_key_id is None, "erasing a workspace names no caller"
    assert backend.name == "everos" and MemoryCapability.FEEDBACK in backend.capabilities


# -- The factory ---------------------------------------------------------------


def _selected(pricing: ProviderCallPricing) -> SelectedMemoryProvider:
    stored = StoredProvider(PROVIDER, "Team memory", "everos", "private", True, False, frozenset())
    config = ExternalProviderConfig(
        provider_id=PROVIDER,
        name="Team memory",
        type="everos",
        api_base="https://memory.example",
        api_key=None,
        routing_locality="private",
        capabilities=frozenset(),
    )
    effective = EffectiveMemoryProvider(kind="external", source="organization", provider=stored, provider_id=PROVIDER)
    return SelectedMemoryProvider(effective, config, {}, pricing)


def _types() -> MemoryProviderTypes:
    async def probe(config: ExternalProviderConfig) -> frozenset[MemoryCapability]:
        return frozenset()

    return MemoryProviderTypes([MemoryProviderType("everos", "EverOS", lambda config, settings: _Backend(), probe)])


@pytest.mark.asyncio
async def test_the_factory_meters_a_stored_providers_backend_at_its_rate_and_never_otaris_own() -> None:
    meter = _Meter()
    factory = MemoryBackendFactory(_types(), meter)
    own = _Backend()

    external = factory.build(_selected(ProviderCallPricing.checked(None, {"recall": 0.01})), lambda: own)
    await external.recall(CTX, "deploy", (), limit=3)
    builtin = factory.build(SelectedMemoryProvider(EffectiveMemoryProvider("builtin", "deployment")), lambda: own)

    assert builtin is own
    [call] = meter.calls
    assert (call.provider_name, call.provider_type, call.cost) == ("Team memory", "everos", Decimal("0.01"))
    unmetered = MemoryBackendFactory(_types()).build(_selected(ProviderCallPricing()), lambda: own)
    assert not isinstance(unmetered, MeteredMemoryBackend)


# -- The report and the experiment ---------------------------------------------


def _group(
    provider: uuid.UUID | None, name: str, operation: str, outcome: str, calls: int, **rest: object
) -> ProviderCallGroup:
    fields: dict[str, object] = {
        "provider_type": "everos",
        "total_latency_ms": 100 * calls,
        "max_latency_ms": 150,
        "cost": None,
        "priced": 0,
        "unpriced": 0,
        **rest,
    }
    return ProviderCallGroup(provider, name, operation=operation, outcome=outcome, calls=calls, **fields)  # type: ignore[arg-type]


def test_the_report_totals_each_provider_and_operation_and_never_invents_a_cost() -> None:
    other = uuid.uuid4()
    groups = [
        _group(PROVIDER, "Team memory", "recall", "ok", 8, cost=Decimal("0.08"), priced=8),
        _group(PROVIDER, "Team memory", "recall", "timeout", 2),
        _group(PROVIDER, "Renamed memory", "add", "pending", 1, cost=Decimal("0.01"), priced=1),
        _group(other, "Unpriced memory", "search", "ok", 3, unpriced=3),
        _group(None, "Removed memory", "recall", "error", 1),
    ]
    now = datetime.now(UTC)

    report = provider_usage_report(groups, start=now, end=now)

    assert report.totals.calls == 15
    assert report.totals.failures == 3
    assert report.totals.cost == pytest.approx(0.09)
    assert (report.totals.priced_calls, report.totals.unpriced_calls) == (9, 3)
    assert [row.provider_name for row in report.providers] == ["Team memory", "Unpriced memory", "Removed memory"]
    team = report.providers[0]
    assert team.calls == 11 and team.outcomes == {"ok": 8, "timeout": 2, "pending": 1}
    assert [operation.operation for operation in team.operations] == ["recall", "add"]
    assert team.operations[0].mean_latency_ms == 100.0
    assert report.providers[1].cost is None, "no call of it was priced"


def test_a_sessions_priced_provider_calls_are_added_to_what_it_cost() -> None:
    usage = SessionUsage(requests=2, input_tokens=10, output_tokens=5, cache_read_tokens=0, cost=0.5)

    assert ProviderCallCost(calls=2, cost=0.25, unpriced=0).charged_to(usage).cost == 0.75
    assert ProviderCallCost(calls=2, cost=0.0, unpriced=2).charged_to(usage) == usage
    unknown = SessionUsage(requests=1, input_tokens=1, output_tokens=1, cache_read_tokens=0, cost=None)
    assert ProviderCallCost(calls=1, cost=0.25, unpriced=0).charged_to(unknown).cost is None


# -- Budgets ---------------------------------------------------------------------


class _Counting(_Backend):
    def __init__(self) -> None:
        super().__init__()
        self.recalls = 0

    async def recall(self, ctx: MemoryContext, turn: str, context: Sequence[str], *, limit: int) -> list[MemoryItem]:
        self.recalls += 1
        return await super().recall(ctx, turn, context, limit=limit)


@pytest.mark.asyncio
async def test_a_priced_call_over_budget_is_not_made_and_is_metered_as_refused() -> None:
    provider = _Counting()
    backend, meter = _metered(provider, ProviderCallPricing.checked(0.002, None), spent=True)

    with pytest.raises(MemoryBudgetExceededError):
        await backend.recall(CTX, "deploy", (), limit=3)

    assert provider.recalls == 0, "the provider is never asked"
    [call] = meter.calls
    assert (call.outcome, call.cost, call.member_id) == ("over_budget", None, CTX.member_id)
    assert meter.asked == [(WORKSPACE, CTX.member_id, "key-1")]


@pytest.mark.asyncio
async def test_a_call_that_costs_nothing_or_is_exempt_is_never_held_to_a_budget() -> None:
    unpriced, unpriced_meter = _metered(_Backend(), spent=True)
    await unpriced.recall(CTX, "deploy", (), limit=3)
    exempt, exempt_meter = _metered(_Backend(), ProviderCallPricing.checked(0.002, None), spent=True)
    await exempt.recall(dataclasses.replace(CTX, budget_exempt=True), "deploy", (), limit=3)

    assert unpriced_meter.asked == [] and unpriced_meter.calls[0].outcome == "ok"
    assert exempt_meter.asked == []
    [call] = exempt_meter.calls
    assert (call.cost, call.counts_toward_budget) == (Decimal("0.002"), False), "recorded, not charged"


@pytest.mark.asyncio
async def test_an_over_budget_call_reaches_an_agent_as_a_budget_refusal() -> None:
    from gateway.exceptions.memory_exceptions import MemoryBudgetExceededError as Refusal
    from gateway.services.memory._access import _refusal

    refusal = _refusal(MemoryBudgetExceededError("spent"))

    assert isinstance(refusal, Refusal)
    assert (refusal.status_code, refusal.error_code) == (403, "budget_exceeded")
