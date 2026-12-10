"""ORM tables for agent memory: a workspace's data keys, its entries, the proposals in front of them, and their use.

An entry is what agents recall; a proposal is what an agent offered, which the
consolidator turns into an entry or drops; a tombstone is what is kept of a
forgotten entry, so the same fact does not come straight back. Each keeps its
text, or its embedding, sealed under a data key of the workspace's own
(``memory_keys``), so nothing an agent wrote is readable from the database
without the deployment's content key.

Every row names its workspace, and on PostgreSQL each table but the settings is
under row-level security keyed on ``otari.memory_workspace``, so a query that
forgets its workspace filter reads nothing rather than another tenant's rows.
"""

import uuid
from datetime import UTC, datetime
from typing import Any, Final, Literal, get_args

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from gateway.models.base import Base, UtcDateTime

# Longest id of a memory provider an experiment names.
PROVIDER_ID_MAX_LENGTH: Final = 64

MemoryScope = Literal["workspace", "member"]
MemoryKind = Literal["fact", "decision", "procedure"]
MemoryStatus = Literal["active", "superseded", "retired", "quarantined"]
MemoryTrust = Literal["reviewed", "agent", "external"]
MemorySignalKind = Literal["confirm", "flag"]
MemoryWritePolicy = Literal["auto", "review"]
MemoryProposalState = Literal["pending", "review"]
# Which memory provider a level uses: what the level above it uses, Otari's own memory, or a stored provider.
MemoryProviderMode = Literal["inherit", "builtin", "external"]
# Where a memory provider keeps what it is given, as the operator declares it; routing's vocabulary.
MemoryProviderLocality = Literal["local", "private", "cloud"]
# Why the consolidator left a proposal for an admin: the workspace's review policy, a contradiction with an entry,
# an agent's change to an entry an admin reviewed, a block mandate that flagged it, a model or a mandate that could
# not run, pass after pass, a fact the workspace forgot, or evidence older than the entry it would replace.
MemoryReviewReason = Literal[
    "policy",
    "conflict",
    "higher_trust",
    "guardrail",
    "model",
    "guardrail_unavailable",
    "forgotten",
    "older_than_target",
]
# A call Otari makes to a memory provider it does not run, and what became of it, as its usage row names them.
MemoryProviderOperation = Literal["recall", "search", "get", "add", "forget", "confirm", "flag", "erase"]
MemoryProviderCallOutcome = Literal[
    "ok", "pending", "held", "not_found", "unsupported", "timeout", "error", "cancelled", "over_budget"
]

MEMORY_SCOPES: Final = get_args(MemoryScope)
MEMORY_KINDS: Final = get_args(MemoryKind)
MEMORY_STATUSES: Final = get_args(MemoryStatus)
MEMORY_TRUST_LEVELS: Final = get_args(MemoryTrust)
MEMORY_SIGNAL_KINDS: Final = get_args(MemorySignalKind)
MEMORY_WRITE_POLICIES: Final = get_args(MemoryWritePolicy)
MEMORY_PROPOSAL_STATES: Final = get_args(MemoryProposalState)
MEMORY_REVIEW_REASONS: Final = get_args(MemoryReviewReason)
MEMORY_PROVIDER_MODES: Final = get_args(MemoryProviderMode)
MEMORY_PROVIDER_LOCALITIES: Final = get_args(MemoryProviderLocality)
MEMORY_PROVIDER_OPERATIONS: Final = get_args(MemoryProviderOperation)
MEMORY_PROVIDER_CALL_OUTCOMES: Final = get_args(MemoryProviderCallOutcome)
# The outcomes in which the provider answered, which a rate prices: ``not_found`` is an answer too.
MEMORY_PROVIDER_BILLED_OUTCOMES: Final[tuple[MemoryProviderCallOutcome, ...]] = ("ok", "pending", "held", "not_found")

# Who wrote a row and how: kept as it was, so provenance outlives the key and the session.
SOURCE_MAX_LENGTH: Final = 255
MODEL_NAME_MAX_LENGTH: Final = 255
FLAG_REASON_MAX_LENGTH: Final = 500


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


