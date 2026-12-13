"""Zep Cloud (getzep.com) as a memory provider, through its v4 REST API.

Read from the API reference at help.getzep.com (v4) on 2026-12-11. Zep bills
by plan, with a free tier, by episodes ingested; Otari meters each call at the
operator's rate.

How Otari's model maps onto Zep's:

* Each owner is a Zep user, and its memory is that user's graph. The user's
  ``user_id``, which Zep keeps unique in a project, names the owner inside the
  workspace: ``otari:<workspace>:<member>`` for a member's own memory and
  ``otari:<workspace>:workspace`` for the workspace's. A user is created on its
  first write; until then the owner has no memory.
* ``add`` adds the text as an episode to the owner's graph, with
  ``reference_time`` set to when its evidence was observed. Zep answers 202 and
  extracts facts in the background, so the receipt is ``pending``. The episode
  is not an item: the items are the facts Zep extracts from it.
* An item is a fact, an edge of the graph. ``recall`` and ``search`` search
  the edges of each graph the member may see and merge by score. A fact Zep
  marked as superseded (``expired_at``) or no longer true (``invalid_at`` in
  the past) is left out: Zep keeps it for history, and recall would hand the
  model a stale fact. ``observed_on`` is when the fact became true
  (``valid_at``), else when it was recorded. ``recall`` ignores earlier turns.
* ``get`` and ``forget`` look for the edge in each graph the member may see, so
  an id from another workspace or member is not found. Zep keeps no author, so
  only a member who manages the workspace forgets a workspace fact. Forgetting
  deletes the edge, not the episode it came from or the nodes it joins.
* ``erase`` deletes every user of the workspace, which deletes their graphs.

Zep keeps no Otari kind on a fact, so every item comes back as ``fact``. It has
no feedback, review, tombstones or idempotency keys, and search filters are
not declared. The API key travels as ``Authorization: Api-Key <key>``.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar

import httpx

from any_memory._api import AnyMemory
from any_memory._errors import ItemNotFoundError, ProviderError, safe_tag
from any_memory._types import (
    Capability,
    Context,
    FeedbackReceipt,
    FlagReason,
    Item,
    ItemScope,
    ItemWithHistory,
    ProviderMetadata,
    Receipt,
    SearchFilters,
    Write,
)

API = "/api/v4"
_PREFIX = "otari"
_WORKSPACE_OWNER = "workspace"
_ERASE_PAGES = 20
_PAGE_SIZE = 50


class ZepProvider(AnyMemory):
    """Zep Cloud, over its v4 REST API."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="zep",
        description="Zep Cloud, a hosted temporal knowledge graph, over its v4 REST API",
        requires_api_key=True,
        capabilities=frozenset({Capability.MEMBER_SCOPE}),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self._declared is None:
            self._declared = self.METADATA.capabilities
        # The graph of each owner looked up on this object, so one call reads each once.
        self._graphs: dict[str, str] = {}

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """What the metadata declares, once listing one user shows Zep takes the key."""
        await self._call("POST", "/users/list", json={}, params={"page_size": "1"})
        return self.METADATA.capabilities or frozenset()

    async def _call(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> Any:
        """The JSON Zep answers, ``None`` for an empty body; a 404 is ``ItemNotFoundError``."""
        name = self.METADATA.name
        headers = {"Accept": "application/json", "Authorization": f"Api-Key {self._api_key}"}
        response = await self._http.request(
            method, f"{self._api_base}{API}{path}", headers=headers, json=json, params=params
        )
        try:
            payload = response.json() if response.content else None
        except ValueError:
            raise ProviderError(name, response.status_code, "invalid_response") from None
        if response.is_success:
            return payload
        error = payload.get("error") if isinstance(payload, dict) else None
        tag = safe_tag(error.get("code")) if isinstance(error, dict) else None
        if response.status_code == httpx.codes.NOT_FOUND:
            raise ItemNotFoundError(name, 404, tag or "not_found")
        raise ProviderError(name, response.status_code, tag or f"http_{response.status_code}")

    @staticmethod
    def _owner(ctx: Context, scope: ItemScope) -> str:
        return f"{_PREFIX}:{ctx.workspace_id}:{ctx.member_id if scope == 'member' else _WORKSPACE_OWNER}"

    def _owners(self, ctx: Context) -> list[tuple[str, ItemScope]]:
        """The owners the member may read: their own, then the workspace's where it is shared."""
        owners: list[tuple[str, ItemScope]] = []
        if ctx.member_id is not None:
            owners.append((self._owner(ctx, "member"), "member"))
        if ctx.shares or ctx.member_id is None:
            owners.append((self._owner(ctx, "workspace"), "workspace"))
        return owners

    async def _graph(self, owner: str, *, create: bool = False) -> str | None:
        """The owner's graph, creating its user when ``create``; None when it has none yet."""
        if owner in self._graphs:
            return self._graphs[owner]
        try:
            found = await self._call("POST", "/graphs/lookup", json={"user_id": owner})
        except ItemNotFoundError:
            if not create:
                return None
            try:
                found = await self._call("POST", "/users", json={"user_id": owner, "metadata": {"source": "otari"}})
            except ProviderError as error:
                # Another call created the user first.
                if error.status != httpx.codes.CONFLICT:
                    raise
                found = await self._call("POST", "/graphs/lookup", json={"user_id": owner})
        graph = found.get("graph_uuid") or found.get("uuid") if isinstance(found, dict) else None
        if not isinstance(graph, str):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        self._graphs[owner] = graph
        return graph

    def _item(self, edge: Mapping[str, Any], scope: ItemScope) -> Item:
        try:
            edge_id, fact = edge["uuid"], edge["fact"]
            if not isinstance(edge_id, str) or not isinstance(fact, str):
                raise TypeError
            created = _timestamp(edge.get("created_at"))
            valid = _timestamp(edge.get("valid_at")) or created
            score = edge.get("relevance", edge.get("score"))
            return Item(
                id=edge_id,
                text=fact,
                scope=scope,
                observed_on=None if valid is None else valid.date(),
                recorded_at=created,
                relevance=None if score is None else min(max(float(score), 0.0), 1.0),
            )
        except (KeyError, TypeError, ValueError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    async def _search_owner(self, owner: str, scope: ItemScope, query: str, limit: int) -> list[Item]:
        graph = await self._graph(owner)
        if graph is None:
            return []
        page = await self._call(
            "POST", f"/graphs/{graph}/search/edges", json={"query": query}, params={"page_size": str(limit)}
        )
        edges = page.get("items") if isinstance(page, dict) else None
        if edges is None:
            return []
        if not isinstance(edges, list) or not all(isinstance(edge, dict) for edge in edges):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        now = datetime.now(UTC)
        return [self._item(edge, scope) for edge in edges if self._current(edge, now)]

    def _current(self, edge: Mapping[str, Any], now: datetime) -> bool:
        """Whether a fact still holds: not superseded, and not past the time it stopped being true."""
        try:
            invalid = _timestamp(edge.get("invalid_at"))
        except (TypeError, ValueError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None
        return edge.get("expired_at") is None and (invalid is None or invalid > now)

    async def _query(self, ctx: Context, query: str, limit: int) -> list[Item]:
        size = max(1, min(limit, 50))
        found = await asyncio.gather(*(self._search_owner(o, s, query, size) for o, s in self._owners(ctx)))
        items = [item for owned in found for item in owned]
        return sorted(items, key=lambda item: item.relevance or 0.0, reverse=True)

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        return await self._query(ctx, turn, limit)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        return await self._query(ctx, query, limit)

    async def _find(self, ctx: Context, item_id: str) -> tuple[str, Item]:
        """The graph that holds the edge, among those the member may see, and the edge; else not found."""
        for owner, scope in self._owners(ctx):
            graph = await self._graph(owner)
            if graph is None:
                continue
            try:
                edge = await self._call("GET", f"/graphs/{graph}/edges/{item_id}")
            except ItemNotFoundError:
                continue
            except ProviderError as error:
                # Zep answers 400 to an id that is not a UUID, which no edge has.
                if error.status == httpx.codes.BAD_REQUEST:
                    break
                raise
            if not isinstance(edge, dict):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            if edge.get("graph_uuid", graph) == graph:
                return graph, self._item(edge, scope)
        raise ItemNotFoundError(self.METADATA.name, 404, "not_found")

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        return ItemWithHistory(item=(await self._find(ctx, item_id))[1])

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if write.scope == "member" and ctx.member_id is None:
            raise ProviderError(self.METADATA.name, None, "member_required")
        graph = await self._graph(self._owner(ctx, write.scope), create=True)
        body = {
            "data": write.text,
            "type": "text",
            "reference_time": write.observed_at.astimezone(UTC).isoformat(),
            "source_description": "fetched by an agent" if write.external else "written by an agent",
        }
        await self._call("POST", f"/graphs/{graph}/episodes", json=body)
        return Receipt(state="pending")

    async def _forget(self, ctx: Context, item_id: str) -> int:
        graph, item = await self._find(ctx, item_id)
        if item.scope == "workspace" and not ctx.manages_workspace:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        await self._call("DELETE", f"/graphs/{graph}/edges/{item_id}")
        return 1

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _erase(self, workspace_id: str) -> None:
        """Delete every user whose ``user_id`` names the workspace; Zep deletes their graphs after.

        Listing matches by substring, so each user is checked for the exact prefix. A workspace with more
        users than the pages read raises, and the host asks again.
        """
        prefix = f"{_PREFIX}:{workspace_id}:"
        cursor: str | None = None
        for _ in range(_ERASE_PAGES):
            params = {"page_size": str(_PAGE_SIZE), **({"cursor": cursor} if cursor else {})}
            page = await self._call("POST", "/users/list", json={"search": prefix}, params=params)
            users = page.get("items") if isinstance(page, dict) else None
            if users is None:
                users = []
            if not isinstance(users, list) or not all(isinstance(user, dict) for user in users):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            for user in users:
                user_id, uuid = user.get("user_id"), user.get("uuid")
                if isinstance(user_id, str) and user_id.startswith(prefix) and isinstance(uuid, str):
                    try:
                        await self._call("DELETE", f"/users/{uuid}")
                    except ItemNotFoundError:
                        pass
            cursor = page.get("next_cursor") if isinstance(page, dict) else None
            if not cursor:
                self._graphs = {k: v for k, v in self._graphs.items() if not k.startswith(prefix)}
                return
        raise ProviderError(self.METADATA.name, None, "erase_pending")


def _timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as a UTC datetime, or None when Zep sent none."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
