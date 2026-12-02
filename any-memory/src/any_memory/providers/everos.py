"""EverOS (github.com/EverMind-AI/EverOS) as a memory provider, through its REST API under ``/api/v2``.

How Otari's model maps onto EverOS's, read from its source (``src/everos/entrypoints/api``):

* The workspace is the EverOS ``project_id``, inside one ``app_id`` (the
  ``app_id`` setting, ``otari`` by default). ``erase`` can therefore purge a
  workspace without knowing its organization.
* A member is an owner with ``owner_type`` user: ``user_id`` is the member id.
* The workspace scope is a second user owner, named by the ``workspace_owner``
  setting (``workspace`` by default), inside the workspace's project. An
  agent owner would hold cases and skills EverOS learns from agent runs, not
  the facts Otari's workspace scope holds.
* ``add`` posts the text as one message from the owner with ``async_mode``, then
  flushes, because EverOS buffers a session's trailing messages until a flush
  extracts them. Without ``async_mode`` EverOS runs boundary detection and the
  extraction LLM inside the request (seconds with a local model), which outlives
  the host's timeout; with it both calls answer 202 at once and a worker extracts.
  EverOS extracts what it judges worth keeping, so a write can yield no item,
  and it answers no item id: the receipt carries none.
* ``recall`` and ``search`` ask ``/memory/search`` once per owner the member
  may see (EverOS takes exactly one) and merge by score. ``recall`` ignores the
  earlier turns.
* ``forget`` of a workspace item needs ``manages_workspace``: EverOS keeps no
  author, so a member who wrote one cannot retract it themselves, and anyone
  else is refused as not found.
* ``get`` and ``forget`` take an episode id, which names its owner
  (``<owner>_ep_<YYYYMMDD>_<n>``). An owner the member may not see is not
  found. EverOS has no read by id, so ``get`` pages the owner's episodes.

EverOS has no feedback, review, tombstones, history or kind and time filters on
search, and it does not return the Otari item kind: items come back as
``fact``. It has no authentication of its own and expects a gateway in front;
an ``api_key`` is sent as a bearer credential for that gateway.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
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

API = "/api/v2"
_EPISODE_ID = re.compile(r"(?P<owner>.+)_ep_\d{8}_\d+")
_GET_PAGES = 5
_GET_PAGE_SIZE = 100
_PURGE_POLLS = 20
_PURGE_POLL_SECONDS = 0.5
_SEARCH_METHODS = ("keyword", "vector", "hybrid", "agentic", "llm_multiround")


class EverOSProvider(AnyMemory):
    """An EverOS server, self-hosted or behind a gateway."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="everos",
        description="EverOS, an open-source memory service, over its /api/v2 REST API",
        requires_api_key=False,
        capabilities=frozenset({Capability.MEMBER_SCOPE}),
        settings=("app_id", "workspace_owner", "search_method"),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self._declared is None:
            self._declared = self.METADATA.capabilities
        self._app_id = str(self._settings.get("app_id", "otari"))
        self._workspace_owner = str(self._settings.get("workspace_owner", "workspace"))
        self._method = str(self._settings.get("search_method", "hybrid"))
        if self._method not in _SEARCH_METHODS:
            raise ProviderError(self.METADATA.name, None, "invalid_search_method")

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """Member scope only, once ``GET /health`` shows the server is up; see the module docstring for the rest."""
        name = self.METADATA.name
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        response = await self._http.request("GET", f"{self._api_base}/health", headers=headers)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code != httpx.codes.OK:
            raise ProviderError(name, response.status_code, f"http_{response.status_code}")
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise ProviderError(name, response.status_code, "unexpected_response")
        return self.METADATA.capabilities or frozenset()

    async def _post(self, path: str, body: dict[str, Any], *, ok: tuple[int, ...] = (200,)) -> Any:
        name = self.METADATA.name
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        response = await self._http.request("POST", f"{self._api_base}{API}{path}", headers=headers, json=body)
        return self._data(response, ok, name)

    async def _get_json(self, path: str) -> Any:
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        response = await self._http.request("GET", f"{self._api_base}{API}{path}", headers=headers)
        return self._data(response, (200,), self.METADATA.name)

    @staticmethod
    def _data(response: httpx.Response, ok: tuple[int, ...], name: str) -> Any:
        """The envelope's ``data``; an error carries EverOS's ``error.code`` as the tag."""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code not in ok:
            error = payload.get("error") if isinstance(payload, dict) else None
            tag = safe_tag(error.get("code")) if isinstance(error, dict) else None
            raise ProviderError(name, response.status_code, tag or f"http_{response.status_code}")
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise ProviderError(name, response.status_code, "unexpected_response")
        data: dict[str, Any] = payload["data"]
        return data

    def _owners(self, ctx: Context) -> list[tuple[str, ItemScope]]:
        """The owners the member may read: their own, then the workspace's where it is shared."""
        owners: list[tuple[str, ItemScope]] = []
        if ctx.member_id is not None:
            owners.append((ctx.member_id, "member"))
        if ctx.shares or ctx.member_id is None:
            owners.append((self._workspace_owner, "workspace"))
        return owners

    def _owner_of(self, ctx: Context, item_id: str) -> tuple[str, ItemScope]:
        match = _EPISODE_ID.fullmatch(item_id)
        allowed = dict(self._owners(ctx))
        if match is None or match["owner"] not in allowed:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        return match["owner"], allowed[match["owner"]]

    def _item(self, episode: Mapping[str, Any], scope: ItemScope, score: float | None) -> Item:
        try:
            text = str(episode.get("summary") or episode["episode"])
            return Item(
                id=str(episode["id"]),
                text=text,
                kind="fact",
                scope=scope,
                observed_on=_date(episode.get("timestamp")),
                recorded_at=_timestamp(episode.get("timestamp")),
                relevance=None if score is None else min(max(float(score), 0.0), 1.0),
            )
        except (KeyError, TypeError, ValueError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    async def _query(self, ctx: Context, query: str, limit: int) -> list[Item]:
        found: list[Item] = []
        for owner, scope in self._owners(ctx):
            body = {
                "user_id": owner,
                "app_id": self._app_id,
                "project_id": ctx.workspace_id,
                "query": query,
                "method": self._method,
                "top_k": max(1, min(limit, 100)),
            }
            data = await self._post("/memory/search", body)
            episodes = data.get("episodes")
            if not isinstance(episodes, list):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            found.extend(self._item(ep, scope, ep.get("score")) for ep in episodes if isinstance(ep, dict))
        return sorted(found, key=lambda item: item.relevance or 0.0, reverse=True)

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        return await self._query(ctx, turn, limit)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        return await self._query(ctx, query, limit)

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        owner, scope = self._owner_of(ctx, item_id)
        for page in range(1, _GET_PAGES + 1):
            body = {
                "user_id": owner,
                "app_id": self._app_id,
                "project_id": ctx.workspace_id,
                "memory_type": "episode",
                "page": page,
                "page_size": _GET_PAGE_SIZE,
            }
            data = await self._post("/memory/get", body)
            episodes = data.get("episodes")
            if not isinstance(episodes, list):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            for episode in episodes:
                if isinstance(episode, dict) and episode.get("id") == item_id:
                    return ItemWithHistory(item=self._item(episode, scope, None))
            if len(episodes) < _GET_PAGE_SIZE:
                break
        raise ItemNotFoundError(self.METADATA.name, 404, "not_found")

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if write.scope == "member" and ctx.member_id is None:
            raise ProviderError(self.METADATA.name, None, "member_required")
        owner = ctx.member_id if write.scope == "member" and ctx.member_id else self._workspace_owner
        session = f"otari-{owner}"
        scope = {"session_id": session, "app_id": self._app_id, "project_id": ctx.workspace_id}
        message = {
            "sender_id": owner,
            "role": "user",
            "timestamp": int(write.observed_at.timestamp() * 1000),
            "content": write.text,
        }
        await self._post("/memory/add", {**scope, "messages": [message], "async_mode": True}, ok=(200, 202))
        data = await self._post("/memory/flush", scope, ok=(200, 202))
        return Receipt(state="pending" if data.get("status") == "queued" else "accepted")

    async def _forget(self, ctx: Context, item_id: str) -> int:
        owner, scope = self._owner_of(ctx, item_id)
        if scope == "workspace" and not ctx.manages_workspace:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        body = {
            "app_id": self._app_id,
            "project_id": ctx.workspace_id,
            "memory_type": "episode",
            "memory_ids": [item_id],
            "user_id": owner,
        }
        deleted = (await self._post("/memory/delete_by_ids", body)).get("deleted")
        if not isinstance(deleted, int):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        if deleted == 0:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        return deleted

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _erase(self, workspace_id: str) -> None:
        """Purge the workspace's project: ask for a nonce, confirm it, and wait for the job.

        A job still running after the wait raises, and the host asks again: a
        confirm while a purge runs returns that job.
        """
        scope = {"scope": "project", "app_id": self._app_id, "project_id": workspace_id}
        nonce = (await self._post("/memory/purge", scope)).get("nonce")
        if not isinstance(nonce, str):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        job = await self._post("/memory/purge/confirm", {"nonce": nonce}, ok=(200, 202))
        for _ in range(_PURGE_POLLS):
            status = job.get("status")
            if status == "succeeded":
                return
            if status == "failed":
                raise ProviderError(self.METADATA.name, None, "purge_failed")
            await asyncio.sleep(_PURGE_POLL_SECONDS)
            job_id = job.get("job_id")
            if not isinstance(job_id, str):
                raise ProviderError(self.METADATA.name, None, "unexpected_response")
            job = await self._get_json(f"/memory/purge/{job_id}")
        raise ProviderError(self.METADATA.name, None, "purge_pending")


def _timestamp(value: Any) -> datetime | None:
    """An ISO timestamp as a UTC datetime, or None when EverOS sent none."""
    if not isinstance(value, str):
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _date(value: Any) -> date | None:
    """The UTC date of an ISO timestamp, or None when EverOS sent none."""
    parsed = _timestamp(value)
    return None if parsed is None else parsed.date()
