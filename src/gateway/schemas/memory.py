"""Agent memory's shapes: its MCP tools' arguments and results, and its management API.

Every tool argument is validated here before a service is called, with unknown
fields refused, so a tool call can only carry what the tool reads. No argument
names a workspace or a member: those come from the caller's key.
"""

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from gateway.models.memory import (
    MemoryKind,
    MemoryReviewReason,
    MemoryScope,
    MemoryTrust,
    MemoryWritePolicy,
)

QUERY_MAX_LENGTH = 2_000
# The schema's own bound; the service holds a proposal to ``memory_entry_max_length``.
PROPOSAL_MAX_LENGTH = 16_000


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArguments(_Arguments):
    query: str = Field(
        min_length=1,
        max_length=QUERY_MAX_LENGTH,
        description="What to look for, in plain words. Exact names (a function, a file path, a ticket) match as "
        "written.",
    )
    limit: int = Field(default=5, ge=1, le=10, description="Most results to return.")
    kind: MemoryKind | Annotated[list[MemoryKind], Field(min_length=1, max_length=3)] | None = Field(
        default=None, description="Only entries of this kind, or of these kinds: fact, decision, procedure."
    )
    since: datetime | None = Field(
        default=None,
        description="Only entries recorded at or after this time, ISO 8601 (2026-01-31 or 2026-01-31T09:00:00Z); "
        "without a zone, UTC. An updated entry counts from its update.",
    )
    until: datetime | None = Field(default=None, description="Only entries recorded at or before this time, as since.")

    @field_validator("since", "until")
    @classmethod
    def _in_utc(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value

    @model_validator(mode="after")
    def _window_in_order(self) -> Self:
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError("since must not be after until")
        return self

    @property
    def kinds(self) -> list[MemoryKind] | None:
        """The kinds asked for, as a list; None for every kind."""
        if self.kind is None:
            return None
        return list(dict.fromkeys(self.kind)) if isinstance(self.kind, list) else [self.kind]


# Ids are the backend's own and opaque; Otari passes one back as it got it.
ITEM_ID_MAX_LENGTH = 255


class EntryArguments(_Arguments):
    id: str = Field(
        min_length=1, max_length=ITEM_ID_MAX_LENGTH, description="The entry's id, exactly as a search returned it."
    )


class ProposeArguments(_Arguments):
    text: str = Field(
        min_length=1,
        max_length=PROPOSAL_MAX_LENGTH,
        description=(
            "One fact, decision or procedure, stated so it is useful on its own to another agent later. Write dates "
            "as absolute dates, e.g. 'yesterday (2026-11-26)', never relative words alone."
        ),
    )
    kind: MemoryKind = Field(description="fact, decision or procedure.")
    scope: MemoryScope = Field(
        default="workspace",
        description="workspace shares it with every member's agents; member keeps it for this member's agents only.",
    )
    from_external_source: bool = Field(
        default=False,
        description="True when it rests on a web page, a fetched file or a third-party tool rather than your own work.",
    )


class FlagArguments(EntryArguments):
    reason: Literal["wrong", "stale", "duplicate", "unsafe"] = Field(description="Why the entry should not be trusted.")


class RecalledEntry(BaseModel):
    """One entry as a tool returns it: what it says, and where it came from.

    ``id`` is the backend's own. A field the workspace's memory backend does not keep is null.
    """

    id: str
    text: str
    kind: MemoryKind
    scope: MemoryScope
    trust: str | None
    confidence: float | None
    version: int | None
    created_at: datetime | None
    # The UTC date its evidence was observed, against which relative words in ``text`` read.
    observed_on: date | None
    relevance: float | None = None


class EntryWithVersions(BaseModel):
    entry: RecalledEntry
    versions: list[RecalledEntry]


_PROPOSAL_NOTES: dict[str, str] = {
    "pending": "Proposed. It becomes memory once the consolidator decides on it.",
    "accepted": "Kept in memory.",
    "held": "Held for an admin, who decides whether it becomes memory.",
}


class ProposalAccepted(BaseModel):
    proposal_id: str | None
    state: Literal["accepted", "pending", "held"] = "pending"
    note: str = _PROPOSAL_NOTES["pending"]

    @classmethod
    def of(cls, state: Literal["accepted", "pending", "held"], proposal_id: str | None) -> Self:
        """What a write's receipt says, with the note for its state."""
        return cls(proposal_id=proposal_id, state=state, note=_PROPOSAL_NOTES[state])


class SignalRecorded(BaseModel):
    id: str
    confidence: float | None
    status: str | None


class Forgotten(BaseModel):
    id: str
    versions_deleted: int


class WorkspaceMemoryPublic(BaseModel):
    """A workspace's memory switches, what the deployment allows, and how much the workspace holds."""

    workspace_id: uuid.UUID
    deployment_enabled: bool = Field(description="Whether this deployment offers memory at all.")
    organization_enabled: bool = Field(description="Whether the workspace's organization has memory on.")
    enabled: bool = Field(description="Memory on for this workspace: each member's own entries.")
    workspace_scope_enabled: bool = Field(description="The memory every member's agents share.")
    write_policy: MemoryWritePolicy = Field(
        description="auto keeps what the consolidator decides; review holds every shared proposal for an admin."
    )
    offer_to_every_request: bool = Field(
        description="Offer memory's tools to every request a member sends through the gateway, not only to one "
        "that asks for them."
    )
    hide_external: bool = Field(description="Keep entries resting on outside content out of search and recall.")
    retention_days: int | None = Field(description="Days an unused entry is kept; null keeps the deployment's.")
    deployment_retention_days: int
    tombstone_days: int = Field(
        description="Days a forgotten entry keeps the same fact, proposed again, from coming back without an admin."
    )
    auto_recall: bool = Field(
        description="Search memory for each request's newest user turn and add what is alike enough to it, "
        "with no tool call."
    )
    recall_min_similarity: float = Field(description="How alike an entry must be to the turn to be added, 0.3-0.99.")
    recall_max_entries: int = Field(description="The most entries automatic recall adds to one turn.")
    recall_rerank: bool = Field(
        description="Have the deployment's rerank model score the entries most alike to the turn, and add only "
        "those relevant enough; the similarity floor then no longer applies."
    )
    recall_min_relevance: float = Field(description="The score an entry must reach where relevance is checked.")
    recall_rerank_skip_similarity: float | None = Field(
        description="Where relevance is checked: when the most alike entry is at least this alike, 0.3-0.99, hand "
        "over by similarity without the rerank model's call. Null checks every turn."
    )
    rerank_available: bool = Field(
        description="Whether the deployment names a rerank model, without which relevance is not checked."
    )
    entries: dict[str, int] = Field(description="Entry versions the workspace holds, by status.")
    proposals_waiting: int = Field(
        description="Proposals the consolidator has not decided yet, those an admin approved included."
    )
    proposals_held: int = Field(description="Shared proposals waiting for an admin's review.")


class WorkspaceMemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    workspace_scope_enabled: bool = False
    write_policy: MemoryWritePolicy = "review"
    offer_to_every_request: bool = False
    hide_external: bool = False
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    tombstone_days: int = Field(default=90, ge=1, le=3650)
    auto_recall: bool = False
    recall_min_similarity: float = Field(default=0.65, ge=0.3, le=0.99)
    recall_max_entries: int = Field(default=3, ge=1, le=5)
    recall_rerank: bool = False
    recall_min_relevance: float = Field(default=0.8, ge=0.05, le=0.99)
    recall_rerank_skip_similarity: float | None = Field(default=None, ge=0.3, le=0.99)


class ReviewedEntryPublic(BaseModel):
    """The entry a held proposal would change, as it reads now."""

    id: uuid.UUID
    text: str
    version: int
    trust: MemoryTrust
    observed_at: datetime = Field(description="When the evidence it rests on was observed.")


class HeldProposalPublic(BaseModel):
    """A shared proposal waiting for an admin, what held it, and where it came from."""

    id: uuid.UUID
    text: str
    kind: MemoryKind
    trust: MemoryTrust
    reason: MemoryReviewReason | None = Field(
        description="policy: the workspace reviews every shared proposal; conflict: it contradicts an entry; "
        "higher_trust: an agent's change to an entry an admin reviewed; guardrail: a block mandate flagged it; "
        "guardrail_unavailable and model: a mandated guardrail, or the consolidation model, could not run; "
        "forgotten: it is alike to an entry the workspace forgot, and approving it lets it back; "
        "older_than_target: it would replace an entry with evidence observed before that entry's."
    )
    author_user_id: uuid.UUID | None = Field(description="The member whose agent proposed it.")
    session_id: str | None
    model: str | None = Field(description="The model the proposing agent ran on.")
    created_at: datetime
    expires_at: datetime = Field(description="When it is deleted if nobody decides on it.")
    entry: ReviewedEntryPublic | None = Field(
        description="The entry it would change: the one it contradicts, the reviewed one it would replace, or the "
        "newer one it would replace. Approving it replaces this entry with it as a new version."
    )


class MemoryReviewQueuePublic(BaseModel):
    """A workspace's shared proposals waiting for an admin, oldest first. A member's own are never listed."""

    data: list[HeldProposalPublic]
    count: int


class WorkspaceMemoryErased(BaseModel):
    workspace_id: uuid.UUID
    entries: int
    proposals: int
    reads: int
    keys: int
    tombstones: int


class OrganizationMemoryPublic(BaseModel):
    """An organization's memory switch. Memory runs in a workspace while this, and the workspace's, are on."""

    organization_id: uuid.UUID
    deployment_enabled: bool = Field(description="Whether this deployment offers memory at all.")
    enabled: bool


class OrganizationMemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