# A member entry belongs to one member, and only a member entry has an owner.
_OWNER_MATCHES_SCOPE = "(scope = 'member') = (owner_user_id IS NOT NULL)"
# A level names a stored provider exactly when it chose one.
_PROVIDER_MATCHES_MODE = "(provider_mode = 'external') = (provider_id IS NOT NULL)"

# Unique over the default provider, so a second one cannot be. Named so the repository can tell this refusal apart.
MEMORY_PROVIDER_DEFAULT_INDEX = "uq_memory_providers_default"
MEMORY_PROVIDER_DEPLOYMENT_NAME_INDEX = "uq_memory_providers_deployment_name"
MEMORY_PROVIDER_ORGANIZATION_NAME_INDEX = "uq_memory_providers_organization_name"
MEMORY_PROVIDER_OWNED_DEFAULT_CHECK = "check_memory_providers_owned_not_default"
MEMORY_PROVIDER_NAME_MAX_LENGTH: Final = 64
MEMORY_PROVIDER_TYPE_MAX_LENGTH: Final = 32
# The most an operator may say one call to a provider costs, in USD, so a typo cannot book a fortune per recall.
MEMORY_PROVIDER_MAX_CALL_PRICE: Final = 100


class MemoryProvider(Base):
    """Another company's memory service, connected by the deployment or by one organization for itself.

    Otari's own memory is always there and is no row. The key is stored encrypted (``secret_box``) and read back
    in one place, when the provider is selected for a call. ``capabilities`` is what the provider declared when it
    was last asked; until it answers, the type's defaults. ``organization_id`` is None for the deployment's, which
    every organization may choose; one an organization connected only it and its workspaces see, and it is never
    the default. A name is unique among the deployment's, and among each organization's.
    """

    __tablename__ = "memory_providers"
    __table_args__ = (
        CheckConstraint(
            _one_of("routing_locality", MEMORY_PROVIDER_LOCALITIES), name="check_memory_providers_locality"
        ),
        CheckConstraint("organization_id IS NULL OR NOT is_default", name=MEMORY_PROVIDER_OWNED_DEFAULT_CHECK),
        Index(
            MEMORY_PROVIDER_DEFAULT_INDEX,
            "is_default",
            unique=True,
            # Both dialects, or SQLite builds a full unique index and admits one row that is not the default.
            sqlite_where=text("is_default"),
            postgresql_where=text("is_default"),
        ),
        Index(
            MEMORY_PROVIDER_DEPLOYMENT_NAME_INDEX,
            "name",
            unique=True,
            sqlite_where=text("organization_id IS NULL"),
            postgresql_where=text("organization_id IS NULL"),
        ),
        Index(
            MEMORY_PROVIDER_ORGANIZATION_NAME_INDEX,
            "organization_id",
            "name",
            unique=True,
            sqlite_where=text("organization_id IS NOT NULL"),
            postgresql_where=text("organization_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(MEMORY_PROVIDER_NAME_MAX_LENGTH))
    # The registered provider type that builds its backend, such as ``everos``; fixed once stored.
    type: Mapped[str] = mapped_column(String(MEMORY_PROVIDER_TYPE_MAX_LENGTH))
    api_base: Mapped[str | None] = mapped_column(String(1024))
    encrypted_api_key: Mapped[str | None] = mapped_column(Text)
    api_key_last4: Mapped[str | None] = mapped_column(String(4))
    routing_locality: Mapped[MemoryProviderLocality] = mapped_column(String(16))
    enabled: Mapped[bool] = mapped_column(default=True, server_default=true())
    # What every level that inherits uses; with none, Otari's own memory.
    is_default: Mapped[bool] = mapped_column(default=False, server_default=false())
    capabilities: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # What the operator configured beyond the address and key, as its type checked it; None where the type takes none.
    options: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # What the operator says one call costs, in USD as decimal strings: ``per_call`` for every operation and
    # ``per_operation`` by operation name. None is no rate: its calls are counted and timed, never priced.
    call_pricing: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # When the provider last answered with its capabilities; None while it never has.
    capabilities_checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now(), onupdate=lambda: datetime.now(UTC)
    )


class MemoryKey(Base):
    """One data key of a workspace, wrapped by the deployment's content key.

    New entries are sealed under the workspace's newest key until it is older than
    ``memory_key_rotation_days``. A key is never changed or deleted on its own: it
    goes with its workspace, and until then it opens what it sealed.
    """

    __tablename__ = "memory_keys"
    __table_args__ = (Index("ix_memory_keys_workspace_created_at", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"))
    # Which ``ContentKeyPort`` wrapper made it, so the same one opens it.
    wrapper: Mapped[str] = mapped_column(String(16))
    wrapped: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )


class MemoryEntry(Base):
    """One version of something agents recall.

    A change writes a new version that names the one it replaces, which becomes
    ``superseded``, so every version says why the memory says what it says until
    retention removes it.
    """

    __tablename__ = "memory_entries"
    __table_args__ = (
        CheckConstraint(_one_of("scope", MEMORY_SCOPES), name="check_memory_entries_scope"),
        CheckConstraint(_one_of("kind", MEMORY_KINDS), name="check_memory_entries_kind"),
        CheckConstraint(_one_of("status", MEMORY_STATUSES), name="check_memory_entries_status"),
        CheckConstraint(_one_of("trust", MEMORY_TRUST_LEVELS), name="check_memory_entries_trust"),
        CheckConstraint(_OWNER_MATCHES_SCOPE, name="check_memory_entries_owner"),
        CheckConstraint("version > 0", name="check_memory_entries_version"),
        # What a search opens: the workspace's active entries.
        Index("ix_memory_entries_workspace_status", "workspace_id", "status"),
        # A member's own entries, for their page and their erasure.
        Index(
            "ix_memory_entries_workspace_owner",
            "workspace_id",
            "owner_user_id",
            postgresql_where=text("owner_user_id IS NOT NULL"),
            sqlite_where=text("owner_user_id IS NOT NULL"),
        ),
        # Retention's sweep: the entries nobody has used for longest.
        Index("ix_memory_entries_workspace_last_used_at", "workspace_id", "last_used_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"))
    scope: Mapped[MemoryScope] = mapped_column(String(16))
    # Set on member entries only; deleting the member deletes them.
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("user.id", ondelete="CASCADE"))
    # Who proposed it. A workspace entry outlives its author, with the author cleared.
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("user.id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[MemoryKind] = mapped_column(String(16))
    status: Mapped[MemoryStatus] = mapped_column(String(16), default="active", server_default="active")
    trust: Mapped[MemoryTrust] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(default=1, server_default="1")
    # The version this one replaced. Cleared, not cascaded, when that version is deleted.
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("memory_entries.id", ondelete="SET NULL"), index=True
    )
    key_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("memory_keys.id", ondelete="RESTRICT"), index=True)
    content_sealed: Mapped[str] = mapped_column(Text)
    embedding_sealed: Mapped[str | None] = mapped_column(Text)
    # Search compares only vectors one model made, so a change of model leaves older ones out.
    embedding_model: Mapped[str | None] = mapped_column(String(MODEL_NAME_MAX_LENGTH))
    confidence: Mapped[float] = mapped_column(Float)
    confirmations: Mapped[int] = mapped_column(default=0, server_default="0")
    flags: Mapped[int] = mapped_column(default=0, server_default="0")
    # Provenance: the key, session and model the proposal came through. No foreign key, so it outlives them.
    source_api_key_id: Mapped[str | None] = mapped_column(String(SOURCE_MAX_LENGTH))
    source_session_id: Mapped[str | None] = mapped_column(String(SOURCE_MAX_LENGTH))
    source_model: Mapped[str | None] = mapped_column(String(MODEL_NAME_MAX_LENGTH))
    use_count: Mapped[int] = mapped_column(default=0, server_default="0")
    last_used_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )
    # When the evidence was observed: when the agent proposed it, not when the consolidator kept it.
    observed_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now(), onupdate=lambda: datetime.now(UTC)
    )


