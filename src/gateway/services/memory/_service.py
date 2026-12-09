"""The memory domain's one service: what agents search, propose, confirm, flag and forget, and the consolidator.

No model is called inside a Unit of Work block, so a slow provider never holds
a transaction open: each use case reads in one block, calls its model, and
writes in another.
"""

import dataclasses
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Literal, Protocol

from gateway.core.config import GatewayConfig
from gateway.core.database import DATABASE_ERRORS, describe_database_error
from gateway.core.unit_of_work import UnitOfWork
from gateway.exceptions.memory_exceptions import (
    MemoryApprovalRefusedError,
    MemoryEntryNotCurrentError,
    MemoryEntryNotFoundError,
    MemoryExperimentInvalidError,
    MemoryModelUnavailableError,
    MemoryOffError,
    MemoryProposalNotFoundError,
    MemoryRankingUnavailableError,
    MemoryReadOnlyError,
    MemoryRefusedError,
    MemoryTooLongError,
    MemoryWriteScopeMissingError,
    NotYoursToForgetError,
    WorkspaceScopeOffError,
)
from gateway.log_config import logger
from gateway.models.memory import (
    MemoryKind,
    MemoryReviewReason,
    MemoryScope,
    MemoryStatus,
    MemoryTrust,
    MemoryWorkspaceSettings,
    MemoryWritePolicy,
)
from gateway.models.tenancy import User
from gateway.ports.memory_backend_port import MemoryBackendError, MemoryContext
from gateway.ports.memory_backend_resolver_port import MemoryBackendChooser
from gateway.ports.memory_ranking_port import (
    MemoryRankingError,
    MemoryRankingPort,
    RankCandidate,
    RankedCandidate,
    RankOrder,
)
from gateway.repositories.memory import MemoryRepositories
from gateway.services.memory._experiment import (
    BUILT_IN_PROVIDER,
    MIN_SESSIONS,
    ActivityEvent,
    ActivityGroup,
    ArmActivity,
    ArmSummary,
    Difference,
    ExperimentArm,
    ExperimentMode,
    ProviderCallCost,
    ProviderChoice,
    SessionUsage,
    assign_arm,
    compare,
    provider_id_of,
    provider_key,
    summarize,
    summarize_activity,
)
from gateway.services.memory._guardrails import GuardrailsUnavailableError, MandatedGuardrails, MemoryGuardrails
from gateway.services.memory._keys import WorkspaceKeys
from gateway.services.memory._lexical import IDENTIFIER_ADMIT, QUERY_MAX_CHARS
from gateway.services.memory._models import (
    EMBEDDING_ENDPOINT,
    RECALL_ENDPOINT,
    Decision,
    DecisionAction,
    MemoryModelError,
    MemoryModels,
    ModelUse,
    Note,
)
from gateway.services.memory._provider_impact import organization_choice
from gateway.services.memory._ranking import LocalMemoryRanking
from gateway.services.memory._recall_vectors import RecallVectors
from gateway.services.memory._scoring import INITIAL_CONFIDENCE, QUARANTINE_FLAGS, confidence, cosine, relevance
from gateway.services.memory._screening import screen
from gateway.services.memory._store import (
    EntryDraft,
    EntryStore,
    OpenedEntry,
    OpenedProposal,
    OpenedTombstone,
    ProposalDraft,
    Provenance,
)
from gateway.services.memory._timing import RERANK_SKIPPED, timed

SEARCH_LIMIT_MAX = 10
HISTORY_LIMIT = 20
# The statuses a confirm or flag may move: a quarantined entry comes back once its flags are outweighed.
_SIGNALLED_STATUSES: frozenset[MemoryStatus] = frozenset({"active", "quarantined"})
# Entries a proposal is compared with, and how alike one must be to count.
NEIGHBOURS = 5
COMPARE_FLOOR = 0.75
# Without a consolidation model, a proposal this alike to an entry adds nothing.
SAME_FLOOR = 0.95
# How alike a proposal must be to an entry for the model's update or no_change of it to stand.
REPLACE_FLOOR = 0.85
# Days a forgotten entry's tombstone is kept where a workspace says nothing else.
DEFAULT_TOMBSTONE_DAYS = 90
# Passes a proposal may fail on a model, or on a mandated guardrail that could not run, before it waits for an
# admin instead.
MAX_ATTEMPTS = 5
# Automatic recall: how alike an entry must be to a request's newest turn, and how many are handed over. How alike
# is the embedding model's own scale: 0.65 suits nomic-embed-text, and another model may want another floor.
DEFAULT_RECALL_MIN_SIMILARITY = 0.65
DEFAULT_RECALL_MAX_ENTRIES = 3
# How far below the most alike entry another may be and still be handed over: one alike only in a name the
# question mentions falls well below what the question is about.
RECALL_MARGIN = 0.1
# Where a workspace checks relevance: the score an entry must reach by default, on qwen3-reranker's scale, and how
# many of the most alike entries the rerank model scores, whatever their similarity, since it is the check.
DEFAULT_RECALL_MIN_RELEVANCE = 0.8
RERANK_CANDIDATES = 10
# The read records automatic recall and the search tool leave, which the experiment counts.
RECALL_TOOL = "auto_recall"
SEARCH_TOOL = "memory_search"

_TRUST_RANK: dict[MemoryTrust, int] = {"external": 0, "agent": 1, "reviewed": 2}

FlagReason = Literal["wrong", "stale", "duplicate", "unsafe"]


class WorkspaceManagers(Protocol):
    """Who may change memory's switches: an organization's owners and admins, and a workspace's own.

    Tenancy implements it with the checks every workspace policy uses.
    """

    async def require_manager(self, user: User, workspace_id: uuid.UUID) -> uuid.UUID:
        """The workspace's organization, unless ``user`` does not manage it; one they cannot see reads as missing."""
        ...

    async def require_organization_manager(self, user: User) -> uuid.UUID:
        """The caller's active organization, unless they are not one of its owners or admins."""
        ...


class SwitchGate(Protocol):
    """Refuses a change to a switch the workspace's memory provider does not take, in the caller's block."""

    async def check_switches(
        self,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        before: Mapping[str, object],
        after: Mapping[str, object],
    ) -> None: ...


class MemoryMeter(Protocol):
    """Where memory's model calls are recorded as its workspace's usage. The usage domain implements it."""

    async def record(self, workspace_id: uuid.UUID, api_key_id: str | None, use: ModelUse) -> None:
        """Stage one call in the open block."""
        ...


@dataclass(frozen=True)
class MemoryCallUsage:
    """What memory's own model calls of one kind used: embedding, recall or consolidation."""

    calls: int
    input_tokens: int
    output_tokens: int
    # USD at the rate in force when the window ended; None where one of the kind's models has no rate.
    cost: float | None = None


class UsageLedger(Protocol):
    """What a workspace's requests used, read for the savings experiment. The usage domain implements it."""

    async def sessions(self, workspace_id: uuid.UUID, since: datetime, until: datetime) -> dict[str, SessionUsage]:
        """Each session's usage of the workspace's requests in the window, by its trace id; side calls left out."""
        ...

    async def memory_calls(
        self, workspace_id: uuid.UUID, since: datetime, until: datetime
    ) -> dict[str, MemoryCallUsage]:
        """Memory's own model calls in the window, by their endpoint."""
        ...

    async def provider_calls(
        self, workspace_id: uuid.UUID, since: datetime, until: datetime
    ) -> dict[str, ProviderCallCost]:
        """Each session's calls to memory providers Otari does not run in the window, by its trace id."""
        ...


@dataclass(frozen=True)
class ProviderOverride:
    """A provider an experiment serves one session from; ``provider_id`` None is Otari's own memory."""

    provider_id: uuid.UUID | None


@dataclass(frozen=True)
class MemoryCaller:
    """Who is asking, as their credential names them: never as a tool argument says."""

    workspace_id: uuid.UUID
    member_id: uuid.UUID
    is_manager: bool
    can_write: bool = True
    # Whether the caller's API key holds memory:write; its role may allow a change its key does not.
    key_may_write: bool = True
    api_key_id: str | None = None
    session_id: str | None = None
    model: str | None = None
    # Whether the caller's key is exempt from budgets: what its calls to a memory provider cost is not charged.
    budget_exempt: bool = False
    # The provider an experiment sends this session to instead of the workspace's own; None is the workspace's.
    # ``MemoryAccess`` serves the call from it through the same checks as any call, and the chooser holds it to
    # what the workspace could choose.
    provider: "ProviderOverride | None" = None


@dataclass(frozen=True)
class Recalled:
    """One search result and what it was ranked by."""

    entry: OpenedEntry
    relevance: float


@dataclass(frozen=True)
class EntryWithHistory:
    entry: OpenedEntry
    versions: list[OpenedEntry]


@dataclass(frozen=True)
class SignalReceipt:
    entry_id: uuid.UUID
    confidence: float
    status: MemoryStatus


@dataclass(frozen=True)
class Swept:
    """What one retention pass deleted from a workspace."""

    entries: int
    proposals: int
    reads: int
    keys: int
    tombstones: int = 0


@dataclass(frozen=True)
class MemoryOffer:
    """What a request through the gateway may get: memory's tools when it asks, or whether it asks or not.

    ``auto_recall`` hands it what memory holds on its newest turn, unasked. ``arm`` is the experiment's arm its
    session is in; the control arm gets none of it. ``provider`` is the provider the arm overrides the workspace's
    own with, and ``provider_label`` the provider the arm is served by, as the report names it.
    """

    on: bool
    every_request: bool
    auto_recall: bool = False
    arm: ExperimentArm | None = None
    provider: ProviderOverride | None = None
    provider_label: str = BUILT_IN_PROVIDER


@dataclass(frozen=True)
class MemoryInForce:
    """A workspace's switches as one call reads them, while memory is on for it and its organization."""

    organization_id: uuid.UUID
    workspace_scope: bool
    write_policy: MemoryWritePolicy
    recall_max_entries: int
    tombstone_days: int = DEFAULT_TOMBSTONE_DAYS


# What the organization's mandated guardrails said of a text written to a memory Otari does not run.
GuardrailVerdict = Literal["passed", "blocked", "unavailable"]


@dataclass(frozen=True)
class OrganizationMemory:
    organization_id: uuid.UUID
    enabled: bool


