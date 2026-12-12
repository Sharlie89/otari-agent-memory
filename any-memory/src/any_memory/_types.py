"""The provider-neutral types any_memory takes and returns.

They mirror the operations of agent memory, not any one provider's model. A
field a provider does not keep is ``None``.
"""

from collections.abc import Mapping
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ItemKind = Literal["fact", "decision", "procedure"]
ItemScope = Literal["workspace", "member"]
FlagReason = Literal["wrong", "stale", "duplicate", "unsafe"]
WriteState = Literal["accepted", "pending", "held"]


class Capability(StrEnum):
    """What a provider can do beyond recall, search, get, add, forget and erase, which every provider must."""

    MEMBER_SCOPE = "member_scope"
    FEEDBACK = "feedback"
    HISTORY = "history"
    SEARCH_FILTERS = "search_filters"
    REVIEW = "review"
    TOMBSTONES = "tombstones"
    CONSOLIDATION = "consolidation"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Context(_Frozen):
    """Who a call is for. The host fills it from what it authorized; an agent never does."""

    workspace_id: str
    organization_id: str | None = None
    member_id: str | None = None
    session_id: str | None = None
    model: str | None = None
    manages_workspace: bool = False
    """Whether the member manages the workspace, which lets them forget a workspace item someone else wrote."""
    shares: bool = True
    """Whether the workspace scope is on: off, a provider serves the member's own items only."""
    settings: Mapping[str, Any] = Field(default_factory=dict)


class Item(_Frozen):
    """One item of memory as a provider returns it."""

    id: str
    text: str
    kind: ItemKind = "fact"
    scope: ItemScope = "workspace"
    observed_on: date | None = None
    confidence: float | None = None
    relevance: float | None = None
    trust: str | None = None
    version: int | None = None
    recorded_at: datetime | None = None
    """When this version was recorded, which ``SearchFilters.since`` and ``until`` read."""


class ItemWithHistory(_Frozen):
    """An item and the versions it replaced, newest first."""

    item: Item
    versions: tuple[Item, ...] = ()


class Write(_Frozen):
    """What an agent offers memory."""

    text: str
    kind: ItemKind
    scope: ItemScope
    external: bool
    observed_at: datetime
    idempotency_key: str | None = None
    """Names one logical write, a UUID; sent as the call's ``Idempotency-Key``, so a repeat is kept once."""


class Receipt(_Frozen):
    """What became of a write."""

    state: WriteState
    id: str | None = None


class FeedbackReceipt(_Frozen):
    """What a confirm or flag left the item at, where the provider says."""

    confidence: float | None = None
    status: str | None = None
    """``active`` while the item is recalled, ``quarantined`` once it was taken out of recall."""


class SearchFilters(_Frozen):
    """What a search is narrowed to; honored only by a provider declaring ``search_filters``."""

    kinds: frozenset[ItemKind] | None = None
    since: datetime | None = None
    until: datetime | None = None


class ProviderMetadata(_Frozen):
    """What a host needs to know about a provider before it calls it."""

    name: str
    description: str
    requires_api_key: bool
    capabilities: frozenset[Capability] | None
    """What the provider always declares, or ``None`` where it tells at run time (``GET /v1/capabilities``)."""
    settings: tuple[str, ...] = ()
    """The provider's own settings, under their names."""