class MemoryProposal(Base):
    """What an agent offered memory, waiting for the consolidator or an admin.

    Deleted as soon as it is decided, so it holds content only as long as the
    decision takes.
    """

    __tablename__ = "memory_proposals"
    __table_args__ = (
        CheckConstraint(_one_of("scope", MEMORY_SCOPES), name="check_memory_proposals_scope"),
        CheckConstraint(_one_of("kind", MEMORY_KINDS), name="check_memory_proposals_kind"),
        CheckConstraint(_one_of("trust", MEMORY_TRUST_LEVELS), name="check_memory_proposals_trust"),
        CheckConstraint(_one_of("state", MEMORY_PROPOSAL_STATES), name="check_memory_proposals_state"),
        CheckConstraint(_OWNER_MATCHES_SCOPE, name="check_memory_proposals_owner"),
        # The consolidator takes the oldest pending proposals first.
        Index("ix_memory_proposals_state_created_at", "state", "created_at"),
        Index("ix_memory_proposals_workspace_state", "workspace_id", "state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"))
    scope: Mapped[MemoryScope] = mapped_column(String(16))
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("user.id", ondelete="CASCADE"), index=True)
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[MemoryKind] = mapped_column(String(16))
    trust: Mapped[MemoryTrust] = mapped_column(String(16))
    state: Mapped[MemoryProposalState] = mapped_column(String(16), default="pending", server_default="pending")
    key_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("memory_keys.id", ondelete="RESTRICT"), index=True)
    content_sealed: Mapped[str] = mapped_column(Text)
    # Why a proposal waits for an admin, in the consolidator's words: a reason code and, after a colon, the id of the
    # entry it would change where the consolidator names one (``conflict:<entry id>``); never content. Kept once an
    # admin approves it, so the consolidator applies it over the entry the admin saw.
    review_reason: Mapped[str | None] = mapped_column(String(64))
    source_api_key_id: Mapped[str | None] = mapped_column(String(SOURCE_MAX_LENGTH))
    source_session_id: Mapped[str | None] = mapped_column(String(SOURCE_MAX_LENGTH))
    source_model: Mapped[str | None] = mapped_column(String(MODEL_NAME_MAX_LENGTH))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    # When the agent proposed it, which the entry it becomes keeps.
    observed_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )


