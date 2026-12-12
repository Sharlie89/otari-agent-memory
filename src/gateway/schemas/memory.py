"""The shapes of agent memory's management API: a workspace's and an organization's switches, and the review queue."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from gateway.models.memory import MemoryKind, MemoryReviewReason, MemoryTrust, MemoryWritePolicy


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
    hide_external: bool = Field(description="Keep entries resting on outside content out of what members search.")
    retention_days: int | None = Field(description="Days an unused entry is kept; null keeps the deployment's.")
    deployment_retention_days: int
    tombstone_days: int = Field(
        description="Days a forgotten entry keeps the same fact, proposed again, from coming back without an admin."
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
    hide_external: bool = False
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    tombstone_days: int = Field(default=90, ge=1, le=3650)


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
