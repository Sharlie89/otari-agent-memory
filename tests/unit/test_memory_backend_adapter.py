"""Otari's own memory behind the MemoryBackend port: how ids, items, receipts and errors cross it."""

import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast

import pytest
from sqlalchemy.exc import OperationalError

from gateway.adapters.memory_backend_adapter import BuiltinMemoryBackendResolver, OtariMemoryBackend
from gateway.exceptions.memory_exceptions import (
    MODEL_UNAVAILABLE,
    MemoryEntryNotFoundError,
    MemoryModelUnavailableError,
    NotYoursToForgetError,
)
from gateway.ports.memory_backend_port import (
    FeedbackReceipt,
    MemoryBackendError,
    MemoryCapability,
    MemoryContext,
    MemoryItemNotFoundError,
    MemoryWrite,
    SearchFilters,
    WriteReceipt,
)
from gateway.services.memory import (
    EntryWithHistory,
    MemoryCaller,
    MemoryRefusal,
    MemoryService,
    OpenedEntry,
    Recalled,
    SignalReceipt,
    Swept,
)

pytestmark = pytest.mark.asyncio

WORKSPACE = uuid.uuid4()
MEMBER = uuid.uuid4()
RECORDED = datetime(2026, 11, 20, 23, 30, tzinfo=UTC)
# Late in the evening west of UTC is the next day in UTC: the item's date is the UTC one.
OBSERVED = datetime(2026, 11, 19, 22, 0, tzinfo=timezone(timedelta(hours=-5)))
CTX = MemoryContext(
    organization_id=uuid.uuid4(),
    workspace_id=WORKSPACE,
    member_id=MEMBER,
    api_key_id="key-1",
    session_id="session-1",
    model="openai:gpt",
    can_write=True,
    manages_workspace=True,
)


def _entry(text: str = "deploy with make", *, version: int = 2) -> OpenedEntry:
    return OpenedEntry(
        id=uuid.uuid4(),
        status="active",
        key_id=uuid.uuid4(),
        scope="workspace",
        owner_user_id=None,
        author_user_id=MEMBER,
        kind="procedure",
        trust="reviewed",
        version=version,
        text=text,
        embedding=None,
        embedding_model=None,
        confidence=0.7,
        confirmations=2,
        flags=0,
        supersedes_id=None,
        created_at=RECORDED,
        observed_at=OBSERVED,
    )


