"""Entries, proposals and tombstones written sealed and read back opened. Nothing here stores them unsealed at rest.

A row that does not open, because its key is gone from the key source or its
value was moved onto another row, is left out of what is read rather than
failing the read, and counted.
"""

import hmac
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import numpy.typing as npt

from gateway.metrics import REGISTRY, Counter
from gateway.models.memory import (
    MemoryEntry,
    MemoryKind,
    MemoryProposal,
    MemoryReviewReason,
    MemoryScope,
    MemoryStatus,
    MemoryTrust,
)
from gateway.repositories.memory import MemoryRepositories, NewEntry, NewProposal, NewTombstone, parse_review_reason
from gateway.services.memory._keys import OpenKey, WorkspaceKeys
from gateway.services.memory._sealing import (
    SealedField,
    SealedValueError,
    associated_data,
    open_sealed,
    pack_embedding,
    seal,
    text_mark,
    unpack_embedding,
    unpack_embedding_array,
)

UNOPENED_ROWS = Counter(
    "gateway_memory_rows_unopened",
    "Memory rows left out of a read because they did not open, by table",
    ["table"],
    registry=REGISTRY,
)


@dataclass(frozen=True)
class RankCandidate:
    """An entry a member may recall, by id, with the confidence relevance weighs it by."""

    id: uuid.UUID
    confidence: float


@dataclass(frozen=True)
class Provenance:
    """Where something an agent wrote came from: who, through which key and session, on which model."""

    author_user_id: uuid.UUID | None
    api_key_id: str | None = None
    session_id: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class EntryDraft:
    """A new entry version, in the clear, as the consolidator decided it."""

    workspace_id: uuid.UUID
    scope: MemoryScope
    owner_user_id: uuid.UUID | None
    kind: MemoryKind
    trust: MemoryTrust
    text: str
    embedding: Sequence[float] | None
    embedding_model: str | None
    confidence: float
    provenance: Provenance
    observed_at: datetime
    version: int = 1
    supersedes_id: uuid.UUID | None = None


@dataclass(frozen=True)
class ProposalDraft:
    """What an agent offered, in the clear, before it is sealed, and when."""

    workspace_id: uuid.UUID
    scope: MemoryScope
    owner_user_id: uuid.UUID | None
    kind: MemoryKind
    trust: MemoryTrust
    text: str
    provenance: Provenance
    observed_at: datetime


@dataclass(frozen=True)
class OpenedProposal:
    """One proposal, opened for the consolidator or an admin.

    ``review_reason`` is why it waits, or waited, for an admin, and ``review_entry_id`` the entry it would change
    that the admin saw beside it; both None for one never held.
    """

    id: uuid.UUID
    workspace_id: uuid.UUID
    scope: MemoryScope
    owner_user_id: uuid.UUID | None
    kind: MemoryKind
    trust: MemoryTrust
    text: str
    provenance: Provenance
    created_at: datetime
    observed_at: datetime
    review_reason: MemoryReviewReason | None = None
    review_entry_id: uuid.UUID | None = None


@dataclass(frozen=True)
class OpenedEntry:
    """One entry version, opened: an active one for recall, or any status when it was asked for by id."""

    id: uuid.UUID
    status: MemoryStatus
    key_id: uuid.UUID
    scope: MemoryScope
    owner_user_id: uuid.UUID | None
    author_user_id: uuid.UUID | None
    kind: MemoryKind
    trust: MemoryTrust
    version: int
    text: str
    embedding: tuple[float, ...] | None
    embedding_model: str | None
    confidence: float
    confirmations: int
    flags: int
    supersedes_id: uuid.UUID | None
    created_at: datetime
    # When the evidence was observed: when an agent proposed it.
    observed_at: datetime


@dataclass(frozen=True)
class OpenedTombstone:
    """A live tombstone's embedding, opened for the consolidator to compare a proposal with."""

    id: uuid.UUID
    embedding: tuple[float, ...]


