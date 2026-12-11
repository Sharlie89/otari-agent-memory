"""Supermemory (supermemory.ai) as a memory provider, through its v5 REST API.

Read from the API reference at supermemory.ai/docs and its v5 OpenAPI document
on 2026-12-11 (the namespace routes: add document, search, get, forget, list
and delete). Supermemory bills by plan, with a free tier, by tokens processed
and searches; Otari meters each call at the operator's rate.

How Otari's model maps onto Supermemory's:

* Each owner is a Supermemory namespace, which isolates what is written to it
  and is created on its first write: ``otari:<workspace>:<member>`` for a
  member's own memory and ``otari:<workspace>:workspace`` for the workspace's.
  A namespace takes letters, digits, ``_``, ``:`` and ``-``, up to 100 of them,
  so an id that does not fit is refused before any call.
* ``add`` adds the text as a document to the owner's namespace, with ``date``
  set to when its evidence was observed and the Otari kind and whether the
  text came from outside as metadata. Supermemory queues the document and forms
  memories from it after, so the receipt is ``pending``, with no item id: the
  items are the memories, not the document. An idempotency key becomes the
  document id, so a repeat adds no new content to it.
* An item is a memory. ``recall`` and ``search`` search the memories of each
  namespace the member may see and merge by similarity. ``recall`` ignores
  earlier turns.
* ``get`` and ``forget`` look for the memory in each namespace the member may
  see, so an id from another workspace or member is not found. Supermemory
  keeps no author, so only a member who manages the workspace forgets a
  workspace memory. Forgetting takes the memory out of recall; Supermemory
  keeps it, as forgotten, until its namespace is deleted.
* ``erase`` deletes every namespace of the workspace, with all it holds.

Supermemory's ``/feedback`` is feedback about the API, not about a memory, so
no feedback is declared, nor review, tombstones or history. Search filters are
not declared. The API key travels as ``Authorization: Bearer <key>``.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar, get_args

import httpx

from any_memory._api import AnyMemory
from any_memory._errors import ItemNotFoundError, ProviderError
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
_PREFIX = "otari"
_WORKSPACE_OWNER = "workspace"
_NAMESPACE = re.compile(r"[A-Za-z0-9_:-]{1,100}")
_ERASE_PAGES = 20
_PAGE_SIZE = 100


class SupermemoryProvider(AnyMemory):
    """Supermemory, over its v5 REST API."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="supermemory",
        description="Supermemory, a hosted memory service, over its v5 REST API",
        requires_api_key=True,
        capabilities=frozenset({Capability.MEMBER_SCOPE}),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self._declared is None:
            self._declared = self.METADATA.capabilities

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """What the metadata declares, once listing one namespace shows Supermemory takes the key."""
        page = await self._call("GET", "/ns", params={"limit": "1"})
        if not isinstance(page, dict) or not isinstance(page.get("namespaces"), list):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return self.METADATA.capabilities or frozenset()

    async def _call(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> Any:
        """The JSON Supermemory answers; a 404 is ``ItemNotFoundError``, any other error a ``ProviderError``."""
        name = self.METADATA.name
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._api_key}"}
        response = await self._http.request(
            method, f"{self._api_base}{path}", headers=headers, json=json, params=params
        )
        try:
            payload = response.json() if response.content else None
        except ValueError:
            raise ProviderError(name, response.status_code, "invalid_response") from None
        if response.status_code == httpx.codes.NOT_FOUND:
            raise ItemNotFoundError(name, 404, "not_found")
        if not response.is_success:
            # Supermemory's ``error`` is a sentence written for a person, not a code, so none of it is kept.
            raise ProviderError(name, response.status_code, f"http_{response.status_code}")
        return payload

    def _namespace(self, ctx: Context, scope: ItemScope) -> str:
        """The owner's namespace; an id Supermemory could not name one with is refused."""
        owner = ctx.member_id if scope == "member" else _WORKSPACE_OWNER
        namespace = f"{_PREFIX}:{ctx.workspace_id}:{owner}"
        if not _NAMESPACE.fullmatch(namespace):
            raise ProviderError(self.METADATA.name, None, "unsupported_id")
        return namespace

    def _namespaces(self, ctx: Context) -> list[tuple[str, ItemScope]]:
        """The namespaces the member may read: their own, then the workspace's where it is shared."""
        owners: list[tuple[str, ItemScope]] = []
        if ctx.member_id is not None:
            owners.append((self._namespace(ctx, "member"), "member"))
        if ctx.shares or ctx.member_id is None:
            owners.append((self._namespace(ctx, "workspace"), "workspace"))
        return owners

    def _item(self, memory: Mapping[str, Any], scope: ItemScope) -> Item:
        try:
            memory_id, text, system = memory["id"], memory["memory"], memory["system"]
            if not isinstance(memory_id, str) or not isinstance(text, str) or not isinstance(system, dict):
                raise TypeError
            updated = _timestamp(system["updatedAt"])
            created = _timestamp(system.get("createdAt")) or updated
            if created is None or updated is None:
                raise TypeError
            metadata = memory.get("metadata")
            kind = metadata.get(_KIND_KEY) if isinstance(metadata, dict) else None
            score = memory.get("similarity")
            return Item(
                id=memory_id,
                text=text,
                kind=kind if kind in _KINDS else "fact",
                scope=scope,
                observed_on=created.date(),
                recorded_at=updated,
                relevance=None if score is None else min(max(float(score), 0.0), 1.0),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    async def _search_namespace(self, namespace: str, scope: ItemScope, query: str, limit: int) -> list[Item]:
        body = {"query": query, "searchMode": "memories", "limit": limit}
        try:
            page = await self._call("POST", f"/ns/{namespace}/search", json=body)
        except ItemNotFoundError:
            # A namespace is created on its first write; until then the owner has no memory.
            return []
        results = page.get("results") if isinstance(page, dict) else None
        if not isinstance(results, list) or not all(isinstance(result, dict) for result in results):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return [self._item(result, scope) for result in results if "memory" in result]

    async def _query(self, ctx: Context, query: str, limit: int) -> list[Item]:
        size = max(1, min(limit, 100))
        found = await asyncio.gather(*(self._search_namespace(n, s, query, size) for n, s in self._namespaces(ctx)))
        items = [item for owned in found for item in owned]
        return sorted(items, key=lambda item: item.relevance or 0.0, reverse=True)

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        return await self._query(ctx, turn, limit)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        return await self._query(ctx, query, limit)

    async def _find(self, ctx: Context, item_id: str) -> tuple[str, Item]:
        """The namespace that holds the memory, among those the member may see, and the memory; else not found."""
        for namespace, scope in self._namespaces(ctx):
            try:
                memory = await self._call("GET", f"/ns/{namespace}/memories/{item_id}")
            except ItemNotFoundError:
                continue
            if not isinstance(memory, dict):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            if memory.get("isForgotten") is True:
                break
            return namespace, self._item(memory, scope)
        raise ItemNotFoundError(self.METADATA.name, 404, "not_found")

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        return ItemWithHistory(item=(await self._find(ctx, item_id))[1])

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if write.scope == "member" and ctx.member_id is None:
            raise ProviderError(self.METADATA.name, None, "member_required")
        namespace = self._namespace(ctx, write.scope)
        body: dict[str, Any] = {
            "content": write.text,
            "taskType": "memory",
            "date": write.observed_at.astimezone(UTC).isoformat(),
            "metadata": {_KIND_KEY: write.kind, _EXTERNAL_KEY: write.external},
        }
        if write.idempotency_key is not None:
            body["id"] = f"{_PREFIX}-{write.idempotency_key}"
        payload = await self._call("POST", f"/ns/{namespace}/document", json=body)
        status = payload.get("status") if isinstance(payload, dict) else None
        if not isinstance(status, str):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        if status == "failed":
            raise ProviderError(self.METADATA.name, None, "write_failed")
        return Receipt(state="accepted" if status == "done" else "pending")

    async def _forget(self, ctx: Context, item_id: str) -> int:
        namespace, item = await self._find(ctx, item_id)
        if item.scope == "workspace" and not ctx.manages_workspace:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        result = await self._call("DELETE", f"/ns/{namespace}/memories", json={"ids": [item_id]})
        count = result.get("count") if isinstance(result, dict) else None
        if not isinstance(count, int):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        if count == 0:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        return count

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _erase(self, workspace_id: str) -> None:
        """Delete every namespace whose name starts with the workspace's prefix, with what it holds.

        Listing matches by substring, so each namespace is checked for the exact prefix, and every page is
        read before any is deleted, since a delete moves the rest between pages. A workspace with more
        namespaces than the pages read raises once those are deleted, and the host asks again.
        """
        prefix = f"{_PREFIX}:{workspace_id}:"
        if not _NAMESPACE.fullmatch(prefix):
            raise ProviderError(self.METADATA.name, None, "unsupported_id")
        found: list[str] = []
        complete = False
        for page_number in range(1, _ERASE_PAGES + 1):
            params = {"q": prefix, "limit": str(_PAGE_SIZE), "page": str(page_number)}
            page = await self._call("GET", "/ns", params=params)
            listed = page.get("namespaces") if isinstance(page, dict) else None
            pagination = page.get("pagination") if isinstance(page, dict) else None
            if not isinstance(listed, list) or not all(isinstance(entry, dict) for entry in listed):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            found.extend(
                name for entry in listed if isinstance(name := entry.get("namespace"), str) and name.startswith(prefix)
            )
            total = pagination.get("totalPages") if isinstance(pagination, dict) else None
            if not listed or not isinstance(total, int | float) or page_number >= total:
                complete = True
                break
        for namespace in found:
            try:
                await self._call("DELETE", f"/ns/{namespace}")
            except ItemNotFoundError:
                pass
        if not complete:
            raise ProviderError(self.METADATA.name, None, "erase_pending")


def _timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as a UTC datetime, or None when Supermemory sent none."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
