"""What memory one request through the gateway gets: its tools, automatic recall, and its experiment arm."""

import asyncio
import dataclasses
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar, Protocol

from gateway.core.database import DATABASE_ERRORS, describe_database_error
from gateway.core.unit_of_work import UnitOfWork, create_unit_of_work
from gateway.exceptions import TenancyError
from gateway.exceptions.memory_exceptions import (
    BACKEND_UNAVAILABLE,
    MEMORY_OFF,
    NO_READ_SCOPE,
    NOT_A_MEMBER,
    MemoryToolsRefusedError,
    MemoryUnavailableError,
)
from gateway.log_config import logger
from gateway.models.api_keys import APIKey
from gateway.services.memory._access import MemoryAccess
from gateway.services.memory._experiment import (
    ActivityEvent,
    ActivityOperation,
    ActivityWriteState,
    ExperimentArm,
)
from gateway.services.memory._service import MemoryCaller
from gateway.services.memory._tool_backend import MemoryToolBackend, RunMemoryTool
from gateway.services.memory._tools import MemoryTools, ToolOutcome
from gateway.types.key_scope import KeyScope

# The tools whose calls an experiment counts, and what each is.
_TOOL_OPERATIONS: dict[str, ActivityOperation] = {"memory_search": "search", "memory_propose": "add"}
_WRITE_STATES: frozenset[str] = frozenset({"accepted", "pending", "held"})


class CallerLookup(Protocol):
    """The member a key speaks for, in the key's own workspace; None for a key that names no active member."""

    async def __call__(self, api_key: APIKey, *, session_id: str | None, model: str | None) -> MemoryCaller | None:
        """Resolve the caller on the request's own reads."""
        ...


@dataclass(frozen=True)
class AdmittedMemory:
    """What memory one request through the gateway gets.

    ``tools`` are memory's tools for its loop, ``recall`` what memory holds on its newest turn, given that turn
    and the user's turns before it (the text to add, and how many entries), and ``arm`` the experiment arm of
    its session.
    """

    tools: MemoryToolBackend | None
    recall: Callable[[str, str | None], Awaitable[tuple[str | None, int]]] | None
    arm: ExperimentArm | None


def _since(started: float) -> int:
    return max(0, round((time.monotonic() - started) * 1000))


def _tool_event(operation: ActivityOperation, outcome: ToolOutcome, latency_ms: int) -> ActivityEvent:
    """What a search or write answered: how many results, or what became of the write."""
    data = outcome.data if isinstance(outcome.data, dict) else {}
    if operation == "search":
        found = data.get("results")
        return ActivityEvent("search", "ok", latency_ms, results=len(found) if isinstance(found, list) else 0)
    state = data.get("state")
    write: ActivityWriteState = state if state in _WRITE_STATES else "accepted"
    return ActivityEvent("add", "ok", latency_ms, write_state=write)


