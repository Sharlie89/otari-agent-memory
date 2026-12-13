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
    MEMORY_PROVIDER_MAX_CALL_PRICE,
    MEMORY_PROVIDER_NAME_MAX_LENGTH,
    MEMORY_PROVIDER_TYPE_MAX_LENGTH,
    MemoryKind,
    MemoryProviderLocality,
    MemoryProviderMode,
    MemoryProviderOperation,
    MemoryReviewReason,
    MemoryScope,
    MemoryTrust,
    MemoryWritePolicy,
)
from gateway.ports.memory_backend_port import MemoryCapability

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


# -- Memory providers: the operator's, each organization's choice and each workspace's --

ProviderSettingValue = str | int | float | bool
MemoryProviderKind = Literal["builtin", "external"]
MemoryProviderSource = Literal["deployment", "organization", "workspace"]
MemoryProviderUnavailableReason = Literal[
    "provider_removed",
    "provider_disabled",
    "locality_not_allowed",
    "type_not_installed",
    "credential_unreadable",
]
PROVIDER_SETTINGS_MAX = 32
# How a change that moves workspaces to another provider is applied, once its impact was shown.
MemoryProviderMoves = Literal["all", "keep_existing"]


class MemoryProviderSettingFieldPublic(BaseModel):
    """One setting a workspace may choose for a provider type, handed to its backend as it is."""

    name: str
    label: str
    kind: Literal["string", "integer", "number", "boolean"]
    default: ProviderSettingValue
    description: str
    minimum: float | None
    maximum: float | None
    choices: list[str] = Field(description="For a string setting, the only values it takes; empty takes any text.")


class MemoryProviderTypePublic(BaseModel):
    """A kind of memory provider this deployment can connect."""

    type: str
    label: str
    description: str
    default_capabilities: list[MemoryCapability] = Field(
        description="What a provider of this type is assumed to do until it answers a connection test."
    )
    settings: list[MemoryProviderSettingFieldPublic] = Field(description="What a workspace may set for it.")
    requires_api_base: bool
    requires_api_key: bool


CallPrice = Annotated[float, Field(ge=0, le=MEMORY_PROVIDER_MAX_CALL_PRICE, allow_inf_nan=False)]


class MemoryProviderPricing(BaseModel):
    """What one call to a provider costs, as its operator says: a price per call, and any operation priced apart.

    Otari prices a call only where it has a rate, and only when the provider answered it. A provider with no
    pricing has its calls counted and timed, never priced.
    """

    model_config = ConfigDict(extra="forbid")

    per_call: CallPrice | None = Field(
        default=None, description="USD for one call of any operation per_operation does not name; null prices none."
    )
    per_operation: dict[MemoryProviderOperation, CallPrice] = Field(
        default_factory=dict, description="USD for one call of each operation named, in place of per_call."
    )


class MemoryProviderPublic(BaseModel):
    """A memory provider the deployment, or one organization, connected. Its key is never returned, only its last
    four characters."""

    id: uuid.UUID
    name: str
    type: str
    type_installed: bool = Field(description="Whether this build can reach a provider of its type.")
    api_base: str | None = Field(description="Its address, with any credential in it left out.")
    api_key_last4: str | None
    has_api_key: bool
    routing_locality: MemoryProviderLocality = Field(
        description="Where it keeps what it is given, as the operator declared it: local, private or cloud."
    )
    enabled: bool
    is_default: bool = Field(description="Whether every organization that inherits uses it.")
    capabilities: list[MemoryCapability] = Field(description="What it declared it does beyond the basics.")
    capabilities_checked_at: datetime | None = Field(
        description="When it last answered with its capabilities; null while it never has, and its type's are assumed."
    )
    pricing: MemoryProviderPricing | None = Field(
        description="What one call costs, where its owner set a rate; null where calls are counted, not priced."
    )
    organizations: int = Field(description="Organizations that chose it.")
    workspaces: int = Field(description="Workspaces that chose it.")
    created_at: datetime
    updated_at: datetime


class MemoryProvidersPublic(BaseModel):
    """The deployment's memory providers, oldest first, and the types it can connect."""

    data: list[MemoryProviderPublic]
    types: list[MemoryProviderTypePublic]