class _Service:
    """The memory service's calls the adapter makes, answering what each test sets and keeping what it was asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, MemoryCaller | uuid.UUID, dict[str, Any]]] = []
        self.answer: Any = None
        self.raises: BaseException | None = None

    async def _called(self, name: str, caller: MemoryCaller | uuid.UUID, **arguments: Any) -> Any:
        self.calls.append((name, caller, arguments))
        if self.raises is not None:
            raise self.raises
        return self.answer

    async def recall(self, caller: MemoryCaller, query: str, *, context: str | None = None) -> Any:
        return await self._called("recall", caller, query=query, context=context)

    async def search(
        self,
        caller: MemoryCaller,
        query: str,
        *,
        limit: int,
        kinds: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> Any:
        return await self._called("search", caller, query=query, limit=limit, kinds=kinds, since=since, until=until)

    async def get(self, caller: MemoryCaller, entry_id: uuid.UUID) -> Any:
        return await self._called("get", caller, entry_id=entry_id)

    async def propose(self, caller: MemoryCaller, **arguments: Any) -> Any:
        return await self._called("propose", caller, **arguments)

    async def confirm(self, caller: MemoryCaller, entry_id: uuid.UUID) -> Any:
        return await self._called("confirm", caller, entry_id=entry_id)

    async def flag(self, caller: MemoryCaller, entry_id: uuid.UUID, reason: str) -> Any:
        return await self._called("flag", caller, entry_id=entry_id, reason=reason)

    async def forget(self, caller: MemoryCaller, entry_id: uuid.UUID) -> Any:
        return await self._called("forget", caller, entry_id=entry_id)

    async def erase_workspace(self, workspace_id: uuid.UUID) -> Any:
        return await self._called("erase_workspace", workspace_id)


def _backend() -> tuple[OtariMemoryBackend, _Service]:
    service = _Service()
    return OtariMemoryBackend(cast(MemoryService, service)), service


async def test_it_names_itself_and_declares_everything_otaris_memory_does() -> None:
    backend, _ = _backend()

    assert backend.name == "otari"
    assert backend.capabilities == frozenset(MemoryCapability)


async def test_the_caller_is_the_one_otari_authorized() -> None:
    backend, service = _backend()
    service.answer = []

    await backend.search(CTX, "deploy", limit=3)

    [(_, caller, _)] = service.calls
    assert caller == MemoryCaller(
        workspace_id=WORKSPACE,
        member_id=MEMBER,
        is_manager=True,
        can_write=True,
        key_may_write=True,
        api_key_id="key-1",
        session_id="session-1",
        model="openai:gpt",
    )


async def test_an_item_carries_its_entry_with_its_id_as_text_and_its_utc_observed_date() -> None:
    backend, service = _backend()
    entry = _entry()
    service.answer = [Recalled(entry, 0.42)]

    [item] = await backend.search(CTX, "deploy", limit=3)

    assert item.id == str(entry.id)
    assert (item.text, item.kind, item.scope, item.trust) == (entry.text, "procedure", "workspace", "reviewed")
    assert (item.confidence, item.version, item.relevance) == (0.7, 2, 0.42)
    assert item.recorded_at == RECORDED
    assert item.observed_on == OBSERVED.astimezone(UTC).date()


async def test_search_filters_reach_the_service_and_none_narrows_nothing() -> None:
    backend, service = _backend()
    service.answer = []
    since = datetime(2026, 11, 1, tzinfo=UTC)

    await backend.search(CTX, "deploy", limit=4, filters=SearchFilters(frozenset({"fact"}), since, None))
    await backend.search(CTX, "deploy", limit=4)

    first, second = (arguments for _, _, arguments in service.calls)
    assert first == {"query": "deploy", "limit": 4, "kinds": frozenset({"fact"}), "since": since, "until": None}
    assert second == {"query": "deploy", "limit": 4, "kinds": None, "since": None, "until": None}


async def test_recall_reads_the_earlier_turns_oldest_first_and_hands_over_at_most_the_limit() -> None:
    backend, service = _backend()
    service.answer = [Recalled(_entry(f"entry {n}"), 0.9 - n / 10) for n in range(3)]

    items = await backend.recall(CTX, "and on which branch?", ["newer turn", "older turn"], limit=2)
    await backend.recall(CTX, "how do I deploy?", [], limit=5)

    assert [item.text for item in items] == ["entry 0", "entry 1"]
    with_context, alone = (arguments for _, _, arguments in service.calls)
    assert with_context == {"query": "and on which branch?", "context": "older turn\n\nnewer turn"}
    assert alone == {"query": "how do I deploy?", "context": None}


async def test_get_returns_the_entry_and_the_versions_it_replaced() -> None:
    backend, service = _backend()
    entry, earlier = _entry(version=2), _entry("deploy by hand", version=1)
    service.answer = EntryWithHistory(entry, [earlier])

    found = await backend.get(CTX, str(entry.id))

    assert service.calls[0][2] == {"entry_id": entry.id}
    assert found.item.id == str(entry.id) and found.item.relevance is None
    assert [version.text for version in found.versions] == ["deploy by hand"]


async def test_an_id_that_is_no_entry_id_is_no_item() -> None:
    backend, service = _backend()

    with pytest.raises(MemoryItemNotFoundError):
        await backend.get(CTX, "not-a-uuid")
    assert service.calls == []


async def test_a_write_is_a_pending_proposal_with_its_observed_date() -> None:
    backend, service = _backend()
    proposal_id = uuid.uuid4()
    service.answer = proposal_id
    observed = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)

    receipt = await backend.add(
        CTX, MemoryWrite(text="deploy with make", kind="procedure", scope="member", external=True, observed_at=observed)
    )

    assert receipt == WriteReceipt(state="pending", id=str(proposal_id))
    assert service.calls[0][2] == {
        "text": "deploy with make",
        "kind": "procedure",
        "scope": "member",
        "external": True,
        "observed_at": observed,
    }


async def test_confirm_and_flag_say_what_they_left_the_entry_at() -> None:
    backend, service = _backend()
    entry_id = uuid.uuid4()
    service.answer = SignalReceipt(entry_id, 0.3, "quarantined")

    confirmed = await backend.confirm(CTX, str(entry_id))
    flagged = await backend.flag(CTX, str(entry_id), "stale")

    assert confirmed == flagged == FeedbackReceipt(confidence=0.3, status="quarantined")
    assert service.calls[1][2] == {"entry_id": entry_id, "reason": "stale"}


async def test_forget_and_erase_reach_the_service() -> None:
    backend, service = _backend()
    entry_id = uuid.uuid4()
    service.answer = 3

    assert await backend.forget(CTX, str(entry_id)) == 3
    service.answer = Swept(1, 0, 0, 1)
    await backend.erase(WORKSPACE)

    assert [name for name, _, _ in service.calls] == ["forget", "erase_workspace"]
    assert service.calls[1][1] == WORKSPACE


async def test_an_entry_the_member_may_not_see_is_no_item() -> None:
    backend, service = _backend()
    service.raises = MemoryEntryNotFoundError()

    with pytest.raises(MemoryItemNotFoundError):
        await backend.confirm(CTX, str(uuid.uuid4()))


@pytest.mark.parametrize("refusal", [MemoryModelUnavailableError(), NotYoursToForgetError()])
async def test_any_other_refusal_crosses_as_a_backend_error_carrying_its_own_words(refusal: Exception) -> None:
    backend, service = _backend()
    service.raises = refusal

    with pytest.raises(MemoryRefusal) as raised:
        await backend.forget(CTX, str(uuid.uuid4()))

    assert isinstance(raised.value, MemoryBackendError)
    assert raised.value.refusal is refusal
    if isinstance(refusal, MemoryModelUnavailableError):
        assert str(raised.value) == MODEL_UNAVAILABLE


async def test_a_database_failure_crosses_as_a_backend_error() -> None:
    backend, service = _backend()
    service.raises = OperationalError("SELECT 1", {}, Exception("gone"))

    with pytest.raises(MemoryBackendError) as raised:
        await backend.search(CTX, "deploy", limit=3)

    assert not isinstance(raised.value, MemoryRefusal)


async def test_a_call_that_names_no_member_is_refused() -> None:
    backend, service = _backend()

    with pytest.raises(MemoryBackendError):
        await backend.search(MemoryContext(organization_id=None, workspace_id=WORKSPACE, member_id=None), "x", limit=1)
    assert service.calls == []


async def test_the_core_resolver_answers_otaris_own_memory_for_every_workspace() -> None:
    backend, _ = _backend()
    resolver = BuiltinMemoryBackendResolver(backend)

    other = MemoryContext(organization_id=None, workspace_id=uuid.uuid4(), member_id=MEMBER)
    assert await resolver.backend_for(CTX) is backend
    assert await resolver.backend_for(other) is backend