class MemoryTombstone(Base):
    """What is kept of a forgotten entry version until it expires, never its text.

    Its embedding, sealed, and for an item another memory service kept, a keyed hash of its normalized text
    (``text_hash``, an HMAC under the workspace data key ``key_id`` names). A proposal this alike to it, or with
    the same text, is not kept silently: a shared one waits for an admin, and a member's own is dropped. Erasing
    the workspace deletes it, and so does the sweep once ``expires_at`` passes.
    """

    __tablename__ = "memory_tombstones"
    __table_args__ = (
        CheckConstraint(_one_of("scope", MEMORY_SCOPES), name="check_memory_tombstones_scope"),
        CheckConstraint(_OWNER_MATCHES_SCOPE, name="check_memory_tombstones_owner"),
        CheckConstraint(
            "(embedding_sealed IS NULL) = (embedding_model IS NULL)", name="check_memory_tombstones_embedding"
        ),
        CheckConstraint("embedding_sealed IS NOT NULL OR text_hash IS NOT NULL", name="check_memory_tombstones_kept"),
        # What the consolidator compares a proposal with: the live tombstones of its scope.
        Index("ix_memory_tombstones_workspace_scope", "workspace_id", "scope"),
        # The sweep: the tombstones past their expiry.
        Index("ix_memory_tombstones_workspace_expires_at", "workspace_id", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"))
    scope: Mapped[MemoryScope] = mapped_column(String(16))
    # Set on member tombstones only; deleting the member deletes them.
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("user.id", ondelete="CASCADE"), index=True)
    key_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("memory_keys.id", ondelete="RESTRICT"), index=True)
    embedding_sealed: Mapped[str | None] = mapped_column(Text)
    embedding_model: Mapped[str | None] = mapped_column(String(MODEL_NAME_MAX_LENGTH))
    text_hash: Mapped[str | None] = mapped_column(String(64))
    forgotten_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())


