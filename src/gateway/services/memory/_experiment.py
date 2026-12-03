"""What memory saves, and which provider serves it best, measured: sessions dealt into arms and compared.

An experiment is one of two kinds. ``memory vs none`` serves a share of the workspace's sessions without memory
(the ``control`` arm) and the rest with it (the ``memory`` arm). ``provider comparison`` serves the ``memory`` arm
with the workspace's own provider (arm A) and the ``challenger`` arm with another provider (arm B), with an optional
``control`` holdout beside them. The challenger arm's sessions are served from the challenger provider: see
:class:`gateway.services.memory._service.ProviderOverride`.

A session is assigned from its trace id and the instant the experiment began, so
every request of one session lands in the same arm, on every replica, with
nothing stored; restarting the experiment deals the sessions afresh. A request
that names no session is in no arm: it gets memory as usual and is left out of
the comparison, since tokens per session is what is compared.

The comparison is of means per session, with a 95% interval from Welch's normal
approximation. It says nothing until each arm has ``MIN_SESSIONS``: sessions vary
too much for a handful to tell memory's effect from chance.
"""

import hashlib
import math
import statistics
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

ExperimentArm = Literal["control", "memory", "challenger"]
ExperimentMode = Literal["memory_vs_none", "provider_comparison"]

# The provider Otari's own memory goes by, as usage rows and the report name it.
BUILT_IN_PROVIDER = "otari"


@dataclass(frozen=True)
class ProviderChoice:
    """A provider an experiment may name: its key, and what the dashboard calls it.

    The key is the provider's id as text, or ``otari`` for Otari's own memory, which has no provider row.
    """

    id: str
    label: str


def provider_key(provider_id: uuid.UUID | None) -> str:
    """The key an experiment stores for a provider; None, Otari's own memory, is ``otari``."""
    return BUILT_IN_PROVIDER if provider_id is None else str(provider_id)


def provider_id_of(key: str) -> uuid.UUID | None:
    """The provider id a stored key names; ``otari`` is None, Otari's own memory."""
    return None if key == BUILT_IN_PROVIDER else uuid.UUID(key)


# Sessions each arm needs before the comparison is shown as an estimate.
MIN_SESSIONS = 20
_Z_95 = 1.96
_BUCKETS = 10_000