@dataclass(frozen=True)
class ForgottenMarks:
    """The live tombstones a text is checked against: those with the same text, and those to compare by embedding."""

    same_text: list[uuid.UUID]
    embedded: list[OpenedTombstone]


class EntryStore:
    """Seals what is written to memory, and opens what is read from it, for one Unit of Work's repositories."""

    def __init__(self, repos: MemoryRepositories, keys: WorkspaceKeys) -> None:
        self._repos = repos
        self._keys = keys

    async def write_entry(self, draft: EntryDraft) -> uuid.UUID:
        """Seal and stage one entry version; its id.

        Raises:
            MemorySealingUnavailableError: no data key could be had, so nothing was staged.
        """
        key = await self._keys.for_sealing(self._repos.keys, draft.workspace_id)
        entry_id = uuid.uuid4()

        def aad(field: SealedField) -> bytes:
            return associated_data(
                workspace_id=draft.workspace_id,
                scope=draft.scope,
                owner_user_id=draft.owner_user_id,
                record="entry",
                record_id=entry_id,
                field=field,
            )

        content_sealed = seal(key.plaintext, draft.text.encode(), aad("content"))
        embedding_sealed = (
            seal(key.plaintext, pack_embedding(draft.embedding), aad("embedding"))
            if draft.embedding is not None
            else None
        )
        await self._repos.entries.add(
            NewEntry(
                id=entry_id,
                workspace_id=draft.workspace_id,
                scope=draft.scope,
                owner_user_id=draft.owner_user_id,
                author_user_id=draft.provenance.author_user_id,
                kind=draft.kind,
                trust=draft.trust,
                key_id=key.id,
                content_sealed=content_sealed,
                embedding_sealed=embedding_sealed,
                embedding_model=draft.embedding_model if draft.embedding is not None else None,
                confidence=draft.confidence,
                observed_at=draft.observed_at,
                version=draft.version,
                supersedes_id=draft.supersedes_id,
                source_api_key_id=draft.provenance.api_key_id,
                source_session_id=draft.provenance.session_id,
                source_model=draft.provenance.model,
            )
        )
        return entry_id

    async def write_proposal(self, draft: ProposalDraft) -> uuid.UUID:
        """Seal and stage one proposal; its id.

        Raises:
            MemorySealingUnavailableError: no data key could be had, so nothing was staged.
        """
        key = await self._keys.for_sealing(self._repos.keys, draft.workspace_id)
        proposal_id = uuid.uuid4()
        aad = associated_data(
            workspace_id=draft.workspace_id,
            scope=draft.scope,
            owner_user_id=draft.owner_user_id,
            record="proposal",
            record_id=proposal_id,
            field="content",
        )
        await self._repos.proposals.add(
            NewProposal(
                id=proposal_id,
                workspace_id=draft.workspace_id,
                scope=draft.scope,
                owner_user_id=draft.owner_user_id,
                author_user_id=draft.provenance.author_user_id,
                kind=draft.kind,
                trust=draft.trust,
                key_id=key.id,
                content_sealed=seal(key.plaintext, draft.text.encode(), aad),
                observed_at=draft.observed_at,
                source_api_key_id=draft.provenance.api_key_id,
                source_session_id=draft.provenance.session_id,
                source_model=draft.provenance.model,
            )
        )
        return proposal_id

    async def write_tombstones(
        self, workspace_id: uuid.UUID, forgotten: Sequence[OpenedEntry], *, at: datetime, expires_at: datetime
    ) -> int:
        """Seal and stage a tombstone for each forgotten entry version that has an embedding; how many.

        Only the embedding is kept, sealed afresh for the tombstone's own row, never the text, and under the key
        that sealed the entry, which opening it just opened: forgetting needs no new key, so it never waits on a
        key source. Only a key that no longer opens falls back to the workspace's current one.

        Raises:
            MemorySealingUnavailableError: a version's own key did not open and no current one could be had, so
                nothing was staged.
        """
        embedded = [
            (entry, entry.embedding, entry.embedding_model)
            for entry in forgotten
            if entry.embedding is not None and entry.embedding_model is not None
        ]
        if not embedded:
            return 0
        opened = await self._keys.for_opening(
            self._repos.keys, workspace_id, {entry.key_id for entry, _, _ in embedded}
        )
        current: OpenKey | None = None
        tombstones: list[NewTombstone] = []
        for entry, embedding, embedding_model in embedded:
            plaintext = opened.get(entry.key_id)
            if plaintext is not None:
                key = OpenKey(entry.key_id, plaintext)
            else:
                current = current or await self._keys.for_sealing(self._repos.keys, workspace_id)
                key = current
            tombstone_id = uuid.uuid4()
            aad = associated_data(
                workspace_id=workspace_id,
                scope=entry.scope,
                owner_user_id=entry.owner_user_id,
                record="tombstone",
                record_id=tombstone_id,
                field="embedding",
            )
            tombstones.append(
                NewTombstone(
                    id=tombstone_id,
                    workspace_id=workspace_id,
                    scope=entry.scope,
                    owner_user_id=entry.owner_user_id,
                    key_id=key.id,
                    embedding_sealed=seal(key.plaintext, pack_embedding(embedding), aad),
                    embedding_model=embedding_model,
                    forgotten_at=at,
                    expires_at=expires_at,
                )
            )
        await self._repos.tombstones.add_all(tombstones)
        return len(tombstones)

    async def live_tombstones(
        self,
        workspace_id: uuid.UUID,
        *,
        scope: MemoryScope,
        owner_user_id: uuid.UUID | None,
        embedding_model: str,
        now: datetime,
    ) -> list[OpenedTombstone]:
        """The unexpired tombstones a proposal is compared with, opened; any that does not open is left out."""
        rows = await self._repos.tombstones.live(
            workspace_id, scope=scope, owner_user_id=owner_user_id, embedding_model=embedding_model, now=now
        )
        keys = await self._keys.for_opening(self._repos.keys, workspace_id, {row.key_id for row in rows})
        opened: list[OpenedTombstone] = []
        for row in rows:
            key = keys.get(row.key_id)
            aad = associated_data(
                workspace_id=row.workspace_id,
                scope=row.scope,
                owner_user_id=row.owner_user_id,
                record="tombstone",
                record_id=row.id,
                field="embedding",
            )
            try:
                if key is None or row.workspace_id != workspace_id or row.embedding_sealed is None:
                    raise SealedValueError("its key is gone")
                opened.append(OpenedTombstone(row.id, unpack_embedding(open_sealed(key, row.embedding_sealed, aad))))
            except SealedValueError:
                UNOPENED_ROWS.labels(table="memory_tombstones").inc()
        return opened

    async def write_text_tombstones(
        self,
        workspace_id: uuid.UUID,
        *,
        scope: MemoryScope,
        owner_user_id: uuid.UUID | None,
        texts: Sequence[str],
        embeddings: Sequence[Sequence[float]] | None,
        embedding_model: str | None,
        at: datetime,
        expires_at: datetime,
    ) -> list[uuid.UUID]:
        """Stage a tombstone for each text of an item another memory service forgot; their ids.

        Each keeps a keyed hash of its text, and its embedding sealed where ``embeddings`` has one, under the
        workspace's current key. Never the text.

        Raises:
            MemorySealingUnavailableError: no data key could be had, so nothing was staged.
        """
        key = await self._keys.for_sealing(self._repos.keys, workspace_id)
        tombstones: list[NewTombstone] = []
        for index, text in enumerate(texts):
            tombstone_id = uuid.uuid4()
            embedding = embeddings[index] if embeddings is not None and embedding_model is not None else None
            aad = associated_data(
                workspace_id=workspace_id,
                scope=scope,
                owner_user_id=owner_user_id,
                record="tombstone",
                record_id=tombstone_id,
                field="embedding",
            )
            sealed = seal(key.plaintext, pack_embedding(embedding), aad) if embedding is not None else None
            tombstones.append(
                NewTombstone(
                    id=tombstone_id,
                    workspace_id=workspace_id,
                    scope=scope,
                    owner_user_id=owner_user_id,
                    key_id=key.id,
                    embedding_sealed=sealed,
                    embedding_model=embedding_model if sealed is not None else None,
                    text_hash=text_mark(key.plaintext, text),
                    forgotten_at=at,
                    expires_at=expires_at,
                )
            )
        await self._repos.tombstones.add_all(tombstones)
        return [tombstone.id for tombstone in tombstones]

    async def forgotten_marks(
        self,
        workspace_id: uuid.UUID,
        *,
        scope: MemoryScope,
        owner_user_id: uuid.UUID | None,
        text: str,
        embedding_model: str | None,
        now: datetime,
    ) -> ForgottenMarks:
        """The live tombstones of ``scope`` with the same text as ``text``, and those embedded by the model, opened.

        Any whose key no longer opens is left out, and counted.
        """
        rows = await self._repos.tombstones.live_any(workspace_id, scope=scope, owner_user_id=owner_user_id, now=now)
        keys = await self._keys.for_opening(self._repos.keys, workspace_id, {row.key_id for row in rows})
        same_text: list[uuid.UUID] = []
        embedded: list[OpenedTombstone] = []
        marks: dict[uuid.UUID, str] = {}
        for row in rows:
            key = keys.get(row.key_id)
            if key is None or row.workspace_id != workspace_id:
                UNOPENED_ROWS.labels(table="memory_tombstones").inc()
                continue
            if row.text_hash is not None:
                mark = marks.setdefault(row.key_id, text_mark(key, text))
                if hmac.compare_digest(row.text_hash, mark):
                    same_text.append(row.id)
                    continue
            if row.embedding_sealed is None or row.embedding_model != embedding_model:
                continue
            aad = associated_data(
                workspace_id=row.workspace_id,
                scope=row.scope,
                owner_user_id=row.owner_user_id,
                record="tombstone",
                record_id=row.id,
                field="embedding",
            )
            try:
                embedded.append(OpenedTombstone(row.id, unpack_embedding(open_sealed(key, row.embedding_sealed, aad))))
            except SealedValueError:
                UNOPENED_ROWS.labels(table="memory_tombstones").inc()
        return ForgottenMarks(same_text, embedded)

    async def recallable(
        self, workspace_id: uuid.UUID, *, member_id: uuid.UUID, include_workspace: bool, include_external: bool
    ) -> list[OpenedEntry]:
        """The active entries ``member_id`` may recall, opened; any that does not open is left out."""
        rows = await self._repos.entries.recallable(
            workspace_id, member_id=member_id, include_workspace=include_workspace, include_external=include_external
        )
        return await self._open_entries(workspace_id, rows)

    async def recallable_refs(
        self,
        workspace_id: uuid.UUID,
        *,
        member_id: uuid.UUID,
        include_workspace: bool,
        include_external: bool,
        embedding_model: str,
        kinds: Collection[MemoryKind] | None = None,
        created_from: datetime | None = None,
        created_until: datetime | None = None,
    ) -> list[RankCandidate]:
        """Each active entry ``member_id`` may recall that ``embedding_model`` embedded, by id and confidence.

        Listed from the database every time, under its row-level security: what decides what a member may recall
        is never what a ranker holds. ``kinds`` and the creation window narrow it, never widen it.
        """
        refs = await self._repos.entries.recallable_refs(
            workspace_id,
            member_id=member_id,
            include_workspace=include_workspace,
            include_external=include_external,
            embedding_model=embedding_model,
            kinds=kinds,
            created_from=created_from,
            created_until=created_until,
        )
        return [RankCandidate(ref.id, ref.confidence) for ref in refs]

    async def open_embeddings(
        self, workspace_id: uuid.UUID, entry_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, npt.NDArray[np.float32]]:
        """These entries' embeddings, opened, by id. Texts are left sealed: :meth:`opened` opens the few handed over.

        An id the workspace does not hold, or whose embedding does not open, is left out.
        """
        rows = await self._repos.entries.sealed_embeddings(workspace_id, entry_ids)
        keys = await self._keys.for_opening(self._repos.keys, workspace_id, {row.key_id for row in rows})
        opened: dict[uuid.UUID, npt.NDArray[np.float32]] = {}
        for row in rows:
            key = keys.get(row.key_id)
            aad = associated_data(
                workspace_id=workspace_id,
                scope=row.scope,
                owner_user_id=row.owner_user_id,
                record="entry",
                record_id=row.id,
                field="embedding",
            )
            try:
                if key is None:
                    raise SealedValueError("its key is gone")
                opened[row.id] = unpack_embedding_array(open_sealed(key, row.embedding_sealed, aad))
            except SealedValueError:
                UNOPENED_ROWS.labels(table="memory_entries").inc()
        return opened

    async def open_texts(self, workspace_id: uuid.UUID, entry_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        """These entries' texts, opened, by id, for the lexical lane to index; nothing else of them is read.

        An id the workspace does not hold, or whose text does not open, is left out.
        """
        rows = await self._repos.entries.sealed_contents(workspace_id, entry_ids)
        keys = await self._keys.for_opening(self._repos.keys, workspace_id, {row.key_id for row in rows})
        opened: dict[uuid.UUID, str] = {}
        for row in rows:
            key = keys.get(row.key_id)
            aad = associated_data(
                workspace_id=workspace_id,
                scope=row.scope,
                owner_user_id=row.owner_user_id,
                record="entry",
                record_id=row.id,
                field="content",
            )
            try:
                if key is None:
                    raise SealedValueError("its key is gone")
                opened[row.id] = open_sealed(key, row.content_sealed, aad).decode()
            except (SealedValueError, UnicodeDecodeError):
                UNOPENED_ROWS.labels(table="memory_entries").inc()
        return opened

    async def opened(self, workspace_id: uuid.UUID, entry_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, OpenedEntry]:
        """These entries of the workspace, opened, by id; any that does not open is left out."""
        rows = await self._repos.entries.many_in_workspace(workspace_id, entry_ids)
        return {entry.id: entry for entry in await self._open_entries(workspace_id, rows)}

    async def comparable(
        self, workspace_id: uuid.UUID, *, scope: MemoryScope, owner_user_id: uuid.UUID | None, embedding_model: str
    ) -> list[OpenedEntry]:
        """The active entries a proposal is compared with, opened."""
        rows = await self._repos.entries.comparable(
            workspace_id, scope=scope, owner_user_id=owner_user_id, embedding_model=embedding_model
        )
        return await self._open_entries(workspace_id, rows)

    async def entry(self, workspace_id: uuid.UUID, entry_id: uuid.UUID) -> OpenedEntry | None:
        """One entry version of the workspace, opened; None when it has none by that id or it does not open."""
        row = await self._repos.entries.in_workspace(workspace_id, entry_id)
        if row is None:
            return None
        opened = await self._open_entries(workspace_id, [row])
        return opened[0] if opened else None

    async def history(self, workspace_id: uuid.UUID, entry: OpenedEntry, *, limit: int) -> list[OpenedEntry]:
        """The versions ``entry`` replaced, newest first, up to ``limit``."""
        versions: list[OpenedEntry] = []
        previous = entry.supersedes_id
        while previous is not None and len(versions) < limit:
            version = await self.entry(workspace_id, previous)
            if version is None:
                break
            versions.append(version)
            previous = version.supersedes_id
        return versions

    async def pending_proposals(self, workspace_id: uuid.UUID, *, limit: int) -> list[OpenedProposal]:
        """The workspace's oldest pending proposals, opened and locked until the block ends."""
        return await self._open_proposals(workspace_id, await self._repos.proposals.pending(workspace_id, limit=limit))

    async def held_proposals(self, workspace_id: uuid.UUID) -> list[OpenedProposal]:
        """The workspace's shared proposals waiting for an admin, oldest first, opened.

        A member's own proposals are never listed: no admin reads a member's memory.
        """
        return await self._open_proposals(
            workspace_id, await self._repos.proposals.held(workspace_id, scope="workspace")
        )

    async def held_proposal(self, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> OpenedProposal | None:
        """One shared proposal of the workspace waiting for an admin, opened; None when it has none by that id."""
        row = await self._repos.proposals.in_workspace(workspace_id, proposal_id)
        if row is None or row.state != "review" or row.scope != "workspace":
            return None
        opened = await self._open_proposals(workspace_id, [row])
        return opened[0] if opened else None

    async def _open_proposals(self, workspace_id: uuid.UUID, rows: Sequence[MemoryProposal]) -> list[OpenedProposal]:
        keys = await self._keys.for_opening(self._repos.keys, workspace_id, {row.key_id for row in rows})
        opened: list[OpenedProposal] = []
        for row in rows:
            key = keys.get(row.key_id)
            proposal = _open_proposal(row, key) if key is not None and row.workspace_id == workspace_id else None
            if proposal is None:
                UNOPENED_ROWS.labels(table="memory_proposals").inc()
                continue
            opened.append(proposal)
        return opened

    async def _open_entries(self, workspace_id: uuid.UUID, rows: Sequence[MemoryEntry]) -> list[OpenedEntry]:
        keys = await self._keys.for_opening(self._repos.keys, workspace_id, {row.key_id for row in rows})
        opened: list[OpenedEntry] = []
        for row in rows:
            key = keys.get(row.key_id)
            entry = _open_entry(row, key) if key is not None and row.workspace_id == workspace_id else None
            if entry is None:
                UNOPENED_ROWS.labels(table="memory_entries").inc()
                continue
            opened.append(entry)
        return opened


def _open_entry(row: MemoryEntry, key: bytes) -> OpenedEntry | None:
    def aad(field: SealedField) -> bytes:
        return associated_data(
            workspace_id=row.workspace_id,
            scope=row.scope,
            owner_user_id=row.owner_user_id,
            record="entry",
            record_id=row.id,
            field=field,
        )

    try:
        text = open_sealed(key, row.content_sealed, aad("content")).decode()
        embedding = (
            unpack_embedding(open_sealed(key, row.embedding_sealed, aad("embedding")))
            if row.embedding_sealed is not None
            else None
        )
    except (SealedValueError, UnicodeDecodeError):
        return None
    return OpenedEntry(
        id=row.id,
        status=row.status,
        key_id=row.key_id,
        scope=row.scope,
        owner_user_id=row.owner_user_id,
        author_user_id=row.author_user_id,
        kind=row.kind,
        trust=row.trust,
        version=row.version,
        text=text,
        embedding=embedding,
        embedding_model=row.embedding_model,
        confidence=row.confidence,
        confirmations=row.confirmations,
        flags=row.flags,
        supersedes_id=row.supersedes_id,
        created_at=row.created_at,
        observed_at=row.observed_at,
    )


def _open_proposal(row: MemoryProposal, key: bytes) -> OpenedProposal | None:
    aad = associated_data(
        workspace_id=row.workspace_id,
        scope=row.scope,
        owner_user_id=row.owner_user_id,
        record="proposal",
        record_id=row.id,
        field="content",
    )
    try:
        text = open_sealed(key, row.content_sealed, aad).decode()
    except (SealedValueError, UnicodeDecodeError):
        return None
    reason, entry_id = parse_review_reason(row.review_reason)
    return OpenedProposal(
        id=row.id,
        workspace_id=row.workspace_id,
        scope=row.scope,
        owner_user_id=row.owner_user_id,
        kind=row.kind,
        trust=row.trust,
        text=text,
        provenance=Provenance(
            author_user_id=row.author_user_id,
            api_key_id=row.source_api_key_id,
            session_id=row.source_session_id,
            model=row.source_model,
        ),
        created_at=row.created_at,
        observed_at=row.observed_at,
        review_reason=reason,
        review_entry_id=entry_id,
    )