class MemorySignal(Base):
    """One member's word on an entry: it held up in use, or it is wrong or stale.

    One row per member and entry, so a member's latest word replaces their last
    and no one agent can move an entry's confidence alone.
    """

    __tablename__ = "memory_signals"
    __table_args__ = (
        CheckConstraint(_one_of("signal", MEMORY_SIGNAL_KINDS), name="check_memory_signals_signal"),
        UniqueConstraint("entry_id", "user_id", name="uq_memory_signals_entry_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"), index=True)
    # No index of its own: the unique constraint starts with it.
    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("memory_entries.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("user.id", ondelete="CASCADE"), index=True)
    signal: Mapped[MemorySignalKind] = mapped_column(String(16))
    # A reason code a flag gives, from a closed list the tool offers; never free text.
    reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )


class MemoryRead(Base):
    """One recall: who read which entries, and when. It keeps no content.

    Names the entries with no foreign key, so the record outlives them, as an
    access record should. It goes with its workspace.
    """

    __tablename__ = "memory_reads"
    __table_args__ = (Index("ix_memory_reads_workspace_read_at", "workspace_id", "read_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"))
    reader_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("user.id", ondelete="SET NULL"), index=True
    )
    api_key_id: Mapped[str | None] = mapped_column(String(SOURCE_MAX_LENGTH))
    tool: Mapped[str] = mapped_column(String(64))
    entry_ids: Mapped[list[Any]] = mapped_column(JSON)
    read_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )


class MemoryProviderEvent(Base):
    """One call a session's memory provider answered during an experiment: its arm, outcome and latency.

    Kept only while an experiment runs and only for sessions in an arm, so the report can set the providers'
    activity side by side. It keeps no content, only counts, and goes with its workspace.
    """

    __tablename__ = "memory_provider_events"
    __table_args__ = (Index("ix_memory_provider_events_workspace_created_at", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("workspace.id", ondelete="CASCADE"))
    arm: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(PROVIDER_ID_MAX_LENGTH))
    operation: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str] = mapped_column(String(16))
    results: Mapped[int | None] = mapped_column()
    write_state: Mapped[str | None] = mapped_column(String(16))
    latency_ms: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )


