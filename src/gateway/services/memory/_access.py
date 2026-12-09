"""Otari's side of every memory call, whichever backend keeps the memory.

Who is asking comes from the caller's API key, and what the workspace allows from
its switches, both read here before a call reaches a backend. A write is checked
here too: the caller may write, it is short enough, and it carries no credential
or personal data. Then the call goes to the backend :class:`MemoryBackendResolver`
answers for the workspace, through :class:`MemoryBackend` alone.

For a backend Otari does not run, Otari also does what its own consolidator does
for its own memory: it runs the organization's mandated guardrails over a write,
holds a shared write for an admin where the guardrails refuse it or the workspace
reviews writes and the backend cannot, and keeps tombstones, so what a member
forgot does not come back. A held write waits in the workspace's review queue
beside Otari's own, and approving one hands it to the backend.

What stays with Otari's own memory, behind the port: its consolidator, its
review holds and its tombstones; the read records the savings experiment
counts; and the metering of its own model calls.
"""

import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime

from gateway.exceptions import TenancyError
from gateway.exceptions.memory_exceptions import (
    MemoryBudgetExceededError,
    MemoryEntryNotFoundError,
    MemoryForgottenError,
    MemoryGuardrailRefusedError,
    MemoryModelUnavailableError,
    MemoryNotSupportedError,
    MemoryUnavailableError,
    WorkspaceScopeOffError,
)
from gateway.log_config import logger
from gateway.models.memory import MemoryKind, MemoryReviewReason, MemoryScope
from gateway.models.tenancy import User
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackend,
    MemoryBackendError,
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
from gateway.ports.memory_backend_resolver_port import MemoryBackendChooser, MemoryBackendResolver
from gateway.services.memory._experiment import ActivityEvent, ExperimentArm
from gateway.services.memory._provider_usage import MemoryBudgetExceededError as OverBudget
from gateway.services.memory._service import MemoryCaller, MemoryInForce, MemoryOffer, MemoryService, require_write


class MemoryRefusal(MemoryBackendError):
    """Otari's own memory refused or failed, in words written for the agent: ``refusal`` carries them.

    Its backend raises this for what the port has no error of its own for, so the agent reads the same answer
    whichever way it reached memory. Another backend's failure says only that memory is unavailable.
    """

    def __init__(self, refusal: TenancyError) -> None:
        super().__init__(refusal.message)
        self.refusal = refusal