def assign_arm(
    workspace_id: uuid.UUID,
    started_at: datetime | None,
    session_label: str | None,
    holdout_percent: int,
    *,
    compares_providers: bool = False,
) -> ExperimentArm | None:
    """The arm a session is in, or None while no experiment runs or the request names no session.

    The holdout is carved from the start of the hash range, as it always was, so a running memory experiment keeps
    every session in its arm. A provider comparison splits the rest evenly between ``memory`` (arm A) and
    ``challenger`` (arm B), and may have no holdout at all.
    """
    if started_at is None or not session_label or (holdout_percent <= 0 and not compares_providers):
        return None
    material = "\x00".join((str(workspace_id), started_at.isoformat(), session_label))
    bucket = int.from_bytes(hashlib.sha256(material.encode()).digest()[:8], "big") % _BUCKETS
    held = holdout_percent * (_BUCKETS // 100)
    if bucket < held:
        return "control"
    if not compares_providers:
        return "memory"
    return "memory" if (bucket - held) % 2 == 0 else "challenger"


@dataclass(frozen=True)
class SessionUsage:
    """What one session's requests used, its own model calls only: memory's side calls are counted apart."""

    requests: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cost: float | None

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class ProviderCallCost:
    """What one session's calls to a memory provider Otari does not run cost, where the provider has a rate.

    ``cost`` sums the priced calls; ``unpriced`` counts the calls the provider answered with no rate to price them.
    """

    calls: int
    cost: float
    unpriced: int

    def charged_to(self, usage: SessionUsage) -> SessionUsage:
        """``usage`` with these calls' priced cost added; an unknown cost stays unknown."""
        if usage.cost is None or not self.cost:
            return usage
        return replace(usage, cost=usage.cost + self.cost)


@dataclass(frozen=True)
class ArmSummary:
    """One arm's sessions, by their mean and median."""

    sessions: int
    requests_per_session: float
    tokens_per_session: float
    median_tokens_per_session: float
    input_tokens_per_session: float
    output_tokens_per_session: float
    cache_read_tokens_per_session: float
    # None where some session's cost is unknown, as for a model with no price.
    cost_per_session: float | None


@dataclass(frozen=True)
class Difference:
    """The later arm's mean less the earlier one's, with a 95% interval; negative is a saving."""

    absolute: float
    relative: float | None
    low: float
    high: float

    @property
    def conclusive(self) -> bool:
        """Whether the interval excludes no difference at all."""
        return self.high < 0 or self.low > 0


def summarize(sessions: Sequence[SessionUsage]) -> ArmSummary:
    count = len(sessions)
    if count == 0:
        return ArmSummary(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, None)
    costs = [session.cost for session in sessions]
    return ArmSummary(
        sessions=count,
        requests_per_session=statistics.fmean(session.requests for session in sessions),
        tokens_per_session=statistics.fmean(session.tokens for session in sessions),
        median_tokens_per_session=float(statistics.median(session.tokens for session in sessions)),
        input_tokens_per_session=statistics.fmean(session.input_tokens for session in sessions),
        output_tokens_per_session=statistics.fmean(session.output_tokens for session in sessions),
        cache_read_tokens_per_session=statistics.fmean(session.cache_read_tokens for session in sessions),
        cost_per_session=None if any(cost is None for cost in costs) else statistics.fmean(c or 0.0 for c in costs),
    )


def compare(control: Sequence[float], memory: Sequence[float]) -> Difference | None:
    """The second arm's mean less the first's, or None while either has fewer than ``MIN_SESSIONS``."""
    if len(control) < MIN_SESSIONS or len(memory) < MIN_SESSIONS:
        return None
    control_mean, memory_mean = statistics.fmean(control), statistics.fmean(memory)
    error = math.sqrt(statistics.variance(control) / len(control) + statistics.variance(memory) / len(memory))
    absolute = memory_mean - control_mean
    return Difference(
        absolute=absolute,
        relative=absolute / control_mean if control_mean else None,
        low=absolute - _Z_95 * error,
        high=absolute + _Z_95 * error,
    )


ActivityOperation = Literal["recall", "search", "add"]
ActivityOutcome = Literal["ok", "error", "timeout"]
ActivityWriteState = Literal["accepted", "pending", "held"]
ACTIVITY_OPERATIONS: tuple[ActivityOperation, ...] = ("recall", "search", "add")


@dataclass(frozen=True)
class ActivityEvent:
    """One call a session's memory provider answered, or failed to: what the report counts per arm.

    ``results`` is how many items a recall or search returned; ``write_state`` what became of an add. Neither
    carries content. An ``error`` or ``timeout`` is a fallback: the session went on without memory for that call.
    """

    operation: ActivityOperation
    outcome: ActivityOutcome
    latency_ms: int
    results: int | None = None
    write_state: ActivityWriteState | None = None


@dataclass(frozen=True)
class ActivityGroup:
    """Events of one arm that share an operation, an outcome and a write state, as a repository totals them."""

    arm: str
    provider: str
    operation: str
    outcome: str
    write_state: str | None
    calls: int
    with_results: int
    total_latency_ms: int
    max_latency_ms: int


@dataclass(frozen=True)
class OperationActivity:
    """One operation's calls in an arm."""

    calls: int
    with_results: int
    errors: int
    timeouts: int
    mean_latency_ms: float | None
    max_latency_ms: int | None


@dataclass(frozen=True)
class ArmActivity:
    """What an arm's memory provider did: recalls, searches, writes, failures and how long it took."""

    arm: ExperimentArm
    provider: str | None
    recall: OperationActivity
    search: OperationActivity
    add: OperationActivity
    writes_accepted: int
    writes_pending: int
    writes_held: int

    @property
    def fallbacks(self) -> int:
        """Calls that failed or ran out of time, each answered as if memory held nothing."""
        return sum(op.errors + op.timeouts for op in (self.recall, self.search, self.add))


def summarize_activity(arm: ExperimentArm, provider: str | None, groups: Sequence[ActivityGroup]) -> ArmActivity:
    """An arm's activity from its groups; a provider named in the groups wins over ``provider``."""
    mine = [group for group in groups if group.arm == arm]
    named = next((group.provider for group in mine), provider)

    def operation(name: ActivityOperation) -> OperationActivity:
        rows = [group for group in mine if group.operation == name]
        calls = sum(group.calls for group in rows)
        return OperationActivity(
            calls=calls,
            with_results=sum(group.with_results for group in rows if group.outcome == "ok"),
            errors=sum(group.calls for group in rows if group.outcome == "error"),
            timeouts=sum(group.calls for group in rows if group.outcome == "timeout"),
            mean_latency_ms=sum(group.total_latency_ms for group in rows) / calls if calls else None,
            max_latency_ms=max((group.max_latency_ms for group in rows), default=None),
        )

    def written(state: ActivityWriteState) -> int:
        return sum(group.calls for group in mine if group.operation == "add" and group.write_state == state)

    return ArmActivity(
        arm=arm,
        provider=named,
        recall=operation("recall"),
        search=operation("search"),
        add=operation("add"),
        writes_accepted=written("accepted"),
        writes_pending=written("pending"),
        writes_held=written("held"),
    )