@dataclass(frozen=True)
class WorkspaceMemory:
    """A workspace's memory switches, its organization's, and how much it holds."""

    workspace_id: uuid.UUID
    organization_enabled: bool
    enabled: bool
    workspace_scope_enabled: bool
    write_policy: MemoryWritePolicy
    offer_to_every_request: bool
    hide_external: bool
    retention_days: int | None
    auto_recall: bool
    recall_min_similarity: float
    recall_max_entries: int
    recall_rerank: bool
    recall_min_relevance: float
    recall_rerank_skip_similarity: float | None
    # The running experiment's holdout, zero while none runs; the last one's window is kept once it stops.
    experiment_holdout_percent: int
    experiment_started_at: datetime | None
    experiment_ended_at: datetime | None
    # The providers of the last provider comparison, None for any other experiment.
    experiment_baseline_provider: str | None
    experiment_challenger_provider: str | None
    tombstone_days: int
    entries: dict[str, int]
    # Proposals the consolidator has yet to decide, those an admin approved included; and the shared ones it held
    # for an admin, which the review queue lists.
    proposals_waiting: int
    proposals_held: int


@dataclass(frozen=True)
class HeldProposal:
    """A shared proposal waiting for an admin, opened, with when it is deleted undecided and the entry it would change.

    ``entry`` is the entry the consolidator named: the one it contradicts, or the reviewed one it would replace.
    None where it named none, or that entry is gone.
    """

    proposal: OpenedProposal
    expires_at: datetime
    entry: OpenedEntry | None


@dataclass(frozen=True)
class SwitchChange:
    enabled: bool
    workspace_scope_enabled: bool
    write_policy: MemoryWritePolicy
    offer_to_every_request: bool
    hide_external: bool
    retention_days: int | None
    auto_recall: bool = False
    recall_min_similarity: float = DEFAULT_RECALL_MIN_SIMILARITY
    recall_max_entries: int = DEFAULT_RECALL_MAX_ENTRIES
    # Checked only where the deployment names a rerank model; kept either way, so naming one later honours it.
    recall_rerank: bool = False
    recall_min_relevance: float = DEFAULT_RECALL_MIN_RELEVANCE
    # Where the most alike entry is at least this alike, hand over by similarity and skip the rerank model's call.
    recall_rerank_skip_similarity: float | None = None
    experiment_holdout_percent: int = 0
    tombstone_days: int = DEFAULT_TOMBSTONE_DAYS


@dataclass(frozen=True)
class ExperimentStart:
    """What a manager asks an experiment to be.

    ``challenger_provider`` set makes it a provider comparison, whose ``holdout_percent`` may be 0. Left out, it
    is memory against none, and the holdout is what it serves without memory.
    """

    holdout_percent: int = 0
    challenger_provider: str | None = None


@dataclass(frozen=True)
class ExperimentReport:
    """The experiment of one workspace: each arm's sessions and provider activity, net of memory's own calls.

    In ``memory_vs_none`` the arms are ``control`` and ``memory``. In ``provider_comparison`` ``memory`` is arm A,
    the workspace's own provider, ``challenger`` is arm B, and ``control`` is the optional holdout.
    """

    mode: ExperimentMode | None
    holdout_percent: int
    started_at: datetime | None
    ended_at: datetime | None
    baseline_provider: str | None
    challenger_provider: str | None
    control: ArmSummary
    memory: ArmSummary
    challenger: ArmSummary | None
    # Tokens and cost per session, memory (arm A) less control; None until each arm has enough.
    tokens: Difference | None
    cost: Difference | None
    # The challenger (arm B) less memory (arm A), in a provider comparison.
    provider_tokens: Difference | None
    provider_cost: Difference | None
    # Memory's own model calls since the experiment began, by kind, which the sessions of the arms Otari's own
    # memory serves cost on top.
    memory_calls: dict[str, MemoryCallUsage]
    memory_call_tokens_per_session: float
    memory_call_cost_per_session: float | None
    # Whether the cost differences include memory's own model calls; false where one of them has no rate.
    cost_includes_memory_calls: bool
    # Whether every call an arm's session made to a memory provider Otari does not run was priced: false where
    # a provider has no rate, whose calls then add nothing to the cost compared.
    cost_includes_provider_calls: bool
    # How often automatic recall found something, and searches agents ran, since the experiment began.
    recalls: int
    recalls_with_results: int
    searches: int
    # What each arm's provider did, by arm, from the events recorded for sessions in an arm.
    activity: list[ArmActivity]
    # Providers a comparison may be started against, and the one arm A is served by now.
    current_provider: ProviderChoice
    available_providers: list[ProviderChoice]
    # Why a comparison cannot start, where no provider is offered.
    comparison_blocked: "ComparisonBlocked | None"
    comparison_blocked_message: str | None
    # Sessions each arm needs before its difference is reported.
    min_sessions: int = MIN_SESSIONS


ComparisonBlocked = Literal["workspaces_may_not_choose", "no_other_provider", "unavailable"]

COMPARISON_BLOCKED: dict[ComparisonBlocked, str] = {
    "workspaces_may_not_choose": (
        "This workspace's organization does not let workspaces choose a memory provider, so there is none to compare "
        "with. An organization owner or admin can allow it."
    ),
    "no_other_provider": "No other memory provider is connected for this workspace to compare with.",
    "unavailable": "The memory providers could not be read. Try again later.",
}
COMPARISON_NOT_OFFERED = "That memory provider cannot be compared in this workspace."


@dataclass(frozen=True)
class _Comparison:
    """What a provider comparison may pick from, and why it may pick nothing."""

    current: ProviderChoice
    available: list[ProviderChoice]
    blocked: ComparisonBlocked | None

    @property
    def message(self) -> str | None:
        return COMPARISON_BLOCKED[self.blocked] if self.blocked else None


@dataclass(frozen=True)
class _Switches:
    """A workspace's memory switches, read once and held past the block that read them."""

    workspace_scope: bool
    hide_external: bool
    write_policy: MemoryWritePolicy
    organization_id: uuid.UUID
    tombstone_days: int = DEFAULT_TOMBSTONE_DAYS