class MemoryAccess:
    """Runs one caller's memory calls on the workspace's backend, after everything Otari decides itself.

    ``service`` reads the workspace's switches and checks what is written; ``backends`` answers which backend
    keeps the workspace's memory; ``key_exempt`` says whether a key is exempt from budgets now, for an approval,
    which runs on no key of its own.
    """

    def __init__(
        self,
        service: MemoryService,
        backends: MemoryBackendResolver,
        *,
        key_exempt: Callable[[str], Awaitable[bool]],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._service = service
        self._backends = backends
        self._key_exempt = key_exempt
        self._now = now

    async def offer(self, caller: MemoryCaller, session_label: str | None = None) -> MemoryOffer:
        """What memory the caller's request gets, by its workspace's switches and its session's experiment arm."""
        return await self._service.offer(caller, session_label)

    async def record_activity(
        self, caller: MemoryCaller, arm: ExperimentArm, provider: str, event: ActivityEvent
    ) -> None:
        """Keep one call a session in an experiment arm had answered, for the experiment's report."""
        await self._service.record_activity(caller, arm, provider, event)

    async def recall(self, caller: MemoryCaller, turn: str, context: str | None = None) -> list[MemoryItem]:
        """What the caller's workspace holds on a request's newest turn, best first, at most its recall limit.

        ``context`` is the user's turns before it, as one text.

        Raises:
            TenancyError: memory is off, or the backend could not answer.
        """
        in_force = await self._service.in_force(caller.workspace_id)
        ctx, backend = await self._open(caller, in_force)
        earlier = (context,) if context else ()
        return await _answered(backend.recall(ctx, turn, earlier, limit=in_force.recall_max_entries))

    async def search(
        self,
        caller: MemoryCaller,
        query: str,
        *,
        limit: int,
        kinds: Collection[MemoryKind] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[MemoryItem]:
        """The items the caller may recall that best match ``query``, narrowed by kind and when recorded.

        Raises:
            TenancyError: memory is off, the backend cannot filter, or it could not answer.
        """
        in_force = await self._service.in_force(caller.workspace_id)
        ctx, backend = await self._open(caller, in_force)
        filters = None
        if kinds is not None or since is not None or until is not None:
            _require(backend, MemoryCapability.SEARCH_FILTERS)
            filters = SearchFilters(frozenset(kinds) if kinds is not None else None, since, until)
        return await _answered(backend.search(ctx, query, limit=limit, filters=filters))

    async def get(self, caller: MemoryCaller, item_id: str) -> MemoryItemWithHistory:
        """One item the caller may recall, with the versions it replaced where the backend keeps them.

        Raises:
            TenancyError: memory is off, no such item, or the backend could not answer.
        """
        in_force = await self._service.in_force(caller.workspace_id)
        ctx, backend = await self._open(caller, in_force)
        return await _answered(backend.get(ctx, item_id))

    async def add(
        self, caller: MemoryCaller, *, text: str, kind: MemoryKind, scope: MemoryScope, external: bool
    ) -> WriteReceipt:
        """Offer the workspace's backend one item, checked and screened first.

        Raises:
            TenancyError: the caller may not write, the text is refused, the scope is off or not kept, or the
                backend could not answer.
        """
        text = self._service.admit_write(caller, text)
        in_force = await self._service.in_force(caller.workspace_id)
        if scope == "workspace" and not in_force.workspace_scope:
            raise WorkspaceScopeOffError
        ctx, backend = await self._open(caller, in_force)
        if scope == "member":
            _require(backend, MemoryCapability.MEMBER_SCOPE)
        write = MemoryWrite(text=text, kind=kind, scope=scope, external=external, observed_at=self._now())
        if not _is_otari(backend):
            reason = await self._held_for(caller, in_force, backend, write)
            if reason is not None:
                held = await self._service.hold(
                    caller, text=text, kind=kind, external=external, observed_at=write.observed_at, reason=reason
                )
                return WriteReceipt(state="held", id=str(held))
        return await _answered(backend.add(ctx, write))

    async def confirm(self, caller: MemoryCaller, item_id: str) -> FeedbackReceipt | None:
        """Say an item held up in use.

        Raises:
            TenancyError: the caller may not write, memory is off, no such item, or the backend refused.
        """
        require_write(caller)
        in_force = await self._service.in_force(caller.workspace_id)
        ctx, backend = await self._open(caller, in_force)
        _require(backend, MemoryCapability.FEEDBACK)
        return await _answered(backend.confirm(ctx, item_id))

    async def flag(self, caller: MemoryCaller, item_id: str, reason: MemoryFlagReason) -> FeedbackReceipt | None:
        """Say an item is wrong, stale, a duplicate or unsafe.

        Raises:
            TenancyError: the caller may not write, memory is off, no such item, or the backend refused.
        """
        require_write(caller)
        in_force = await self._service.in_force(caller.workspace_id)
        ctx, backend = await self._open(caller, in_force)
        _require(backend, MemoryCapability.FEEDBACK)
        return await _answered(backend.flag(ctx, item_id, reason))

    async def forget(self, caller: MemoryCaller, item_id: str) -> int:
        """Delete an item and every version it replaced; how many versions went.

        Raises:
            TenancyError: the caller may not write, memory is off, no such item, or the backend refused.
        """
        require_write(caller)
        in_force = await self._service.in_force(caller.workspace_id)
        ctx, backend = await self._open(caller, in_force)
        if _is_otari(backend):
            return await _answered(backend.forget(ctx, item_id))
        # Read first: what is forgotten is remembered by its text, and the backend keeps it no longer once asked.
        found = await _answered(backend.get(ctx, item_id))
        texts = list(dict.fromkeys(item.text for item in (found.item, *found.versions)))
        marks = await self._service.mark_forgotten(
            caller, scope=found.item.scope, texts=texts, tombstone_days=in_force.tombstone_days
        )
        try:
            return await _answered(backend.forget(ctx, item_id))
        except TenancyError:
            await self._service.lift_tombstones(caller.workspace_id, marks)
            raise

    async def approve(self, user: User, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> None:
        """Vouch for a held shared write: Otari's own memory decides it as reviewed, and another backend keeps it.

        Handed to another backend, it is checked against the workspace's tombstones once more: one approved for
        another reason that is a forgotten fact waits again, for that; one held for that lifts what it matched.

        Raises:
            TenancyError: the user does not manage the workspace, it has no such held proposal, its text carries
                what memory never keeps, or the backend could not answer.
        """
        organization_id = await self._service.require_manager(user, workspace_id)
        backend = await _answered(
            self._backends.backend_for(MemoryContext(organization_id, workspace_id, member_id=None))
        )
        if _is_otari(backend):
            await self._service.approve(user, workspace_id, proposal_id)
            return
        held = await self._service.held_write(user, workspace_id, proposal_id)
        matched = await self._service.forgotten_matches(
            workspace_id, scope="workspace", owner_user_id=None, text=held.text, api_key_id=held.provenance.api_key_id
        )
        if matched and held.review_reason != "forgotten":
            await self._service.hold_again(workspace_id, proposal_id, "forgotten")
            return
        api_key_id = held.provenance.api_key_id
        ctx = MemoryContext(
            organization_id=organization_id,
            workspace_id=workspace_id,
            member_id=held.provenance.author_user_id or user.id,
            api_key_id=api_key_id,
            session_id=held.provenance.session_id,
            model=held.provenance.model,
            can_write=True,
            # The write is charged to the key that proposed it, so that key's exemption, as it stands now, holds.
            budget_exempt=api_key_id is not None and await self._key_exempt(api_key_id),
        )
        write = MemoryWrite(
            text=held.text,
            kind=held.kind,
            scope="workspace",
            external=held.trust == "external",
            observed_at=held.observed_at,
            # Two admins approving one proposal at once reach the backend as one write.
            idempotency_key=str(uuid.uuid5(_APPROVAL_KEYS, str(proposal_id))),
        )
        await _answered(backend.add(ctx, write))
        await self._service.settle_held(user, workspace_id, proposal_id, lift=matched)

    async def _held_for(
        self, caller: MemoryCaller, in_force: MemoryInForce, backend: MemoryBackend, write: MemoryWrite
    ) -> MemoryReviewReason | None:
        """Why Otari holds a write to another backend for an admin, or None to hand it over now.

        As Otari's consolidator decides a proposal of its own memory: the mandated guardrails first, so a refused
        text reaches no model; then the workspace's tombstones; then the review policy, where the backend cannot
        hold a write itself. A member's own write, which no admin reads, is refused instead of held.

        Raises:
            TenancyError: a member's own write the guardrails or a tombstone refuse, or that cannot be checked.
        """
        shared = write.scope == "workspace"
        verdict = await self._service.guardrail_verdict(in_force.organization_id, caller.workspace_id, write.text)
        if verdict == "blocked":
            if not shared:
                raise MemoryGuardrailRefusedError
            return "guardrail"
        if verdict == "unavailable":
            if not shared:
                raise MemoryUnavailableError
            return "guardrail_unavailable"
        try:
            forgotten = await self._service.forgotten_matches(
                caller.workspace_id,
                scope=write.scope,
                owner_user_id=None if shared else caller.member_id,
                text=write.text,
                api_key_id=caller.api_key_id,
            )
        except MemoryModelUnavailableError:
            if not shared:
                raise
            return "model"
        if forgotten:
            if not shared:
                raise MemoryForgottenError
            return "forgotten"
        if shared and in_force.write_policy == "review" and MemoryCapability.REVIEW not in backend.capabilities:
            return "policy"
        return None

    def _backend_of(self, caller: MemoryCaller, ctx: MemoryContext) -> Awaitable[MemoryBackend]:
        """The backend the call goes to: the workspace's own, or the provider an experiment serves the session from.

        The override is resolved by the chooser, which holds it to what the workspace could choose, and the call
        then runs through everything below as any call to that backend does: the guardrails, the review holds and
        the tombstones Otari keeps for a backend that is not its own.
        """
        if caller.provider is None:
            return self._backends.backend_for(ctx)
        choose = getattr(self._backends, "backend_for_provider", None)
        if choose is None:
            return _failed("this deployment connects no other memory provider")
        chooser: MemoryBackendChooser = self._backends  # type: ignore[assignment]
        return chooser.backend_for_provider(ctx, caller.provider.provider_id)

    async def _open(self, caller: MemoryCaller, in_force: MemoryInForce) -> tuple[MemoryContext, MemoryBackend]:
        """The call's context, as Otari authorized it, and the backend the workspace's memory is kept in."""
        ctx = MemoryContext(
            organization_id=in_force.organization_id,
            workspace_id=caller.workspace_id,
            member_id=caller.member_id,
            api_key_id=caller.api_key_id,
            session_id=caller.session_id,
            model=caller.model,
            can_write=caller.can_write and caller.key_may_write,
            manages_workspace=caller.is_manager,
            shares=in_force.workspace_scope,
            budget_exempt=caller.budget_exempt,
        )
        return ctx, await _answered(self._backend_of(caller, ctx))


async def _answered[T](call: Awaitable[T]) -> T:
    """``call``'s answer, with a backend's failure turned into the refusal an agent reads."""
    try:
        return await call
    except MemoryBackendError as exc:
        raise _refusal(exc) from exc


async def _failed(reason: str) -> MemoryBackend:
    raise MemoryBackendError(reason)


def _refusal(exc: MemoryBackendError) -> TenancyError:
    if isinstance(exc, MemoryRefusal):
        return exc.refusal
    if isinstance(exc, MemoryItemNotFoundError):
        return MemoryEntryNotFoundError()
    if isinstance(exc, MemoryCapabilityError):
        return MemoryNotSupportedError(exc.capability.value)
    if isinstance(exc, OverBudget):
        return MemoryBudgetExceededError()
    logger.warning("The memory backend could not answer: %s", type(exc).__name__)
    return MemoryUnavailableError()


def _require(backend: MemoryBackend, capability: MemoryCapability) -> None:
    if capability not in backend.capabilities:
        raise MemoryNotSupportedError(capability.value)


# The namespace an approval's idempotency key is made in, from the held proposal's id.
_APPROVAL_KEYS = uuid.UUID("6f1c2b0e-8a4d-5e3f-9b7a-2c4d6e8f0a1b")


def _is_otari(backend: MemoryBackend) -> bool:
    """Whether ``backend`` is Otari's own memory, whose consolidator runs the guardrails, holds and tombstones."""
    return backend.name == MemoryService.BACKEND_NAME