class OrganizationOwnedMemoryProviderCreate(BaseModel):
    """Connect a memory provider. Its capabilities are asked of it, not declared here."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MEMORY_PROVIDER_NAME_MAX_LENGTH)
    type: str = Field(min_length=1, max_length=MEMORY_PROVIDER_TYPE_MAX_LENGTH)
    api_base: str | None = Field(default=None, max_length=1024)
    api_key: str | None = Field(default=None, min_length=1, max_length=4096)
    routing_locality: MemoryProviderLocality
    pricing: MemoryProviderPricing | None = Field(
        default=None, description="What one call costs; null counts and times its calls without pricing them."
    )
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("name must not be blank")
        return trimmed


class MemoryProviderCreate(OrganizationOwnedMemoryProviderCreate):
    """Connect a memory provider for the deployment. Its capabilities are asked of it, not declared here."""

    is_default: bool = Field(default=False, description="Make it what every inheriting organization uses.")
    moves: MemoryProviderMoves | None = Field(
        default=None,
        description="Confirms a change that moves workspaces to another memory provider: all moves every one; "
        "keep_existing moves only those holding no memory yet and pins the others to the provider they use now. "
        "Required, after previewing the impact, whenever the change moves any; ignored otherwise.",
    )


class OrganizationOwnedMemoryProviderUpdate(BaseModel):
    """Change a memory provider. An omitted field keeps its value, the key included unless the address changes."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=MEMORY_PROVIDER_NAME_MAX_LENGTH)
    api_base: str | None = Field(default=None, max_length=1024)
    api_key: str | None = Field(default=None, min_length=1, max_length=4096)
    clear_api_key: bool | None = Field(default=None, description="Remove the stored key.")
    routing_locality: MemoryProviderLocality | None = None
    pricing: MemoryProviderPricing | None = Field(
        default=None, description="Replace what one call costs; null removes the rate, so calls are no longer priced."
    )
    enabled: bool | None = None


class MemoryProviderUpdate(OrganizationOwnedMemoryProviderUpdate):
    """Change one of the deployment's memory providers. An omitted field keeps its value, the key included unless
    the address changes."""

    is_default: bool | None = None
    moves: MemoryProviderMoves | None = Field(
        default=None,
        description="Confirms a change that moves workspaces to another memory provider: all moves every one; "
        "keep_existing moves only those holding no memory yet and pins the others to the provider they use now. "
        "Required, after previewing the impact, whenever the change moves any; ignored otherwise.",
    )


class OrganizationOwnedMemoryProvidersPublic(BaseModel):
    """The memory providers an organization connected itself, oldest first, and whether it may connect more."""

    data: list[MemoryProviderPublic] = Field(
        description="Only it and its workspaces see these; is_default is always false."
    )
    types: list[MemoryProviderTypePublic]
    allowed: bool = Field(
        description="Whether the deployment lets organizations connect providers of their own. Off, those already "
        "connected stay listed and serve nothing."
    )
    private_hosts_allowed: bool = Field(
        description="Whether an address may be private, loopback or link-local; otherwise it must be public."
    )


class MemoryProviderTestPublic(BaseModel):
    """What a connection test found. A provider that answered has its capabilities stored."""

    ok: bool
    capabilities: list[MemoryCapability]
    message: str | None = Field(description="Why it failed, in words that name no internals.")


class EffectiveMemoryProviderPublic(BaseModel):
    """The provider a level ends up on, which level chose it, and why it cannot serve, where it cannot."""

    kind: MemoryProviderKind = Field(description="builtin: Otari's own memory; external: a connected provider.")
    provider_id: uuid.UUID | None
    name: str
    type: str | None
    routing_locality: MemoryProviderLocality | None = Field(description="Null for Otari's own memory.")
    capabilities: list[MemoryCapability]
    source: MemoryProviderSource = Field(description="The level whose choice this is.")
    available: bool
    unavailable_reason: MemoryProviderUnavailableReason | None = Field(
        description="Why memory is off while this provider is selected. Nothing moves to another provider."
    )
    workspace_choice_ignored: bool = Field(
        description="The workspace chose its own provider, and its organization no longer lets it."
    )


class MemoryProviderOptionPublic(BaseModel):
    """A provider a level may choose, and whether its organization's localities allow it."""

    kind: MemoryProviderKind
    provider_id: uuid.UUID | None
    name: str
    type: str | None
    routing_locality: MemoryProviderLocality | None
    capabilities: list[MemoryCapability]
    allowed: bool
    organization_owned: bool = Field(
        default=False, description="Connected by the organization itself rather than the deployment."
    )


class OrganizationMemoryProviderPublic(BaseModel):
    """The memory provider an organization's workspaces use, and how far they may choose for themselves."""

    organization_id: uuid.UUID
    mode: MemoryProviderMode = Field(
        description="inherit: the deployment's default; builtin: Otari's own memory; external: provider_id."
    )
    provider_id: uuid.UUID | None
    workspaces_choose_provider: bool = Field(description="Whether a workspace may pick a provider of its own.")
    allowed_localities: list[MemoryProviderLocality] | None = Field(
        description="The localities a provider must declare to serve the organization; null allows every one."
    )
    deployment_default: MemoryProviderOptionPublic = Field(description="What inherit uses.")
    options: list[MemoryProviderOptionPublic] = Field(description="Otari's own memory first, then each provider on.")
    effective: EffectiveMemoryProviderPublic


class OrganizationMemoryProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: MemoryProviderMode
    provider_id: uuid.UUID | None = Field(default=None, description="Required with external, ignored otherwise.")
    workspaces_choose_provider: bool = False
    allowed_localities: list[MemoryProviderLocality] | None = Field(default=None, min_length=1, max_length=3)
    moves: MemoryProviderMoves | None = Field(
        default=None,
        description="Confirms a change that moves workspaces to another memory provider: all moves every one; "
        "keep_existing moves only those holding no memory yet and pins the others to the provider they use now. "
        "Required, after previewing the impact, whenever the change moves any; ignored otherwise.",
    )

    @model_validator(mode="after")
    def _external_names_one(self) -> Self:
        if self.mode == "external" and self.provider_id is None:
            raise ValueError("provider_id is required with external")
        return self


class MemoryProviderDefaultImpactRequest(BaseModel):
    """The deployment default a preview asks about: a connected provider, or null for Otari's own memory."""

    model_config = ConfigDict(extra="forbid")

    provider_id: uuid.UUID | None


class MemoryProviderMoveGroupPublic(BaseModel):
    """Workspaces a change moves from one provider to another, or whose memory it stops."""

    from_name: str
    from_provider_id: uuid.UUID | None = Field(description="Null for Otari's own memory.")
    to_name: str
    to_provider_id: uuid.UUID | None = Field(description="Null for Otari's own memory.")
    stops: bool = Field(description="The provider they would be on cannot serve, so their memory stops.")
    workspaces: int
    workspaces_with_memory: int


class MemoryProviderImpactPublic(BaseModel):
    """What a change to the deployment's default or an organization's provider does to the workspaces below it.

    Counts the workspaces that set up memory. One that holds memory keeps it with the provider it was written to;
    applying the change with keep_existing pins those where they are.
    """

    organizations: int = Field(description="Organizations whose provider, or some of whose workspaces', changes.")
    organizations_with_memory: int = Field(description="Of those, the ones with a workspace that holds memory.")
    workspaces: int = Field(description="Workspaces that would switch to another provider.")
    workspaces_with_memory: int = Field(description="Of those, the ones that already hold memory.")
    workspaces_stopping: int = Field(description="Workspaces whose memory would stop, on a provider that cannot serve.")
    groups: list[MemoryProviderMoveGroupPublic]
    requires_confirmation: bool = Field(description="Whether applying the change needs moves set.")


class WorkspaceMemoryProviderPublic(BaseModel):
    """The memory provider a workspace runs on, what it may choose among, and its settings for that provider."""

    workspace_id: uuid.UUID
    mode: MemoryProviderMode = Field(
        description="inherit: its organization's; builtin: Otari's own memory; external: provider_id."
    )
    provider_id: uuid.UUID | None
    may_choose: bool = Field(description="Whether its organization lets it choose a provider of its own.")
    pinned: bool = Field(
        description="Kept on its provider when a change above it would have moved it, whatever the organization "
        "lets it choose; choosing again, inherit included, ends it."
    )
    organization_provider: EffectiveMemoryProviderPublic = Field(description="What inherit uses.")
    options: list[MemoryProviderOptionPublic]
    effective: EffectiveMemoryProviderPublic
    settings: dict[str, ProviderSettingValue] = Field(
        description="The effective provider's own settings, defaults filled in; empty for Otari's own memory."
    )
    settings_fields: list[MemoryProviderSettingFieldPublic]
    supported_switches: dict[str, bool] = Field(
        description="Each memory switch that depends on the provider, and whether the effective one takes it. "
        "A switch it does not take keeps its value and cannot be changed."
    )


class WorkspaceMemoryProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: MemoryProviderMode
    provider_id: uuid.UUID | None = Field(default=None, description="Required with external, ignored otherwise.")
    settings: dict[str, ProviderSettingValue] = Field(
        default_factory=dict,
        max_length=PROVIDER_SETTINGS_MAX,
        description="Settings for the provider the workspace runs on after this change. A setting left out "
        "keeps its default.",
    )

    @model_validator(mode="after")
    def _external_names_one(self) -> Self:
        if self.mode == "external" and self.provider_id is None:
            raise ValueError("provider_id is required with external")
        return self