class MemoryService:
    """Store what agents propose and what the consolidator keeps, sealed, and open what a member may recall."""

    # The name Otari's own memory goes by as a backend: the one whose consolidator decides what is kept.
    BACKEND_NAME: ClassVar[str] = "otari"

    def __init__(
        self,
        uow: UnitOfWork,
        repos: MemoryRepositories,
        keys: WorkspaceKeys,
        models: MemoryModels,
        meter: MemoryMeter,
        config: GatewayConfig,
        managers: WorkspaceManagers | None,
        *,
        ledger: UsageLedger | None = None,
        chooser: Callable[[], MemoryBackendChooser] | None = None,
        recall_vectors: RecallVectors | None = None,
        ranking: MemoryRankingPort | None = None,
        guardrails: MemoryGuardrails | None = None,
        switch_gate: SwitchGate | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._uow = uow
        # Which switches the workspace's provider takes; None checks none, for a service no manager calls.
        self._switch_gate = switch_gate
        self._repos = repos
        self._store = EntryStore(repos, keys)
        self._models = models
        self._meter = meter
        self._config = config
        self._managers = managers
        self._ledger = ledger
        # Which providers the workspace could compare, asked of the one resolver that serves every memory call.
        self._chooser = chooser
        # Ranking in this process, over the embeddings it opened and shares with every request of the process
        # (``recall_vectors``; None opens them each turn). A memory service ranks with this one.
        self._local_ranking = LocalMemoryRanking(uow, self._store, recall_vectors)
        # Where recall and search rank: a memory service the deployment runs apart, or this process.
        self._ranking: MemoryRankingPort = ranking or self._local_ranking
        # The guardrails the organization mandates, run over each proposal; None runs none.
        self._guardrails = guardrails
        self._keys = keys
        self._now = now

    # -- What agents call ---------------------------------------------------

    async def search(
        self,
        caller: MemoryCaller,
        query: str,
        *,
        limit: int,
        kinds: Collection[MemoryKind] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[Recalled]:
        """The entries the caller may recall that best match ``query``, best first.

        ``kinds`` keeps only entries of those kinds, and ``since``/``until`` only versions created in that window,
        both ends included. They narrow what is listed before it is ranked.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryModelUnavailableError: the query could not be embedded.
        """
        async with self._uow:
            switches = await self._switches(caller.workspace_id)
        with timed("embed"):
            [vector] = await self._embed([query], caller.workspace_id, caller.api_key_id)
        model = self._models.embedding_model
        if model is None:
            return []
        with timed("list"):
            async with self._uow:
                candidates = await self._store.recallable_refs(
                    caller.workspace_id,
                    member_id=caller.member_id,
                    include_workspace=switches.workspace_scope,
                    include_external=not switches.hide_external,
                    embedding_model=model,
                    kinds=kinds,
                    created_from=since,
                    created_until=until,
                )
        most = max(1, min(limit, SEARCH_LIMIT_MAX))
        best = await self._rank(
            caller.workspace_id, candidates, [vector], order="relevance", keep_top=most, texts=[query]
        )
        with timed("hand_over"):
            async with self._uow:
                opened = await self._store.opened(caller.workspace_id, [ranked.id for ranked in best[:most]])
                found = [
                    Recalled(opened[ranked.id], relevance(_score(ranked), ranked.confidence))
                    for ranked in best[:most]
                    if ranked.id in opened
                ]
                await self._record_read(caller, "memory_search", [recalled.entry.id for recalled in found])
        return found

    async def get(self, caller: MemoryCaller, entry_id: uuid.UUID) -> EntryWithHistory:
        """One entry the caller may recall, with the versions it replaced.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryEntryNotFoundError: the caller may recall no entry by that id.
        """
        async with self._uow:
            switches = await self._switches(caller.workspace_id)
            entry = await self._visible_entry(caller, switches, entry_id)
            versions = await self._store.history(caller.workspace_id, entry, limit=HISTORY_LIMIT)
            await self._record_read(caller, "memory_get", [entry.id, *(version.id for version in versions)])
        return EntryWithHistory(entry, versions)

    async def propose(
        self,
        caller: MemoryCaller,
        *,
        text: str,
        kind: MemoryKind,
        scope: MemoryScope,
        external: bool,
        observed_at: datetime | None = None,
    ) -> uuid.UUID:
        """Store one proposal for the consolidator; its id. Nothing becomes memory until it is decided.

        ``observed_at`` is when its evidence was observed; None is now.

        Raises:
            MemoryReadOnlyError: the caller is a workspace viewer.
            MemoryTooLongError: the text is longer than memory keeps.
            MemoryRefusedError: the text carries a credential or personal data.
            MemoryOffError: the workspace has not turned memory on.
            WorkspaceScopeOffError: the proposal is for the shared memory, which the workspace has off.
            MemorySealingUnavailableError: no data key could be had, so nothing was stored.
        """
        text = self.admit_write(caller, text)
        async with self._uow:
            switches = await self._switches(caller.workspace_id)
            if scope == "workspace" and not switches.workspace_scope:
                raise WorkspaceScopeOffError
            return await self._store.write_proposal(
                ProposalDraft(
                    workspace_id=caller.workspace_id,
                    scope=scope,
                    owner_user_id=caller.member_id if scope == "member" else None,
                    kind=kind,
                    trust="external" if external else "agent",
                    text=text,
                    provenance=Provenance(
                        author_user_id=caller.member_id,
                        api_key_id=caller.api_key_id,
                        session_id=caller.session_id,
                        model=caller.model,
                    ),
                    observed_at=observed_at or self._now(),
                )
            )

    def admit_write(self, caller: MemoryCaller, text: str) -> str:
        """``text`` stripped, as memory may be offered it by ``caller``, whichever backend keeps it.

        Raises:
            MemoryReadOnlyError: the caller is a workspace viewer.
            MemoryWriteScopeMissingError: the caller's key lacks memory:write.
            MemoryTooLongError: the text is longer than memory keeps.
            MemoryRefusedError: the text carries a credential or personal data.
        """
        require_write(caller)
        text = text.strip()
        if len(text) > self._config.memory_entry_max_length:
            raise MemoryTooLongError(self._config.memory_entry_max_length)
        finding = screen(text)
        if finding is not None:
            raise MemoryRefusedError(finding)
        return text

    async def in_force(self, workspace_id: uuid.UUID) -> MemoryInForce:
        """The workspace's switches a call is held to, read before it reaches a backend.

        Raises:
            MemoryOffError: the workspace, or its organization, has memory off.
        """
        async with self._uow:
            settings = await self._settings_if_on(workspace_id)
        if settings is None:
            raise MemoryOffError
        return MemoryInForce(
            settings.organization_id,
            settings.workspace_scope_enabled,
            settings.write_policy,
            settings.recall_max_entries,
            settings.tombstone_days,
        )

    async def confirm(self, caller: MemoryCaller, entry_id: uuid.UUID) -> SignalReceipt:
        """Say an entry held up in use. A member counts once per entry, whatever they said before.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryEntryNotFoundError: the caller may recall no entry by that id.
            MemoryEntryNotCurrentError: the entry is an earlier version or has been retired.
        """
        return await self._signal(caller, entry_id, "confirm", None)

    async def flag(self, caller: MemoryCaller, entry_id: uuid.UUID, reason: FlagReason) -> SignalReceipt:
        """Say an entry is wrong or stale. Flagged by enough members, it leaves recall for an admin to look at.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryEntryNotFoundError: the caller may recall no entry by that id.
            MemoryEntryNotCurrentError: the entry is an earlier version or has been retired.
        """
        return await self._signal(caller, entry_id, "flag", reason)

    async def forget(self, caller: MemoryCaller, entry_id: uuid.UUID) -> int:
        """Delete an entry and every version it replaced; how many versions went.

        Its author, its owner, or a workspace manager for a workspace entry, may. Each version leaves a tombstone,
        its embedding alone, for the workspace's ``tombstone_days``, so the same fact proposed again does not come
        straight back: see :meth:`_consolidate_one`.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryEntryNotFoundError: the caller may recall no entry by that id.
            NotYoursToForgetError: the caller may recall it but not remove it.
            MemorySealingUnavailableError: a version's own data key no longer opens and no current one could be
                had, so nothing was deleted.
        """
        require_write(caller)
        async with self._uow:
            switches = await self._switches(caller.workspace_id)
            entry = await self._visible_entry(caller, switches, entry_id)
            allowed = caller.member_id in (entry.author_user_id, entry.owner_user_id) or (
                caller.is_manager and entry.scope == "workspace"
            )
            if not allowed:
                raise NotYoursToForgetError
            versions = await self._store.history(caller.workspace_id, entry, limit=10_000)
            now = self._now()
            await self._store.write_tombstones(
                caller.workspace_id,
                [entry, *versions],
                at=now,
                expires_at=now + timedelta(days=switches.tombstone_days),
            )
            return await self._repos.entries.delete_versions(
                caller.workspace_id, [entry.id, *(version.id for version in versions)]
            )

    async def offer(self, caller: MemoryCaller, session_label: str | None = None) -> MemoryOffer:
        """What memory the caller's request gets, by its workspace's switches and the experiment arm of its session.

        ``session_label`` is the trace id of the request's session, None where it names none.
        """
        async with self._uow:
            settings = await self._repos.settings.of_workspace(caller.workspace_id)
            if await self._switches_if_on(caller.workspace_id) is None or settings is None:
                return MemoryOffer(on=False, every_request=False)
            running = settings.experiment_started_at if settings.experiment_ended_at is None else None
            challenger = settings.experiment_challenger_provider
            arm = assign_arm(
                caller.workspace_id,
                running,
                session_label,
                settings.experiment_holdout_percent,
                compares_providers=challenger is not None,
            )
            labels = {
                "challenger": challenger,
                "memory": settings.experiment_baseline_provider,
            }
            return MemoryOffer(
                on=True,
                every_request=settings.offer_to_every_request,
                auto_recall=settings.auto_recall,
                arm=arm,
                provider=ProviderOverride(provider_id_of(challenger)) if arm == "challenger" and challenger else None,
                provider_label=labels.get(arm or "") or BUILT_IN_PROVIDER,
            )

    async def recall(self, caller: MemoryCaller, query: str, *, context: str | None = None) -> list[Recalled]:
        """What the caller may recall that is alike enough to ``query``, best first, for a request's newest turn.

        ``context`` is the user's turns before it. An entry is as alike as the more alike of the turn alone and the
        turn read after ``context``: a follow-up finds what its conversation is about, and a question that changes
        the subject is not held to the old one.

        Where the workspace checks relevance, the deployment's rerank model scores the entries most alike against
        the turn, with ``context`` after it as an aside, and those reaching the workspace's score are handed over.
        The turn comes first: led by the conversation before it, a reranker favours entries about that
        conversation even once the subject changed. Otherwise, or when the check fails, entries clearing the
        similarity floor are, less those well below the most alike, and so are entries sharing an identifier the
        turn names (see ``_lexical``), however alike their embedding.

        Where the lexical lane ran, the entries the reranker reads, and what is handed over, are ordered by the
        fused score rather than by similarity; the floor, the margin and the reranker's score still decide what
        is handed over.

        Empty where the workspace does not recall automatically. Only what is handed over is recorded as read.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryModelUnavailableError: the query could not be embedded.
        """
        async with self._uow:
            switches = await self._switches(caller.workspace_id)
            settings = await self._repos.settings.of_workspace(caller.workspace_id)
            if settings is None or not settings.auto_recall:
                return []
            floor, most = settings.recall_min_similarity, settings.recall_max_entries
            min_relevance = settings.recall_min_relevance if settings.recall_rerank else None
            sure = settings.recall_rerank_skip_similarity if settings.recall_rerank else None
        texts = [query] if not context else [query, f"{context}\n\n{query}"]
        with timed("embed"):
            vectors = await self._embed(texts, caller.workspace_id, caller.api_key_id, endpoint=RECALL_ENDPOINT)
        model = self._models.embedding_model
        if model is None:
            return []
        with timed("list"):
            async with self._uow:
                candidates = await self._store.recallable_refs(
                    caller.workspace_id,
                    member_id=caller.member_id,
                    include_workspace=switches.workspace_scope,
                    include_external=not switches.hide_external,
                    embedding_model=model,
                )
        # The most alike, which the rerank model checks, and every other alike enough to be handed over without it.
        alike = await self._rank(
            caller.workspace_id,
            candidates,
            vectors,
            order="similarity",
            keep_top=RERANK_CANDIDATES,
            keep_above=floor,
            texts=texts,
        )
        most_alike = max((candidate.similarity for candidate in alike), default=floor)
        # Each kept entry's score, id and confidence; texts are opened only for what the reranker reads and what
        # is handed over.
        kept: list[tuple[float, uuid.UUID, float]] | None = None
        opened: dict[uuid.UUID, OpenedEntry] = {}
        # Where the workspace says how alike is alike enough to need no check, an entry that alike is handed over
        # by similarity, without the rerank model's call.
        unmistakable = sure is not None and bool(alike) and most_alike >= sure
        if unmistakable:
            RERANK_SKIPPED.inc()
        if min_relevance is not None and self._models.can_rerank and not unmistakable:
            with timed("rerank"):
                asked = query if not context else f"{query}\n(Said earlier in the conversation: {context})"
                checked = [candidate.id for candidate in alike[:RERANK_CANDIDATES]]
                async with self._uow:
                    opened = await self._store.opened(caller.workspace_id, checked)
                relevant = await self._relevant(
                    caller, asked, [opened[entry_id] for entry_id in checked if entry_id in opened]
                )
            if relevant is not None:
                kept = [(score, entry.id, entry.confidence) for score, entry in relevant if score >= min_relevance]
        if kept is None:
            kept = [
                (_score(candidate), candidate.id, candidate.confidence)
                for candidate in alike
                if candidate.similarity >= max(floor, most_alike - RECALL_MARGIN)
                or candidate.identifier >= IDENTIFIER_ADMIT
            ]
        chosen = sorted(kept, key=lambda scored: relevance(scored[0], scored[2]), reverse=True)[:most]
        if not chosen:
            return []
        with timed("hand_over"):
            async with self._uow:
                unopened = [entry_id for _, entry_id, _ in chosen if entry_id not in opened]
                if unopened:
                    opened.update(await self._store.opened(caller.workspace_id, unopened))
                ranked = [
                    Recalled(opened[entry_id], relevance(score, confidence))
                    for score, entry_id, confidence in chosen
                    if entry_id in opened
                ]
                if ranked:
                    await self._record_read(caller, RECALL_TOOL, [recalled.entry.id for recalled in ranked])
        return ranked

    async def _rank(
        self,
        workspace_id: uuid.UUID,
        candidates: Sequence[RankCandidate],
        queries: Sequence[Sequence[float]],
        *,
        order: RankOrder,
        keep_top: int,
        keep_above: float | None = None,
        texts: Sequence[str] | None = None,
    ) -> list[RankedCandidate]:
        """Rank on the deployment's ranker, with the lexical lane over ``texts`` where the deployment runs it."""
        lexical = [text[-QUERY_MAX_CHARS:] for text in texts] if texts and self._config.memory_lexical_search else None
        try:
            with timed("rank"):
                return await self._ranking.rank(
                    workspace_id,
                    candidates,
                    queries,
                    order=order,
                    keep_top=keep_top,
                    keep_above=keep_above,
                    texts=lexical,
                )
        except MemoryRankingError as exc:
            logger.warning("Memory could not rank what a member may recall: %s", exc)
            raise MemoryRankingUnavailableError from exc

    # -- What a memory service does for the gateways that hand ranking to it --

    async def rank_here(
        self,
        workspace_id: uuid.UUID,
        candidates: Sequence[RankCandidate],
        queries: Sequence[Sequence[float]],
        *,
        order: RankOrder,
        keep_top: int,
        keep_above: float | None = None,
        texts: Sequence[str] | None = None,
    ) -> list[RankedCandidate]:
        """Rank in this process, whatever ranker the service was given: the memory service's side of the port.

        Only the workspace's own entries are opened, under its row-level security; an id it does not hold is left
        out. Which of them a member may recall was decided by the gateway that sent them. ``texts`` run the lexical
        lane, unless this deployment has it off.
        """
        return await self._local_ranking.rank(
            workspace_id,
            candidates,
            queries,
            order=order,
            keep_top=keep_top,
            keep_above=keep_above,
            texts=texts if self._config.memory_lexical_search else None,
        )

    async def forget_here(self, workspace_id: uuid.UUID) -> None:
        """Drop what this process holds of the workspace's embeddings, as a gateway erased its memory."""
        await self._local_ranking.forget(workspace_id)

    async def _relevant(
        self, caller: MemoryCaller, query: str, candidates: list[OpenedEntry]
    ) -> list[tuple[float, OpenedEntry]] | None:
        """Each candidate with how relevant the rerank model scores it to ``query``; None when it could not."""
        if not candidates:
            return []
        try:
            scores, use = await self._models.rerank(query, [entry.text for entry in candidates])
        except MemoryModelError as exc:
            await self._meter_use(caller.workspace_id, caller.api_key_id, exc.use)
            logger.warning("Automatic recall could not check relevance; it falls back to similarity")
            return None
        await self._meter_use(caller.workspace_id, caller.api_key_id, use)
        return list(zip(scores, candidates, strict=True))

    # -- What workspace managers call ----------------------------------------

    async def organization_memory(self, user: User) -> OrganizationMemory:
        """The caller's organization's switch. Its owners and admins only."""
        organization_id = await self._managers_or_fail().require_organization_manager(user)
        async with self._uow:
            return OrganizationMemory(organization_id, await self._repos.organizations.enabled(organization_id))

    async def change_organization_switch(self, user: User, *, enabled: bool) -> OrganizationMemory:
        """Turn memory on or off for every workspace of the caller's organization. Off deletes nothing.

        On lets each workspace's managers turn it on for their workspace; off stops recall in all of them at once.
        """
        organization_id = await self._managers_or_fail().require_organization_manager(user)
        async with self._uow:
            await self._repos.organizations.put(organization_id, enabled=enabled)
        logger.info("Memory was turned %s for organization %s", "on" if enabled else "off", organization_id)
        return OrganizationMemory(organization_id, enabled)

    async def workspace_memory(self, user: User, workspace_id: uuid.UUID) -> WorkspaceMemory:
        """The workspace's switches and what it holds. Reading them takes the same role as changing them."""
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            return await self._workspace_memory(workspace_id, organization_id)

    async def change_switches(self, user: User, workspace_id: uuid.UUID, change: SwitchChange) -> WorkspaceMemory:
        """Set the workspace's switches. Turning memory off stops recall at once and deletes nothing.

        A workspace can be switched on while its organization has memory off; it runs once both are on.
        """
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            current = await self._repos.settings.of_workspace(workspace_id)
            if self._switch_gate is not None:
                before = _stored_switches(current) if current is not None else dataclasses.asdict(_DEFAULT_SWITCHES)
                await self._switch_gate.check_switches(
                    organization_id, workspace_id, before, dataclasses.asdict(change)
                )
            experiment, experiment_providers = self._experiment_for_switches(current, change.experiment_holdout_percent)
            await self._repos.settings.put(
                workspace_id,
                organization_id=organization_id,
                enabled=change.enabled,
                workspace_scope_enabled=change.workspace_scope_enabled,
                write_policy=change.write_policy,
                offer_to_every_request=change.offer_to_every_request,
                hide_external=change.hide_external,
                retention_days=change.retention_days,
                auto_recall=change.auto_recall,
                recall_min_similarity=change.recall_min_similarity,
                recall_max_entries=change.recall_max_entries,
                rerank=(change.recall_rerank, change.recall_min_relevance, change.recall_rerank_skip_similarity),
                experiment=experiment,
                experiment_providers=experiment_providers,
                tombstone_days=change.tombstone_days,
            )
            return await self._workspace_memory(workspace_id, organization_id)

    async def start_experiment(self, user: User, workspace_id: uuid.UUID, start: ExperimentStart) -> None:
        """Start the workspace's experiment, dealing its sessions afresh; one running with this spec keeps running.

        Memory against none serves ``holdout_percent`` (1 to 50) of sessions without memory. A provider comparison
        serves half of the rest from ``challenger_provider``, which must be one the directory offers, and may hold
        out 0 to 50 percent beside. Either replaces an experiment that ran before.

        Raises:
            MemoryOffError: the workspace has not turned memory on.
            MemoryExperimentInvalidError: the holdout is out of range, or the challenger is not a provider the
                workspace may compare.
        """
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            settings = await self._repos.settings.of_workspace(workspace_id)
        if settings is None or not settings.enabled:
            raise MemoryOffError
        challenger = start.challenger_provider
        if not 0 <= start.holdout_percent <= 50 or (challenger is None and start.holdout_percent < 1):
            raise MemoryExperimentInvalidError(
                "Hold out 1 to 50 percent of sessions without memory, or 0 to 50 beside a provider comparison."
            )
        baseline: str | None = None
        if challenger is not None:
            comparison = await self._comparison(organization_id, workspace_id)
            if challenger not in {choice.id for choice in comparison.available}:
                raise MemoryExperimentInvalidError(
                    COMPARISON_BLOCKED[comparison.blocked] if comparison.blocked else COMPARISON_NOT_OFFERED
                )
            baseline = comparison.current.id
        async with self._uow:
            current = await self._repos.settings.of_workspace(workspace_id)
            if current is None or not current.enabled:
                raise MemoryOffError
            same = (
                current.experiment_ended_at is None
                and current.experiment_started_at is not None
                and current.experiment_holdout_percent == start.holdout_percent
                and current.experiment_challenger_provider == challenger
            )
            window = (
                (start.holdout_percent, current.experiment_started_at, None)
                if same
                else (start.holdout_percent, self._now(), None)
            )
            providers = (current.experiment_baseline_provider, challenger) if same else (baseline, challenger)
            await self._repos.settings.set_experiment(
                workspace_id, organization_id=organization_id, experiment=window, experiment_providers=providers
            )
        logger.info(
            "Memory experiment (%s) started in workspace %s by %s",
            "provider comparison" if challenger else "memory vs none",
            workspace_id,
            user.id,
        )

    async def stop_experiment(self, user: User, workspace_id: uuid.UUID) -> None:
        """Stop the running experiment and keep its window, so its results still read. None running changes nothing."""
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            current = await self._repos.settings.of_workspace(workspace_id)
            if current is None or current.experiment_started_at is None or current.experiment_ended_at is not None:
                return
            await self._repos.settings.set_experiment(
                workspace_id,
                organization_id=organization_id,
                experiment=(current.experiment_holdout_percent, current.experiment_started_at, self._now()),
                experiment_providers=(current.experiment_baseline_provider, current.experiment_challenger_provider),
            )

    async def record_activity(
        self, caller: MemoryCaller, arm: ExperimentArm, provider: str, event: ActivityEvent
    ) -> None:
        """Keep one call a session's provider answered, for the report. It carries no content."""
        async with self._uow:
            await self._repos.provider_events.record(
                caller.workspace_id,
                arm=arm,
                provider=provider,
                operation=event.operation,
                outcome=event.outcome,
                results=event.results,
                write_state=event.write_state,
                latency_ms=event.latency_ms,
            )

    async def experiment_report(self, user: User, workspace_id: uuid.UUID) -> ExperimentReport:
        """The workspace's experiment: the running one, or the last one once it stopped.

        Only sessions and calls inside its window are counted. Reading it takes a manager.

        Memory's own model calls are charged to the sessions of the arms Otari's own memory serves, as a mean per
        session, for tokens and cost alike: they have no session of their own, since embedding and consolidation
        run beside the request. A provider Otari does not run bills its own model calls elsewhere, so its arm is
        charged none of those; each of its sessions is charged what that session's calls to it cost, where the
        operator set the provider a rate.
        """
        organization_id = await self._managers_or_fail().require_manager(user, workspace_id)
        if self._ledger is None:
            msg = "this memory service was built without a usage ledger"
            raise RuntimeError(msg)
        comparison = await self._comparison(organization_id, workspace_id)
        current_provider, available = comparison.current, comparison.available
        async with self._uow:
            settings = await self._repos.settings.of_workspace(workspace_id)
        empty = summarize([])
        if settings is None or settings.experiment_started_at is None:
            return ExperimentReport(
                mode=None,
                holdout_percent=0,
                started_at=None,
                ended_at=None,
                baseline_provider=None,
                challenger_provider=None,
                control=empty,
                memory=empty,
                challenger=None,
                tokens=None,
                cost=None,
                provider_tokens=None,
                provider_cost=None,
                memory_calls={},
                memory_call_tokens_per_session=0.0,
                memory_call_cost_per_session=None,
                cost_includes_memory_calls=True,
                cost_includes_provider_calls=True,
                recalls=0,
                recalls_with_results=0,
                searches=0,
                activity=[],
                current_provider=current_provider,
                available_providers=available,
                comparison_blocked=comparison.blocked,
                comparison_blocked_message=comparison.message,
            )
        holdout, started_at, ended_at = (
            settings.experiment_holdout_percent,
            settings.experiment_started_at,
            settings.experiment_ended_at,
        )
        baseline, challenger_provider = settings.experiment_baseline_provider, settings.experiment_challenger_provider
        compares = challenger_provider is not None
        until = ended_at or self._now()
        sessions = await self._ledger.sessions(workspace_id, started_at, until)
        calls = await self._ledger.memory_calls(workspace_id, started_at, until)
        provider_calls = await self._ledger.provider_calls(workspace_id, started_at, until)
        arms: dict[ExperimentArm, list[SessionUsage]] = {"control": [], "memory": [], "challenger": []}
        unpriced_provider_calls = 0
        for label, usage in sessions.items():
            arm = assign_arm(workspace_id, started_at, label, holdout, compares_providers=compares)
            if arm is None:
                continue
            # A provider's priced calls fall on the very session they served.
            spent = provider_calls.get(label)
            if spent is not None:
                usage = spent.charged_to(usage)
                unpriced_provider_calls += spent.unpriced
            arms[arm].append(usage)

        # Memory's own calls fall on the sessions of the arms Otari's own memory serves.
        metered: set[ExperimentArm] = set()
        if baseline in (None, BUILT_IN_PROVIDER):
            metered.add("memory")
        if challenger_provider == BUILT_IN_PROVIDER:
            metered.add("challenger")
        charged = sum(len(arms[arm]) for arm in metered)
        call_tokens = sum(use.input_tokens + use.output_tokens for use in calls.values())
        call_costs = [use.cost for use in calls.values()]
        priced = all(cost is not None for cost in call_costs)
        token_share = call_tokens / charged if charged else 0.0
        cost_share = sum(cost or 0.0 for cost in call_costs) / charged if charged else 0.0
        every_session_priced = all(s.cost is not None for group in arms.values() for s in group)

        def difference(
            first: ExperimentArm, second: ExperimentArm, measure: Literal["tokens", "cost"]
        ) -> Difference | None:
            if measure == "cost" and not (every_session_priced and priced):
                return None
            share = token_share if measure == "tokens" else cost_share

            def values(arm: ExperimentArm) -> list[float]:
                extra = share if arm in metered else 0.0
                return [(s.tokens if measure == "tokens" else s.cost or 0.0) + extra for s in arms[arm]]

            return compare(values(first), values(second))

        async with self._uow:
            reads = await self._repos.reads.count_by_tool(workspace_id, since=started_at, until=until)
            totals = await self._repos.provider_events.totals(workspace_id, since=started_at, until=until)
        groups = [ActivityGroup(*row) for row in totals]
        labels: dict[ExperimentArm, str | None] = {
            "memory": baseline or BUILT_IN_PROVIDER,
            "challenger": challenger_provider,
        }
        shown: tuple[ExperimentArm, ...] = ("memory", "challenger") if compares else ("memory",)
        recall_calls = calls.get(RECALL_ENDPOINT)
        return ExperimentReport(
            mode="provider_comparison" if compares else "memory_vs_none",
            holdout_percent=holdout,
            started_at=started_at,
            ended_at=ended_at,
            baseline_provider=baseline,
            challenger_provider=challenger_provider,
            control=summarize(arms["control"]),
            memory=summarize(arms["memory"]),
            challenger=summarize(arms["challenger"]) if compares else None,
            tokens=difference("control", "memory", "tokens") if holdout > 0 else None,
            cost=difference("control", "memory", "cost") if holdout > 0 else None,
            provider_tokens=difference("memory", "challenger", "tokens") if compares else None,
            provider_cost=difference("memory", "challenger", "cost") if compares else None,
            memory_calls=calls,
            memory_call_tokens_per_session=token_share,
            memory_call_cost_per_session=cost_share if priced else None,
            cost_includes_memory_calls=every_session_priced and priced,
            cost_includes_provider_calls=unpriced_provider_calls == 0,
            recalls=recall_calls.calls if recall_calls is not None else 0,
            recalls_with_results=reads.get(RECALL_TOOL, 0),
            searches=reads.get(SEARCH_TOOL, 0),
            activity=[summarize_activity(arm, labels[arm], groups) for arm in shown],
            current_provider=current_provider,
            available_providers=available,
            comparison_blocked=comparison.blocked,
            comparison_blocked_message=comparison.message,
        )

    async def _comparison(self, organization_id: uuid.UUID, workspace_id: uuid.UUID) -> "_Comparison":
        """The provider the workspace runs on, the ones it could compare it with, and why there are none.

        Asked of the resolver, which holds each provider to what the workspace could choose, so an experiment
        offers exactly what choosing it would allow. Where it offers none, the organization's own setting
        tells whether that is its policy or only that no other provider is connected.
        """
        own = ProviderChoice(BUILT_IN_PROVIDER, "Otari memory")
        if self._chooser is None:
            return _Comparison(own, [], "no_other_provider")
        chooser = self._chooser()
        try:
            choices = await chooser.choices(MemoryContext(organization_id, workspace_id, member_id=None))
        except MemoryBackendError:
            logger.warning("The memory providers an experiment may compare could not be read")
            return _Comparison(own, [], "unavailable")
        current = ProviderChoice(provider_key(choices.current.provider_id), choices.current.name)
        available = [ProviderChoice(provider_key(each.provider_id), each.name) for each in choices.challengers]
        if available:
            return _Comparison(current, available, None)
        async with self._uow:
            organization = organization_choice(await self._repos.organizations.of_organization(organization_id))
        return _Comparison(
            current, [], "no_other_provider" if organization.workspaces_choose else "workspaces_may_not_choose"
        )

    def _experiment_for_switches(
        self, current: MemoryWorkspaceSettings | None, holdout_percent: int
    ) -> tuple[tuple[int, datetime | None, datetime | None], tuple[str | None, str | None]]:
        """The experiment window and providers a switches change leaves.

        A switches change names a holdout whatever else it changes, so one that leaves the holdout out would stop
        a provider comparison it never meant to touch: a running one is left to its own routes.
        """
        providers = (
            (current.experiment_baseline_provider, current.experiment_challenger_provider)
            if current is not None
            else (None, None)
        )
        if (
            current is not None
            and current.experiment_challenger_provider is not None
            and current.experiment_ended_at is None
        ):
            return (current.experiment_holdout_percent, current.experiment_started_at, None), providers
        window = self._experiment_after(current, holdout_percent)
        same_experiment = current is not None and window[1] == current.experiment_started_at
        return window, providers if same_experiment else (None, None)

    def _experiment_after(
        self, current: MemoryWorkspaceSettings | None, holdout_percent: int
    ) -> tuple[int, datetime | None, datetime | None]:
        """The experiment's holdout, start and end once a change sets ``holdout_percent``.

        Zero stops a running experiment and keeps its window, so its results still read. The holdout it runs
        with keeps it running; another one starts it afresh, dealing every session again.
        """
        if current is None or current.experiment_started_at is None:
            return (holdout_percent, self._now(), None) if holdout_percent > 0 else (0, None, None)
        kept = (current.experiment_holdout_percent, current.experiment_started_at, current.experiment_ended_at)
        running = current.experiment_ended_at is None
        if holdout_percent <= 0:
            return (*kept[:2], self._now()) if running else kept
        if running and current.experiment_holdout_percent == holdout_percent:
            return kept
        return holdout_percent, self._now(), None

    async def erase(self, user: User, workspace_id: uuid.UUID) -> Swept:
        """Delete everything the workspace's memory holds, tombstones included, its data keys last.

        With the keys gone, no backup taken before opens what was deleted. The switches stay as they were.
        """
        await self._managers_or_fail().require_manager(user, workspace_id)
        erased = await self.erase_workspace(workspace_id)
        logger.info("Memory of workspace %s was erased by a manager", workspace_id)
        return erased

    async def erase_workspace(self, workspace_id: uuid.UUID) -> Swept:
        """Delete everything the workspace's memory holds, as :meth:`erase`, with no caller to check."""
        async with self._uow:
            entries = await self._repos.entries.delete_all(workspace_id)
            proposals = await self._repos.proposals.delete_all(workspace_id)
            reads = await self._repos.reads.delete_all(workspace_id)
            await self._repos.provider_events.delete_all(workspace_id)
            tombstones = await self._repos.tombstones.delete_all(workspace_id)
            keys = await self._repos.keys.delete_all(workspace_id)
        self._keys.forget(keys)
        await self._ranking.forget(workspace_id)
        return Swept(entries, proposals, reads, len(keys), tombstones)

    # -- The review queue ---------------------------------------------------

    async def review_queue(self, user: User, workspace_id: uuid.UUID) -> list[HeldProposal]:
        """The workspace's shared proposals waiting for an admin, oldest first, with the entries they would change.

        A member's own proposals are never listed: no admin reads a member's memory, so none is held for one.
        """
        await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            held = await self._store.held_proposals(workspace_id)
            entries = await self._store.opened(
                workspace_id, [proposal.review_entry_id for proposal in held if proposal.review_entry_id is not None]
            )
        max_age = timedelta(hours=self._config.memory_proposal_max_age_hours)
        return [
            HeldProposal(
                proposal=proposal,
                expires_at=proposal.created_at + max_age,
                entry=entries.get(proposal.review_entry_id) if proposal.review_entry_id is not None else None,
            )
            for proposal in held
        ]

    async def approve(self, user: User, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> None:
        """Vouch for a held shared proposal: it goes back to the consolidator as ``reviewed``.

        Neither the review policy nor a mandated guardrail holds it again, and it outranks what agents wrote. One
        held over an entry (a conflict, or a change to a reviewed entry) replaces that entry as its next version.
        What memory never keeps is still refused, whoever vouches for it.

        Raises:
            MemoryProposalNotFoundError: the workspace has no shared proposal waiting for review by that id.
            MemoryApprovalRefusedError: the text carries a credential or personal data.
        """
        await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            proposal = await self._store.held_proposal(workspace_id, proposal_id)
            if proposal is None:
                raise MemoryProposalNotFoundError
            finding = screen(proposal.text)
            if finding is not None:
                raise MemoryApprovalRefusedError(finding)
            if not await self._repos.proposals.approve(workspace_id, proposal_id):
                raise MemoryProposalNotFoundError
        logger.info(
            "Memory proposal %s of workspace %s held for %s was approved by %s",
            proposal_id,
            workspace_id,
            proposal.review_reason,
            user.id,
        )

    async def discard(self, user: User, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> None:
        """Delete a held shared proposal. Nothing of it is kept.

        Raises:
            MemoryProposalNotFoundError: the workspace has no shared proposal waiting for review by that id.
        """
        await self._managers_or_fail().require_manager(user, workspace_id)
        async with self._uow:
            if not await self._repos.proposals.remove_held(workspace_id, proposal_id, scope="workspace"):
                raise MemoryProposalNotFoundError
        logger.info("Memory proposal %s of workspace %s was discarded by %s", proposal_id, workspace_id, user.id)

    # -- What Otari keeps for a memory backend it does not run ---------------

    async def require_manager(self, user: User, workspace_id: uuid.UUID) -> uuid.UUID:
        """The workspace's organization, unless ``user`` does not manage the workspace."""
        return await self._managers_or_fail().require_manager(user, workspace_id)

    async def guardrail_verdict(
        self, organization_id: uuid.UUID, workspace_id: uuid.UUID, text: str
    ) -> GuardrailVerdict:
        """What the organization's mandated guardrails say of ``text``, before another memory service keeps it.

        The mandates the consolidator runs over a proposal of Otari's own memory, run at once. What flagged it is
        logged by profile, never with the text.
        """
        if self._guardrails is None:
            return "passed"
        try:
            mandated = await self._guardrails.mandated(organization_id, workspace_id)
            if mandated is None:
                return "passed"
            outcome = await mandated.check(text)
        except GuardrailsUnavailableError:
            logger.warning("A memory write of workspace %s could not be checked by its guardrails", workspace_id)
            return "unavailable"
        if outcome.monitored:
            logger.info(
                "A memory write of workspace %s was flagged by monitored guardrails %s",
                workspace_id,
                ", ".join(outcome.monitored),
            )
        if outcome.blocked:
            logger.info(
                "A memory write of workspace %s was refused by guardrails %s", workspace_id, ", ".join(outcome.blocked)
            )
            return "blocked"
        return "passed"

    async def forgotten_matches(
        self,
        workspace_id: uuid.UUID,
        *,
        scope: MemoryScope,
        owner_user_id: uuid.UUID | None,
        text: str,
        api_key_id: str | None,
    ) -> list[uuid.UUID]:
        """The live tombstones ``text`` is the forgotten fact of: the same text, or as alike as the scope's floor.

        ``text`` is embedded only where a tombstone of the deployment's embedding model is there to compare with.

        Raises:
            MemoryModelUnavailableError: such a tombstone is there, and ``text`` could not be embedded.
        """
        async with self._uow:
            marks = await self._store.forgotten_marks(
                workspace_id,
                scope=scope,
                owner_user_id=owner_user_id,
                text=text,
                embedding_model=self._models.embedding_model,
                now=self._now(),
            )
        if not marks.embedded:
            return marks.same_text
        [vector] = await self._embed([text], workspace_id, api_key_id)
        return [*marks.same_text, *_forgotten(vector, marks.embedded, self._forgotten_floor(scope))]

    async def mark_forgotten(
        self, caller: MemoryCaller, *, scope: MemoryScope, texts: Sequence[str], tombstone_days: int
    ) -> list[uuid.UUID]:
        """Leave a tombstone for each text of an item another memory service is about to forget; their ids.

        Each keeps a keyed hash of its text, and its embedding where the deployment embeds and the model answers.
        It lasts ``tombstone_days``.

        Raises:
            MemorySealingUnavailableError: no data key could be had, so nothing was kept.
        """
        embeddings: list[list[float]] | None = None
        if self._models.embedding_model is not None:
            try:
                embeddings = await self._embed(list(texts), caller.workspace_id, caller.api_key_id)
            except MemoryModelUnavailableError:
                logger.warning("A forgotten item of workspace %s is remembered by its text alone", caller.workspace_id)
        now = self._now()
        async with self._uow:
            return await self._store.write_text_tombstones(
                caller.workspace_id,
                scope=scope,
                owner_user_id=caller.member_id if scope == "member" else None,
                texts=texts,
                embeddings=embeddings,
                embedding_model=self._models.embedding_model,
                at=now,
                expires_at=now + timedelta(days=tombstone_days),
            )

    async def lift_tombstones(self, workspace_id: uuid.UUID, tombstone_ids: Sequence[uuid.UUID]) -> None:
        """Delete these tombstones: what they kept out is let back in, or what they marked was never forgotten."""
        if not tombstone_ids:
            return
        async with self._uow:
            await self._repos.tombstones.lift(workspace_id, tombstone_ids)

    async def hold(
        self,
        caller: MemoryCaller,
        *,
        text: str,
        kind: MemoryKind,
        external: bool,
        observed_at: datetime,
        reason: MemoryReviewReason,
    ) -> uuid.UUID:
        """Keep a shared write to another memory service for an admin, sealed; its id. It shows in the review queue.

        Raises:
            MemorySealingUnavailableError: no data key could be had, so nothing was kept.
        """
        async with self._uow:
            proposal_id = await self._store.write_proposal(
                ProposalDraft(
                    workspace_id=caller.workspace_id,
                    scope="workspace",
                    owner_user_id=None,
                    kind=kind,
                    trust="external" if external else "agent",
                    text=text,
                    provenance=Provenance(
                        author_user_id=caller.member_id,
                        api_key_id=caller.api_key_id,
                        session_id=caller.session_id,
                        model=caller.model,
                    ),
                    observed_at=observed_at,
                )
            )
            await self._repos.proposals.hold_for_review(caller.workspace_id, proposal_id, reason)
        logger.info("A memory write of workspace %s is held for an admin (%s)", caller.workspace_id, reason)
        return proposal_id

    async def held_write(self, user: User, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> OpenedProposal:
        """A held shared proposal an admin is approving, to hand to another memory service.

        Raises:
            MemoryProposalNotFoundError: the workspace has no shared proposal waiting for review by that id.
            MemoryApprovalRefusedError: the text carries a credential or personal data.
        """
        await self.require_manager(user, workspace_id)
        async with self._uow:
            proposal = await self._store.held_proposal(workspace_id, proposal_id)
        if proposal is None:
            raise MemoryProposalNotFoundError
        finding = screen(proposal.text)
        if finding is not None:
            raise MemoryApprovalRefusedError(finding)
        return proposal

    async def hold_again(self, workspace_id: uuid.UUID, proposal_id: uuid.UUID, reason: MemoryReviewReason) -> None:
        """Leave a held proposal waiting for an admin, for ``reason`` now."""
        async with self._uow:
            await self._repos.proposals.hold_for_review(workspace_id, proposal_id, reason)

    async def settle_held(
        self, user: User, workspace_id: uuid.UUID, proposal_id: uuid.UUID, *, lift: Sequence[uuid.UUID] = ()
    ) -> None:
        """Delete a held proposal another memory service now keeps, and lift the tombstones its approval let past."""
        async with self._uow:
            await self._repos.proposals.remove(workspace_id, proposal_id)
            if lift:
                await self._repos.tombstones.lift(workspace_id, lift)
        logger.info(
            "Memory proposal %s of workspace %s was approved by %s and handed to its memory backend",
            proposal_id,
            workspace_id,
            user.id,
        )

    def _managers_or_fail(self) -> WorkspaceManagers:
        if self._managers is None:
            msg = "this memory service was built without workspace management checks"
            raise RuntimeError(msg)
        return self._managers

    async def _workspace_memory(self, workspace_id: uuid.UUID, organization_id: uuid.UUID) -> WorkspaceMemory:
        settings = await self._repos.settings.of_workspace(workspace_id)
        return WorkspaceMemory(
            workspace_id=workspace_id,
            organization_enabled=await self._repos.organizations.enabled(organization_id),
            enabled=settings is not None and settings.enabled,
            workspace_scope_enabled=settings is not None and settings.workspace_scope_enabled,
            write_policy=settings.write_policy if settings is not None else "review",
            offer_to_every_request=settings is not None and settings.offer_to_every_request,
            hide_external=settings is not None and settings.hide_external,
            retention_days=settings.retention_days if settings is not None else None,
            auto_recall=settings is not None and settings.auto_recall,
            recall_min_similarity=(
                settings.recall_min_similarity if settings is not None else DEFAULT_RECALL_MIN_SIMILARITY
            ),
            recall_max_entries=settings.recall_max_entries if settings is not None else DEFAULT_RECALL_MAX_ENTRIES,
            recall_rerank=settings is not None and settings.recall_rerank,
            recall_rerank_skip_similarity=settings.recall_rerank_skip_similarity if settings is not None else None,
            recall_min_relevance=(
                settings.recall_min_relevance if settings is not None else DEFAULT_RECALL_MIN_RELEVANCE
            ),
            experiment_holdout_percent=(
                settings.experiment_holdout_percent
                if settings is not None and settings.experiment_started_at and settings.experiment_ended_at is None
                else 0
            ),
            experiment_started_at=settings.experiment_started_at if settings is not None else None,
            experiment_ended_at=settings.experiment_ended_at if settings is not None else None,
            experiment_baseline_provider=settings.experiment_baseline_provider if settings is not None else None,
            experiment_challenger_provider=settings.experiment_challenger_provider if settings is not None else None,
            tombstone_days=settings.tombstone_days if settings is not None else DEFAULT_TOMBSTONE_DAYS,
            entries=await self._repos.entries.count_by_status(workspace_id),
            proposals_waiting=await self._repos.proposals.count_pending(workspace_id),
            proposals_held=await self._repos.proposals.count_held(workspace_id, scope="workspace"),
        )

    # -- Retention ----------------------------------------------------------

    async def workspaces_with_settings(self) -> list[uuid.UUID]:
        """Every workspace that has set its memory switches, on or off: what it stored is kept to its retention."""
        async with self._uow:
            return [settings.workspace_id for settings in await self._repos.settings.all()]

    async def sweep(self, workspace_id: uuid.UUID) -> Swept:
        """Delete what the workspace keeps past its retention, and the data keys that seal nothing any more.

        Entries and their versions go once nobody has used them for the workspace's retention days, retired
        entries at once, proposals once older than ``memory_proposal_max_age_hours``, read records after
        ``memory_read_retention_days`` and tombstones once they expire.
        """
        now = self._now()
        async with self._uow:
            settings = await self._repos.settings.of_workspace(workspace_id)
            days = settings.retention_days if settings is not None and settings.retention_days else None
            entries = await self._repos.entries.delete_expired(
                workspace_id, used_before=now - timedelta(days=days or self._config.memory_retention_days)
            )
            proposals = await self._repos.proposals.delete_older(
                workspace_id, created_before=now - timedelta(hours=self._config.memory_proposal_max_age_hours)
            )
            reads = await self._repos.reads.delete_older(
                workspace_id, read_before=now - timedelta(days=self._config.memory_read_retention_days)
            )
            await self._repos.provider_events.delete_older(
                workspace_id, created_before=now - timedelta(days=self._config.memory_read_retention_days)
            )
            tombstones = await self._repos.tombstones.delete_expired(workspace_id, now=now)
            in_use = await self._repos.entries.key_ids_in_use(workspace_id)
            in_use |= await self._repos.proposals.key_ids_in_use(workspace_id)
            in_use |= await self._repos.tombstones.key_ids_in_use(workspace_id)
            keys = await self._repos.keys.delete_unused(
                workspace_id,
                in_use=in_use,
                made_before=now - timedelta(days=self._config.memory_key_rotation_days),
            )
        return Swept(entries, proposals, reads, keys, tombstones)

    # -- The consolidator ---------------------------------------------------

    async def workspaces_with_memory(self) -> list[uuid.UUID]:
        """Every workspace that has memory on, and whose organization has it on too."""
        async with self._uow:
            workspaces = await self._repos.settings.enabled_workspaces()
            organizations = await self._repos.organizations.enabled_among({org for _, org in workspaces})
        return [workspace_id for workspace_id, organization_id in workspaces if organization_id in organizations]

    async def consolidate(self, workspace_id: uuid.UUID, *, limit: int) -> int:
        """Decide up to ``limit`` of the workspace's pending proposals; how many were decided.

        The guardrails the organization mandates for the workspace are read once, and run over each proposal
        before anything else is. A proposal whose model call fails, or that a mandate failing closed could not
        check, is left for a later pass, and after ``MAX_ATTEMPTS`` waits for an admin; a member's own is
        discarded instead. A proposal another replica decided first is skipped.
        """
        async with self._uow:
            switches = await self._switches_if_on(workspace_id)
            if switches is None:
                return 0
            proposals = await self._store.pending_proposals(workspace_id, limit=limit)
        if not proposals:
            return 0
        try:
            mandated = (
                await self._guardrails.mandated(switches.organization_id, workspace_id)
                if self._guardrails is not None
                else None
            )
        except GuardrailsUnavailableError:
            # Nothing is decided unchecked: each proposal waits for a later pass, as on a failed model call. One an
            # admin approved is not checked, so it goes on.
            for proposal in proposals:
                if proposal.trust != "reviewed":
                    await self._count_failed_pass(proposal, "guardrail_unavailable")
            proposals = [proposal for proposal in proposals if proposal.trust == "reviewed"]
            mandated = None
        decided = 0
        for proposal in proposals:
            try:
                decided += await self._consolidate_one(proposal, switches, mandated)
            except (MemoryModelUnavailableError, MemoryModelError):
                await self._count_failed_pass(proposal, "model")
            except GuardrailsUnavailableError:
                logger.warning(
                    "Memory proposal %s of workspace %s could not be checked by its mandated guardrails; "
                    "it waits for a later pass",
                    proposal.id,
                    proposal.workspace_id,
                )
                await self._count_failed_pass(proposal, "guardrail_unavailable")
        return decided

    async def _consolidate_one(
        self, proposal: OpenedProposal, switches: _Switches, mandated: MandatedGuardrails | None
    ) -> int:
        """Decide one proposal: keep it, apply it over an entry, or leave it for an admin.

        One an admin approved (``reviewed``) is held neither by the review policy nor by a mandate again; held over
        an entry the admin saw, it replaces that entry without the model being asked, while it is still active.
        A member's own proposal never waits for an admin, who may not read it: see :meth:`_hold`.

        A proposal alike to a forgotten entry's tombstone waits for an admin (``forgotten``), and approving it for
        that lifts the tombstone; one approved for another reason before the entry was forgotten waits again.
        Older evidence never replaces newer: an update by a proposal observed before its target waits for an admin
        (``older_than_target``), or, a member's own, leaves the newer entry as it is.
        """
        workspace_id = proposal.workspace_id
        approved = proposal.trust == "reviewed"
        if mandated is not None and not approved and not await self._passes_guardrails(proposal, mandated):
            async with self._uow:
                await self._hold(proposal, "guardrail")
            return 1
        held_by_policy = proposal.scope == "workspace" and switches.write_policy == "review" and not approved
        model = self._models.embedding_model or ""
        async with self._uow:
            tombstones = await self._store.live_tombstones(
                workspace_id,
                scope=proposal.scope,
                owner_user_id=proposal.owner_user_id,
                embedding_model=model,
                now=self._now(),
            )
        # Without a tombstone to compare with, a proposal the review policy holds is not embedded.
        if held_by_policy and not tombstones:
            async with self._uow:
                await self._hold(proposal, "policy")
            return 1
        try:
            [vector] = await self._embed([proposal.text], workspace_id, proposal.provenance.api_key_id)
        except MemoryModelUnavailableError:
            if not held_by_policy:
                raise
            # An admin reads it either way, and approving it checks the tombstones again, so it waits now.
            async with self._uow:
                await self._hold(proposal, "policy")
            return 1
        forgotten = _forgotten(vector, tombstones, self._forgotten_floor(proposal.scope))
        lifts = approved and proposal.review_reason == "forgotten"
        if (forgotten and not lifts) or held_by_policy:
            async with self._uow:
                await self._hold(proposal, "forgotten" if forgotten else "policy")
            return 1
        async with self._uow:
            candidates = await self._store.comparable(
                workspace_id, scope=proposal.scope, owner_user_id=proposal.owner_user_id, embedding_model=model
            )
        approved_over = (
            next((entry for entry in candidates if entry.id == proposal.review_entry_id), None) if approved else None
        )
        if approved_over is not None:
            action: DecisionAction = "update"
            target: OpenedEntry | None = approved_over
        else:
            nearest = sorted(
                (
                    (cosine(vector, entry.embedding), entry)
                    for entry in candidates
                    if entry.embedding is not None and cosine(vector, entry.embedding) >= COMPARE_FLOOR
                ),
                key=lambda pair: pair[0],
                reverse=True,
            )[:NEIGHBOURS]
            decision = await self._decide(proposal, nearest)
            action = decision.action
            target = nearest[decision.target][1] if decision.target is not None else None
            outranked = (
                action == "update" and target is not None and _TRUST_RANK[target.trust] > _TRUST_RANK[proposal.trust]
            )
            if action == "conflict" or outranked:
                if proposal.scope == "member":
                    # A member's own memory has no admin to settle it, and the member is its authority: their newer
                    # word replaces what it contradicts, where the model named an entry alike enough to replace.
                    # One resting on less trusted ground than the entry it would change is kept beside it instead.
                    alike = nearest[decision.target][0] if decision.target is not None else 0.0
                    replaces = action == "conflict" and target is not None and alike >= REPLACE_FLOOR
                    action, target = ("update", target) if replaces else ("add", None)
                elif approved and action == "conflict" and target is None:
                    # An admin vouched for it, and the model named nothing it would replace: it is kept beside.
                    action = "add"
                else:
                    async with self._uow:
                        await self._hold(
                            proposal,
                            "conflict" if action == "conflict" else "higher_trust",
                            entry_id=target.id if target is not None else None,
                        )
                    return 1
            older = target is not None and proposal.observed_at < target.observed_at
            if action == "update" and older and not approved:
                if proposal.scope == "workspace":
                    async with self._uow:
                        await self._hold(proposal, "older_than_target", entry_id=target.id if target else None)
                    return 1
                # A member's own: their newer word stands.
                action = "no_change"
        async with self._uow:
            # Removed first, in the block that applies it: a replica that finds it gone applies nothing.
            if not await self._repos.proposals.remove(workspace_id, proposal.id):
                return 0
            if lifts and forgotten:
                await self._repos.tombstones.lift(workspace_id, forgotten)
                logger.info(
                    "Memory proposal %s of workspace %s lifted %s tombstones, approved by an admin",
                    proposal.id,
                    workspace_id,
                    len(forgotten),
                )
            if action == "no_change" and target is not None:
                await self._repos.entries.touch(workspace_id, [target.id], self._now())
                await self._corroborate(workspace_id, target, proposal.provenance.author_user_id)
                return 1
            if action == "add":
                await self._make_room(workspace_id)
            await self._store.write_entry(
                EntryDraft(
                    workspace_id=workspace_id,
                    scope=proposal.scope,
                    owner_user_id=proposal.owner_user_id,
                    kind=proposal.kind,
                    trust=proposal.trust,
                    text=proposal.text,
                    embedding=vector,
                    embedding_model=model,
                    confidence=INITIAL_CONFIDENCE,
                    provenance=proposal.provenance,
                    observed_at=proposal.observed_at,
                    version=target.version + 1 if target is not None else 1,
                    supersedes_id=target.id if target is not None else None,
                )
            )
            if target is not None:
                await self._repos.entries.set_status(workspace_id, target.id, "superseded")
        return 1

    async def _corroborate(self, workspace_id: uuid.UUID, entry: OpenedEntry, member_id: uuid.UUID | None) -> None:
        """Count a member's proposal of what an entry already says as their confirmation of it, in the open block.

        Members are the unit, as for ``memory_confirm``: a member who already said something of the entry, a flag
        above all, keeps their word, and its author corroborating it counts for nothing. Its status is left as it
        is, since a confirmation never quarantines.
        """
        if member_id is None or member_id == entry.author_user_id:
            return
        if await self._repos.signals.of_member(workspace_id, entry.id, member_id) is not None:
            return
        await self._repos.signals.put(workspace_id, entry.id, member_id, signal="confirm", reason=None)
        confirmations, flags = await self._repos.signals.counts(workspace_id, entry.id)
        await self._repos.entries.set_signals(
            workspace_id,
            entry.id,
            confirmations=confirmations,
            flags=flags,
            confidence=confidence(confirmations, flags),
            status=None,
        )

    async def _passes_guardrails(self, proposal: OpenedProposal, mandated: MandatedGuardrails) -> bool:
        """Whether no ``block`` mandate flags the proposal.

        Run before it is embedded, so a refused text reaches no model. What flagged it is logged by profile,
        never with the text.
        """
        outcome = await mandated.check(proposal.text)
        if outcome.unchecked:
            logger.info(
                "Memory proposal %s of workspace %s went on unchecked by guardrails %s, which gave no verdict",
                proposal.id,
                proposal.workspace_id,
                ", ".join(outcome.unchecked),
            )
        if outcome.monitored:
            logger.info(
                "Memory proposal %s of workspace %s was flagged by monitored guardrails %s",
                proposal.id,
                proposal.workspace_id,
                ", ".join(outcome.monitored),
            )
        if outcome.blocked:
            logger.info(
                "Memory proposal %s of workspace %s was refused by guardrails %s",
                proposal.id,
                proposal.workspace_id,
                ", ".join(outcome.blocked),
            )
        return not outcome.blocked

    async def _decide(self, proposal: OpenedProposal, nearest: list[tuple[float, OpenedEntry]]) -> Decision:
        if not nearest:
            return Decision("add")
        if not self._models.can_decide:
            return Decision("no_change", 0) if nearest[0][0] >= SAME_FLOOR else Decision("add")
        try:
            decision, use = await self._models.decide(
                Note(proposal.text, proposal.observed_at.date()),
                [Note(entry.text, entry.observed_at.date()) for _, entry in nearest],
            )
        except MemoryModelError as exc:
            await self._meter_use(proposal.workspace_id, proposal.provenance.api_key_id, exc.use)
            raise
        await self._meter_use(proposal.workspace_id, proposal.provenance.api_key_id, use)
        guarded = guarded_decision(decision, [similarity for similarity, _ in nearest])
        if guarded != decision:
            logger.info(
                "Memory proposal %s of workspace %s is added: the model's %s named an entry too unlike it",
                proposal.id,
                proposal.workspace_id,
                decision.action,
            )
        return guarded

    async def _make_room(self, workspace_id: uuid.UUID) -> None:
        """Retire the least used entry while the workspace is at its cap."""
        if await self._repos.entries.count_active(workspace_id) < self._config.memory_max_entries_per_workspace:
            return
        oldest = await self._repos.entries.least_used(workspace_id)
        if oldest is not None:
            await self._repos.entries.set_status(workspace_id, oldest.id, "retired")
            logger.info("Memory of workspace %s is at its cap; retired its least used entry", workspace_id)

    async def _count_failed_pass(self, proposal: OpenedProposal, reason: MemoryReviewReason) -> None:
        """Count a pass that could not decide the proposal; at ``MAX_ATTEMPTS`` it waits for an admin for ``reason``."""
        async with self._uow:
            attempts = await self._repos.proposals.count_attempt(proposal.workspace_id, proposal.id)
            if attempts >= MAX_ATTEMPTS:
                await self._hold(proposal, reason)

    async def _hold(
        self, proposal: OpenedProposal, reason: MemoryReviewReason, *, entry_id: uuid.UUID | None = None
    ) -> None:
        """Leave a shared proposal for an admin, in the open block; a member's own is discarded instead.

        No admin reads a member's memory, so a member's proposal held for one would only wait to be swept: one a
        mandate refused, or that a model or mandate could not decide pass after pass, is deleted, and logged by id.
        """
        if proposal.scope == "member":
            await self._repos.proposals.remove(proposal.workspace_id, proposal.id)
            logger.info(
                "Memory proposal %s of workspace %s is a member's own, which no admin reviews; it was discarded (%s)",
                proposal.id,
                proposal.workspace_id,
                reason,
            )
            return
        await self._repos.proposals.hold_for_review(proposal.workspace_id, proposal.id, reason, entry_id=entry_id)

    # -- Shared steps -------------------------------------------------------

    async def _switches(self, workspace_id: uuid.UUID) -> _Switches:
        switches = await self._switches_if_on(workspace_id)
        if switches is None:
            raise MemoryOffError
        return switches

    async def _switches_if_on(self, workspace_id: uuid.UUID) -> _Switches | None:
        """The workspace's switches while it and its organization both have memory on; None otherwise."""
        settings = await self._settings_if_on(workspace_id)
        if settings is None:
            return None
        return _Switches(
            settings.workspace_scope_enabled,
            settings.hide_external,
            settings.write_policy,
            settings.organization_id,
            settings.tombstone_days,
        )

    async def _settings_if_on(self, workspace_id: uuid.UUID) -> MemoryWorkspaceSettings | None:
        """The workspace's settings while it and its organization both have memory on, in the open block."""
        settings = await self._repos.settings.of_workspace(workspace_id)
        if settings is None or not settings.enabled:
            return None
        if not await self._repos.organizations.enabled(settings.organization_id):
            return None
        return settings

    async def _visible_entry(self, caller: MemoryCaller, switches: _Switches, entry_id: uuid.UUID) -> OpenedEntry:
        entry = await self._store.entry(caller.workspace_id, entry_id)
        if entry is None or not _visible(caller, switches, entry):
            raise MemoryEntryNotFoundError
        return entry

    async def _signal(
        self, caller: MemoryCaller, entry_id: uuid.UUID, signal: Literal["confirm", "flag"], reason: str | None
    ) -> SignalReceipt:
        require_write(caller)
        async with self._uow:
            switches = await self._switches(caller.workspace_id)
            entry = await self._visible_entry(caller, switches, entry_id)
            # Recall no longer serves a superseded or retired version, and recomputing its status would.
            if entry.status not in _SIGNALLED_STATUSES:
                raise MemoryEntryNotCurrentError
            await self._repos.signals.put(caller.workspace_id, entry.id, caller.member_id, signal=signal, reason=reason)
            confirmations, flags = await self._repos.signals.counts(caller.workspace_id, entry.id)
            status: MemoryStatus = "quarantined" if flags >= QUARANTINE_FLAGS else "active"
            score = confidence(confirmations, flags)
            await self._repos.entries.set_signals(
                caller.workspace_id, entry.id, confirmations=confirmations, flags=flags, confidence=score, status=status
            )
        return SignalReceipt(entry.id, score, status)

    async def _record_read(self, caller: MemoryCaller, tool: str, entry_ids: list[uuid.UUID]) -> None:
        await self._repos.entries.touch(caller.workspace_id, entry_ids, self._now())
        await self._repos.reads.record(
            caller.workspace_id,
            reader_user_id=caller.member_id,
            api_key_id=caller.api_key_id,
            tool=tool,
            entry_ids=entry_ids,
        )

    def _forgotten_floor(self, scope: MemoryScope) -> float:
        """How alike a proposal of ``scope`` must be to a tombstone to be the forgotten fact coming back.

        A member's own is dropped with no admin to catch a mistake, so its floor is the stricter one, and never below
        the shared one.
        """
        shared = self._config.memory_forgotten_similarity
        return max(shared, self._config.memory_forgotten_member_similarity) if scope == "member" else shared

    async def _embed(
        self, texts: list[str], workspace_id: uuid.UUID, api_key_id: str | None, *, endpoint: str = EMBEDDING_ENDPOINT
    ) -> list[list[float]]:
        try:
            vectors, use = await self._models.embed(texts, endpoint=endpoint)
        except MemoryModelError as exc:
            await self._meter_use(workspace_id, api_key_id, exc.use)
            raise MemoryModelUnavailableError from None
        await self._meter_use(workspace_id, api_key_id, use)
        return vectors

    async def _meter_use(self, workspace_id: uuid.UUID, api_key_id: str | None, use: ModelUse | None) -> None:
        """Record one model call as the workspace's usage, in a step of its own that cannot fail the caller's."""
        if use is None:
            return
        try:
            async with self._uow.savepoint():
                await self._meter.record(workspace_id, api_key_id, use)
        except DATABASE_ERRORS as exc:
            logger.warning("A memory model call could not be recorded as usage: %s", describe_database_error(exc))


_DEFAULT_SWITCHES = SwitchChange(
    enabled=False,
    workspace_scope_enabled=False,
    write_policy="review",
    offer_to_every_request=False,
    hide_external=False,
    retention_days=None,
)


def _stored_switches(row: MemoryWorkspaceSettings) -> dict[str, object]:
    """A stored row's switches, as a :class:`SwitchChange` names them."""
    return {switch.name: getattr(row, switch.name) for switch in dataclasses.fields(SwitchChange)}


def guarded_decision(decision: Decision, alike: Sequence[float]) -> Decision:
    """``decision``, unless it replaces an entry with the proposal, or drops the proposal as one, too unlike it.

    ``alike`` is how alike the proposal is to each entry the model was shown, in order. A model, a small one
    most, takes two notes that share a name or a place for one; adding the proposal beside it costs a little
    room, while replacing or dropping what should have stayed apart loses it from recall.
    """
    if decision.action in ("update", "no_change") and decision.target is not None:
        if alike[decision.target] < REPLACE_FLOOR:
            return Decision("add")
    return decision


def _forgotten(vector: Sequence[float], tombstones: Sequence[OpenedTombstone], floor: float) -> list[uuid.UUID]:
    """The tombstones ``vector`` is at least ``floor`` alike to: the proposal is the forgotten fact coming back."""
    return [tombstone.id for tombstone in tombstones if cosine(vector, tombstone.embedding) >= floor]


def _score(ranked: RankedCandidate) -> float:
    """What a ranked entry is ordered and reported by: its fused score where the lexical lane ran, else similarity."""
    return ranked.score if ranked.score is not None else ranked.similarity


def require_write(caller: MemoryCaller) -> None:
    """Refuse a change to memory from a viewer, or through a key without memory:write."""
    if not caller.can_write:
        raise MemoryReadOnlyError
    if not caller.key_may_write:
        raise MemoryWriteScopeMissingError


def _visible(caller: MemoryCaller, switches: _Switches, entry: OpenedEntry) -> bool:
    """Whether the caller may recall the entry: their own, or a shared one while the workspace shares."""
    if entry.scope == "member":
        return entry.owner_user_id == caller.member_id
    if not switches.workspace_scope:
        return False
    return not (switches.hide_external and entry.trust == "external")
