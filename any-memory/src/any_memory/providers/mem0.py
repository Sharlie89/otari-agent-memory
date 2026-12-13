"""Mem0 Platform (mem0.ai) as a memory provider, through its REST API.

Read from the API reference at docs.mem0.ai on 2026-12-11 (v3 add and search,
v1 get, delete, delete by filter and feedback). Mem0 bills by plan, with a free
tier, by memories kept and retrieval calls; Otari meters each call at the
operator's rate.

How Otari's model maps onto Mem0's:

* The workspace is the Mem0 ``app_id``. Every memory Otari writes carries it,
  every search filters on it, and ``erase`` deletes by it.
* The owner is the Mem0 ``user_id``, named inside the workspace:
  ``<workspace>:<member>`` for a member's own memory and
  ``<workspace>:workspace`` for the workspace's. A search filters on both the
  ``app_id`` and the ``user_id``, so neither alone keeps workspaces apart.
* ``add`` posts the text as one user message to ``/v3/memories/add/``, which
  always extracts asynchronously: it answers an event id and ``PENDING`` at once,
  so the receipt is ``pending`` with no item id. ``timestamp`` backdates the
  memory to when its evidence was observed, and ``metadata`` keeps the Otari
  kind and whether the text came from outside, which Mem0 does not.
* ``recall`` and ``search`` ask ``/v3/memories/search/`` once per owner the
  member may see and merge by score. ``recall`` ignores the earlier turns.
* ``get``, ``forget``, ``confirm`` and ``flag`` read the memory first and treat
  one outside the workspace, or of an owner the member may not see, as not
  found. Mem0 keeps no author, so only a member who manages the workspace
  forgets a workspace memory.
* ``confirm`` and ``flag`` are Mem0's feedback: ``POSITIVE`` for a confirm,
  ``VERY_NEGATIVE`` for an unsafe flag and ``NEGATIVE`` for the rest, with the
  reason as ``feedback_reason``. Mem0 says what it learns from it, not what it
  left the item at, so the receipt is None.

Mem0 has no review, tombstones or idempotency keys, and its v3 extraction only
adds, so no item carries the versions it replaced. Search filters are not
declared: Mem0 can narrow by date, but not by the Otari kind it keeps in
metadata. The API key travels as ``Authorization: Token <key>``.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, ClassVar, get_args

import httpx

from any_memory._api import AnyMemory
from any_memory._errors import ItemNotFoundError, ProviderError, safe_tag
from any_memory._types import (
    Capability,
    Context,
    FeedbackReceipt,
    FlagReason,
    Item,
    ItemKind,
    ItemScope,
    ItemWithHistory,
    ProviderMetadata,
    Receipt,
    SearchFilters,
    Write,
)

_KINDS: frozenset[str] = frozenset(get_args(ItemKind))
_KIND_KEY = "otari_kind"
_EXTERNAL_KEY = "otari_external"
_WORKSPACE_OWNER = "workspace"
_RUNNING = frozenset({"PENDING", "RUNNING"})


class Mem0Provider(AnyMemory):
    """The Mem0 Platform, over its REST API."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="mem0",
        description="Mem0 Platform, a hosted memory service, over its REST API",
        requires_api_key=True,
        capabilities=frozenset({Capability.MEMBER_SCOPE, Capability.FEEDBACK}),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self._declared is None:
            self._declared = self.METADATA.capabilities

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """What the metadata declares, once ``GET /v1/ping/`` takes the key."""
        await self._call("GET", "/v1/ping/")
        return self.METADATA.capabilities or frozenset()

    async def _call(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> Any:
        """The JSON Mem0 answers; a 404 is ``ItemNotFoundError``, any other error a ``ProviderError``."""
        name = self.METADATA.name
        headers = {"Accept": "application/json", "Authorization": f"Token {self._api_key}"}
        response = await self._http.request(
            method, f"{self._api_base}{path}", headers=headers, json=json, params=params
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code == httpx.codes.NOT_FOUND:
            raise ItemNotFoundError(name, 404, "not_found")
        if not response.is_success:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise ProviderError(name, response.status_code, safe_tag(error) or f"http_{response.status_code}")
        if not isinstance(payload, dict | list):
            raise ProviderError(name, response.status_code, "invalid_response")
        return payload

    @staticmethod
    def _owner(ctx: Context, scope: ItemScope) -> str:
        return f"{ctx.workspace_id}:{ctx.member_id if scope == 'member' else _WORKSPACE_OWNER}"

    def _owners(self, ctx: Context) -> list[tuple[str, ItemScope]]:
        """The owners the member may read: their own, then the workspace's where it is shared."""
        owners: list[tuple[str, ItemScope]] = []
        if ctx.member_id is not None:
            owners.append((self._owner(ctx, "member"), "member"))
        if ctx.shares or ctx.member_id is None:
            owners.append((self._owner(ctx, "workspace"), "workspace"))
        return owners

    def _item(self, memory: Mapping[str, Any], scope: ItemScope) -> Item:
        try:
            created = _timestamp(memory["created_at"])
            updated = _timestamp(memory.get("updated_at")) or created
            metadata = memory.get("metadata") or {}
            kind = metadata.get(_KIND_KEY) if isinstance(metadata, dict) else None
            score = memory.get("score")
            memory_id, text = memory["id"], memory["memory"]
            if not isinstance(memory_id, str) or not isinstance(text, str) or created is None:
                raise TypeError
            return Item(
                id=memory_id,
                text=text,
                kind=kind if kind in _KINDS else "fact",
                scope=scope,
                observed_on=_date(created),
                recorded_at=updated,
                relevance=None if score is None else min(max(float(score), 0.0), 1.0),
            )
        except (KeyError, TypeError, ValueError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    async def _query(self, ctx: Context, query: str, limit: int) -> list[Item]:
        found: list[Item] = []
        for owner, scope in self._owners(ctx):
            body = {
                "query": query,
                "filters": {"AND": [{"app_id": ctx.workspace_id}, {"user_id": owner}]},
                "top_k": max(1, min(limit, 1000)),
            }
            payload = await self._call("POST", "/v3/memories/search/", json=body)
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list) or not all(isinstance(result, dict) for result in results):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            found.extend(self._item(result, scope) for result in results)
        return sorted(found, key=lambda item: item.relevance or 0.0, reverse=True)

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        return await self._query(ctx, turn, limit)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        return await self._query(ctx, query, limit)

    async def _owned(self, ctx: Context, item_id: str) -> Item:
        """The memory, when it is in the workspace and of an owner the member may see; else not found."""
        name = self.METADATA.name
        try:
            memory = await self._call("GET", f"/v1/memories/{item_id}/")
        except ProviderError as error:
            # Mem0 answers 400 to an id that is not a UUID, which no memory has.
            if error.status == httpx.codes.BAD_REQUEST:
                raise ItemNotFoundError(name, 404, "not_found") from None
            raise
        if not isinstance(memory, dict):
            raise ProviderError(name, None, "unexpected_response")
        owner = memory.get("user_id")
        scope = dict(self._owners(ctx)).get(owner) if isinstance(owner, str) else None
        if memory.get("app_id") != ctx.workspace_id or scope is None:
            raise ItemNotFoundError(name, 404, "not_found")
        return self._item(memory, scope)

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        return ItemWithHistory(item=await self._owned(ctx, item_id))

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if write.scope == "member" and ctx.member_id is None:
            raise ProviderError(self.METADATA.name, None, "member_required")
        body = {
            "messages": [{"role": "user", "content": write.text}],
            "user_id": self._owner(ctx, write.scope),
            "app_id": ctx.workspace_id,
            "metadata": {_KIND_KEY: write.kind, _EXTERNAL_KEY: write.external},
            "timestamp": int(write.observed_at.timestamp()),
        }
        payload = await self._call("POST", "/v3/memories/add/", json=body)
        if not isinstance(payload, dict):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return Receipt(state="pending" if payload.get("status") in _RUNNING else "accepted")

    async def _forget(self, ctx: Context, item_id: str) -> int:
        item = await self._owned(ctx, item_id)
        if item.scope == "workspace" and not ctx.manages_workspace:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        await self._call("DELETE", f"/v1/memories/{item_id}/")
        return 1

    async def _feedback(self, ctx: Context, item_id: str, feedback: str, reason: str | None) -> None:
        await self._owned(ctx, item_id)
        body = {"memory_id": item_id, "feedback": feedback, "feedback_reason": reason}
        await self._call("POST", "/v1/feedback/", json=body)

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        await self._feedback(ctx, item_id, "POSITIVE", None)
        return None

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        await self._feedback(ctx, item_id, "VERY_NEGATIVE" if reason == "unsafe" else "NEGATIVE", reason)
        return None

    async def _erase(self, workspace_id: str) -> None:
        """Delete every memory of the workspace's ``app_id``; Mem0 queues the work and answers at once."""
        await self._call("DELETE", "/v1/memories/", params={"app_id": workspace_id})


def _timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as a UTC datetime, or None when Mem0 sent none."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _date(value: datetime) -> date:
    return value.date()