class MemoryToolAdmission:
    """Decides whether a request through the gateway gets memory's tools, and builds them for its caller.

    A request asks for them by declaring ``{"type": "otari_memory"}`` or sending ``Otari-Memory: on``, and
    gets them unasked where its workspace offers memory to every request, unless it sends ``Otari-Memory: off``.
    Asking where memory cannot be had is refused; not asking never is.

    ``build_access`` builds Otari's side of memory on a Unit of Work, over the backend the workspace's memory is
    kept in, and ``caller_for`` resolves a key's caller.

    A session in an experiment arm has what its provider answers recorded for the report: recalls, searches and
    writes with their outcome and latency, and a call that failed or ran out of time as a fallback. A session in
    the challenger arm is served from the challenger by the same ``MemoryAccess``, its caller naming the provider.
    """

    # Longest automatic recall may hold a request up, embedding included.
    RECALL_BUDGET_S: ClassVar[float] = 3.0

    def __init__(self, build_access: Callable[[UnitOfWork], MemoryAccess], caller_for: CallerLookup) -> None:
        self._build_access = build_access
        self._caller_for = caller_for

    async def admit(
        self,
        api_key: APIKey | None,
        *,
        asked: bool,
        declined: bool,
        session_label: str | None = None,
        model: str | None = None,
    ) -> AdmittedMemory | None:
        """What memory this request gets, or None when it gets none.

        ``session_label`` is the trace id of the request's session: its experiment arm, and the session its
        proposals name. A session in the experiment's control arm gets no memory, even where it asked.

        Raises:
            MemoryToolsRefusedError: the request asked for memory's tools and its caller cannot have them.
        """
        if declined:
            return None
        caller = await self._caller_for(api_key, session_id=session_label, model=model) if api_key else None
        if caller is None:
            if asked:
                raise MemoryToolsRefusedError(NOT_A_MEMBER)
            return None
        if api_key is not None and KeyScope.MEMORY_READ not in api_key.scopes:
            # A key without memory:read gets neither memory's tools nor what automatic recall would add.
            if asked:
                raise MemoryToolsRefusedError(NO_READ_SCOPE)
            return None
        async with create_unit_of_work() as uow:
            offer = await self._build_access(uow).offer(caller, session_label)
        if not offer.on:
            if asked:
                raise MemoryToolsRefusedError(MEMORY_OFF)
            return None
        if offer.arm == "control":
            return AdmittedMemory(tools=None, recall=None, arm="control")
        if offer.provider is not None:
            caller = dataclasses.replace(caller, provider=offer.provider)
        arm, provider = offer.arm, offer.provider_label
        tools = MemoryToolBackend(caller, self._measured_run(arm, provider)) if asked or offer.every_request else None
        recall = partial(self._recall, caller, arm=arm, provider=provider) if offer.auto_recall else None
        if tools is None and recall is None and arm is None:
            return None
        return AdmittedMemory(tools=tools, recall=recall, arm=arm)

    def _measured_run(self, arm: ExperimentArm | None, provider: str) -> RunMemoryTool:
        """Memory's tool calls, with each search and write of a session in an arm recorded for the report."""

        async def measured(caller: MemoryCaller, name: str, arguments: dict[str, Any]) -> ToolOutcome | None:
            operation = _TOOL_OPERATIONS.get(name)
            started = time.monotonic()
            outcome = await self._run(caller, name, arguments)
            if arm is None or operation is None or outcome is None:
                return outcome
            # A backend that did not answer reaches an agent as this message: that is a fallback.
            failed = outcome.error == BACKEND_UNAVAILABLE
            if outcome.error is None or failed:
                event = (
                    ActivityEvent(operation, "error", _since(started))
                    if failed
                    else _tool_event(operation, outcome, _since(started))
                )
                await self._record(caller, arm, provider, event)
            return outcome

        return measured

    async def _run(self, caller: MemoryCaller, name: str, arguments: dict[str, Any]) -> ToolOutcome | None:
        # A Unit of Work per call: the request's own session is released before the provider is called.
        async with create_unit_of_work() as uow:
            return await MemoryTools(self._build_access(uow)).call(caller, name, arguments)

    async def _recall(
        self,
        caller: MemoryCaller,
        query: str,
        context: str | None,
        *,
        arm: ExperimentArm | None = None,
        provider: str = "",
    ) -> tuple[str | None, int]:
        # Best effort: a request is served without what memory holds rather than failed or held up for it.
        started = time.monotonic()
        failure: ActivityEvent | None = None
        try:
            async with asyncio.timeout(self.RECALL_BUDGET_S), create_unit_of_work() as uow:
                text, count = await MemoryTools(self._build_access(uow)).recall_for_turn(caller, query, context)
        except TimeoutError:
            logger.warning("Automatic recall took longer than %ss; the request goes without it", self.RECALL_BUDGET_S)
            failure = ActivityEvent("recall", "timeout", _since(started))
        except MemoryUnavailableError:
            logger.warning("Automatic recall's memory backend did not answer; the request goes without it")
            failure = ActivityEvent("recall", "error", _since(started))
        except TenancyError as exc:
            logger.info("Automatic recall found nothing to hand over: %s", exc.message)
            failure = ActivityEvent("recall", "error", _since(started))
        except DATABASE_ERRORS as exc:
            logger.warning("Automatic recall failed on the database: %s", describe_database_error(exc))
            failure = ActivityEvent("recall", "error", _since(started))
        if failure is not None:
            await self._record(caller, arm, provider, failure)
            return None, 0
        await self._record(caller, arm, provider, ActivityEvent("recall", "ok", _since(started), results=count))
        return text, count

    async def _record(
        self, caller: MemoryCaller, arm: ExperimentArm | None, provider: str, event: ActivityEvent
    ) -> None:
        """Keep an event for the experiment report; it never fails the request it measures."""
        if arm is None:
            return
        try:
            async with create_unit_of_work() as uow:
                await self._build_access(uow).record_activity(caller, arm, provider, event)
        except DATABASE_ERRORS as exc:
            logger.warning("A memory experiment event was not kept: %s", describe_database_error(exc))
