"""A LangGraph Agent Server's store (LangSmith Deployment, or self-hosted) as a memory provider.

Read from the Agent Server OpenAPI document at docs.langchain.com on
2026-12-11 (``/store/items`` put, get, delete and search). The store is a
key-value store with semantic search, LangGraph's long-term memory: it keeps
what it is sent and extracts nothing, so a write is an item as Otari wrote it.
A LangSmith Deployment bills by its plan; Otari meters each call at the
operator's rate.

How Otari's model maps onto the store's:

* An owner is a namespace: ``("otari", <workspace>, "workspace")`` for the
  workspace's memory and ``("otari", <workspace>, "members", <member>)`` for a
  member's own. A search names the namespace as a prefix, which the store
  matches label by label, so ``mem-1`` never matches ``mem-10``.
* ``add`` puts one item: its key is the write's idempotency key (else a new
  UUID), so a repeated write replaces the item rather than adding a second;
  its value keeps the text, the Otari kind, whether it came from outside and
  when it was observed, and only the text is indexed for search. The put is
  synchronous, so the receipt is ``accepted`` with the key as its id.
* ``recall`` and ``search`` search each namespace the member may see with the
  query and merge by score. Semantic search needs the deployment's store to
  configure an index; without one the store matches without ranking.
  ``recall`` ignores earlier turns.
* ``get`` and ``forget`` look the key up in each namespace the member may see,
  so a key from another workspace or member is not found. The store keeps no
  author, so only a member who manages the workspace forgets a workspace item.
* ``erase`` lists the workspace's items under ``("otari", <workspace>)`` and
  deletes them, since the store has no delete by prefix.

It declares ``member_scope`` only: the store has no feedback, history, review
or tombstones, and Otari does not consolidate what it writes. An ``api_key``
travels as ``X-Api-Key``, as a LangSmith Deployment expects; a self-hosted
server may take none.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import asyncio
import uuid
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
_ROOT = "otari"
_ERASE_ROUNDS = 20
_ERASE_PAGE = 100


class LangGraphStoreProvider(AnyMemory):
    """A LangGraph Agent Server's long-term memory store."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="langgraph-store",
        description="The long-term memory store of a LangGraph Agent Server or LangSmith Deployment",
        requires_api_key=False,
        capabilities=frozenset({Capability.MEMBER_SCOPE}),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self._declared is None:
            self._declared = self.METADATA.capabilities

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """What the metadata declares, once listing one namespace shows the store answers the key."""
        listed = await self._call("POST", "/store/namespaces", json={"prefix": [_ROOT], "limit": 1})
        if not isinstance(listed, list):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return self.METADATA.capabilities or frozenset()

    async def _call(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> Any:
        """The JSON the server answers, ``None`` for an empty body; a 404 is ``ItemNotFoundError``."""
        name = self.METADATA.name
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["X-Api-Key"] = self._api_key
        response = await self._http.request(
            method, f"{self._api_base}{path}", headers=headers, json=json, params=params
        )
        if response.status_code == httpx.codes.NOT_FOUND:
            raise ItemNotFoundError(name, 404, "not_found")
        if not response.is_success:
            raise ProviderError(name, response.status_code, f"http_{response.status_code}")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise ProviderError(name, response.status_code, "invalid_response") from None

    @staticmethod
    def _namespace(ctx: Context, scope: ItemScope) -> list[str]:
        if scope == "member":
            return [_ROOT, ctx.workspace_id, "members", str(ctx.member_id)]
        return [_ROOT, ctx.workspace_id, "workspace"]

    def _namespaces(self, ctx: Context) -> list[tuple[list[str], ItemScope]]:
        """The namespaces the member may read: their own, then the workspace's where it is shared."""
        found: list[tuple[list[str], ItemScope]] = []
        if ctx.member_id is not None:
            found.append((self._namespace(ctx, "member"), "member"))
        if ctx.shares or ctx.member_id is None:
            found.append((self._namespace(ctx, "workspace"), "workspace"))
        return found

    def _item(self, stored: Mapping[str, Any], scope: ItemScope) -> Item:
        try:
            key, value = stored["key"], stored["value"]
            text = value["text"]
            if not isinstance(key, str) or not isinstance(text, str):
                raise TypeError
            kind = value.get("kind")
            observed = _timestamp(value.get("observed_at"))
            updated = _timestamp(stored.get("updated_at"))
            score = stored.get("score")
            return Item(
                id=key,
                text=text,
                kind=kind if kind in _KINDS else "fact",
                scope=scope,
                observed_on=None if observed is None else observed.date(),
                recorded_at=updated,
                relevance=None if score is None else min(max(float(score), 0.0), 1.0),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    def _items(self, payload: Any) -> list[dict[str, Any]]:
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return items

    async def _search_namespace(self, namespace: list[str], scope: ItemScope, query: str, limit: int) -> list[Item]:
        body = {"namespace_prefix": namespace, "query": query, "limit": limit}
        payload = await self._call("POST", "/store/items/search", json=body)
        return [self._item(item, scope) for item in self._items(payload)]

    async def _query(self, ctx: Context, query: str, limit: int) -> list[Item]:
        size = max(1, min(limit, 100))
        found = await asyncio.gather(*(self._search_namespace(n, s, query, size) for n, s in self._namespaces(ctx)))
        items = [item for owned in found for item in owned]
        return sorted(items, key=lambda item: item.relevance or 0.0, reverse=True)

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        return await self._query(ctx, turn, limit)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        return await self._query(ctx, query, limit)

    async def _find(self, ctx: Context, item_id: str) -> tuple[list[str], Item]:
        """The namespace that holds the key, among those the member may see, and its item; else not found."""
        for namespace, scope in self._namespaces(ctx):
            params = {"key": item_id, "namespace": ".".join(namespace)}
            try:
                stored = await self._call("GET", "/store/items", params=params)
            except ItemNotFoundError:
                continue
            if stored is None:
                continue
            if not isinstance(stored, dict):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            return namespace, self._item(stored, scope)
        raise ItemNotFoundError(self.METADATA.name, 404, "not_found")

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        return ItemWithHistory(item=(await self._find(ctx, item_id))[1])

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if write.scope == "member" and ctx.member_id is None:
            raise ProviderError(self.METADATA.name, None, "member_required")
        key = write.idempotency_key or str(uuid.uuid4())
        body = {
            "namespace": self._namespace(ctx, write.scope),
            "key": key,
            "value": {
                "text": write.text,
                "kind": write.kind,
                "external": write.external,
                "observed_at": write.observed_at.astimezone(UTC).isoformat(),
            },
            "index": ["text"],
        }
        await self._call("PUT", "/store/items", json=body)
        return Receipt(state="accepted", id=key)

    async def _forget(self, ctx: Context, item_id: str) -> int:
        namespace, item = await self._find(ctx, item_id)
        if item.scope == "workspace" and not ctx.manages_workspace:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        await self._call("DELETE", "/store/items", json={"namespace": namespace, "key": item_id})
        return 1

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _erase(self, workspace_id: str) -> None:
        """Delete the workspace's items a page at a time; one left after the rounds raises, and the host asks again."""
        prefix = [_ROOT, workspace_id]
        for _ in range(_ERASE_ROUNDS):
            payload = await self._call(
                "POST", "/store/items/search", json={"namespace_prefix": prefix, "limit": _ERASE_PAGE}
            )
            items = self._items(payload)
            if not items:
                return
            for item in items:
                namespace, key = item.get("namespace"), item.get("key")
                if not isinstance(namespace, list) or namespace[:2] != prefix or not isinstance(key, str):
                    raise ProviderError(self.METADATA.name, None, "unexpected_response")
                try:
                    await self._call("DELETE", "/store/items", json={"namespace": namespace, "key": key})
                except ItemNotFoundError:
                    pass
        raise ProviderError(self.METADATA.name, None, "erase_pending")


def _timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as a UTC datetime, or None when none was sent."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