class MemoryOrganizationSettings(Base):
    """An organization's memory switch. No row is the default: memory off in every workspace of it.

    Memory runs in a workspace only while the deployment, its organization and the workspace all have it on,
    so an organization's owners can stop it in every workspace at once.
    """

    __tablename__ = "memory_organization_settings"
    __table_args__ = (
        CheckConstraint(
            _one_of("provider_mode", MEMORY_PROVIDER_MODES), name="check_memory_organization_settings_provider_mode"
        ),
        CheckConstraint(_PROVIDER_MATCHES_MODE, name="check_memory_organization_settings_provider"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organization.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    # The provider the organization's workspaces use; ``inherit`` is the deployment's default.
    provider_mode: Mapped[MemoryProviderMode] = mapped_column(String(16), default="inherit", server_default="inherit")
    # Restricted, not cascaded: a provider some level chose is not removed from under it.
    provider_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("memory_providers.id", ondelete="RESTRICT"), index=True
    )
    # Whether a workspace may choose a provider of its own among those the organization allows.
    workspaces_choose_provider: Mapped[bool] = mapped_column(default=False, server_default=false())
    # The localities a provider must declare to serve the organization; None allows every one.
    allowed_localities: Mapped[list[str] | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now(), onupdate=lambda: datetime.now(UTC)
    )


class MemoryWorkspaceSettings(Base):
    """A workspace's memory switches. No row is the default: memory off."""

    __tablename__ = "memory_workspace_settings"
    __table_args__ = (
        CheckConstraint(_one_of("write_policy", MEMORY_WRITE_POLICIES), name="check_memory_settings_write_policy"),
        CheckConstraint("retention_days IS NULL OR retention_days > 0", name="check_memory_settings_retention"),
        CheckConstraint("recall_min_similarity BETWEEN 0.3 AND 0.99", name="check_memory_settings_recall_similarity"),
        CheckConstraint("recall_max_entries BETWEEN 1 AND 5", name="check_memory_settings_recall_entries"),
        CheckConstraint("recall_min_relevance BETWEEN 0.05 AND 0.99", name="check_memory_settings_recall_relevance"),
        CheckConstraint(
            "recall_rerank_skip_similarity IS NULL OR recall_rerank_skip_similarity BETWEEN 0.3 AND 0.99",
            name="check_memory_settings_rerank_skip",
        ),
        CheckConstraint("experiment_holdout_percent BETWEEN 0 AND 50", name="check_memory_settings_experiment_holdout"),
        CheckConstraint(
            "(experiment_challenger_provider IS NULL) = (experiment_baseline_provider IS NULL)",
            name="check_memory_settings_experiment_providers",
        ),
        CheckConstraint(
            "experiment_challenger_provider IS NULL OR experiment_challenger_provider <> experiment_baseline_provider",
            name="check_memory_settings_experiment_providers_differ",
        ),
        CheckConstraint("tombstone_days BETWEEN 1 AND 3650", name="check_memory_settings_tombstone_days"),
        CheckConstraint(_one_of("provider_mode", MEMORY_PROVIDER_MODES), name="check_memory_settings_provider_mode"),
        CheckConstraint(_PROVIDER_MATCHES_MODE, name="check_memory_settings_provider"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("workspace.id", ondelete="CASCADE"), primary_key=True
    )
    # The workspace's organization, kept beside its switches so memory reads the organization's switch
    # without reaching into tenancy's tables.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Member entries come with ``enabled``; the shared workspace memory is a second switch.
    workspace_scope_enabled: Mapped[bool] = mapped_column(default=False, server_default=false())
    write_policy: Mapped[MemoryWritePolicy] = mapped_column(String(16), default="review", server_default="review")
    # Offer memory's tools to every request a member sends through the gateway, not only to one that asks.
    offer_to_every_request: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Leave entries whose evidence came from outside (a web page, a fetched file, a third-party tool) out of recall.
    hide_external: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Null keeps the deployment's ``memory_retention_days``.
    retention_days: Mapped[int | None] = mapped_column()
    # Search memory for each request's newest user turn and hand the model what is alike enough, with no tool call.
    auto_recall: Mapped[bool] = mapped_column(default=False, server_default=false())
    recall_min_similarity: Mapped[float] = mapped_column(default=0.65, server_default="0.65")
    recall_max_entries: Mapped[int] = mapped_column(default=3, server_default="3")
    # Have the deployment's rerank model score the entries most alike to the turn, and hand over only those that
    # reach ``recall_min_relevance``; the similarity floor then no longer applies.
    recall_rerank: Mapped[bool] = mapped_column(default=False, server_default=false())
    recall_min_relevance: Mapped[float] = mapped_column(default=0.8, server_default="0.8")
    # Where the most alike entry is at least this alike, hand over by similarity without the rerank model's call.
    # Null checks every turn.
    recall_rerank_skip_similarity: Mapped[float | None] = mapped_column()
    # The share of sessions the last experiment served without memory, to measure what it saves; zero is none ever.
    experiment_holdout_percent: Mapped[int] = mapped_column(default=0, server_default="0")
    # When it began, which deals the sessions, and when it stopped; it runs while it has begun and not stopped.
    # Both are kept once it stops, so its results still read until another begins.
    experiment_started_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    experiment_ended_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    # A provider comparison names the provider arm A was served by when it began and the one arm B is served by,
    # both opaque ids the resolver understands. Null for a memory-vs-none experiment, whose holdout is then above 0.
    experiment_baseline_provider: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_LENGTH))
    experiment_challenger_provider: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_LENGTH))
    # Days a forgotten entry's tombstone keeps the same fact from coming back unreviewed.
    tombstone_days: Mapped[int] = mapped_column(default=90, server_default="90")
    # The workspace's own provider, chosen where its organization lets it; ``inherit`` is the organization's.
    provider_mode: Mapped[MemoryProviderMode] = mapped_column(String(16), default="inherit", server_default="inherit")
    provider_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("memory_providers.id", ondelete="RESTRICT"), index=True
    )
    # Each stored provider's own settings as the workspace chose them, by provider id; None is none chosen.
    provider_settings: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Kept on its provider when a change above it would have moved it: the choice holds whether or not the
    # organization lets workspaces choose, until the workspace's managers choose again.
    provider_pinned: Mapped[bool] = mapped_column(default=False, server_default=false())
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), server_default=func.now(), onupdate=lambda: datetime.now(UTC)
    )
