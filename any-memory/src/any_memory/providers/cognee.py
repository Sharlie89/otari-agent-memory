"""Cognee (cognee.ai) as a memory provider, through its HTTP API.

Read from the Cognee Cloud docs at docs.cognee.ai and from the server's routers
in topoteretes/cognee on GitHub on 2026-12-11 (``remember``, ``search``,
``datasets``). A Cognee Cloud tenant serves the same API as a self-hosted
server, under ``/api/v1`` at the tenant's own host. Cognee Cloud bills by
prepaid token credits; Otari meters each call at the operator's rate.

How Otari's model maps onto Cognee's:

* Each owner is a Cognee dataset, named inside the workspace:
  ``otari__<workspace>`` for the workspace's memory and
  ``otari__<workspace>__<member>`` for a member's own. A character outside
  letters, digits and ``-`` is written as ``_`` and its UTF-8 bytes in hex, so
  no id holds ``__`` and no two owners share a name. A dataset is created by
  its first write; until then the owner has no memory.
* An item is a data item: one write is one text document in the owner's
  dataset, and its id is the data item's id. ``add`` uploads the text as a
  file to ``/remember`` with ``run_in_background``: Cognee stores it, then
  chunks, embeds and extracts a graph from it in the background, so the
  receipt is ``pending`` with no id. The text goes as a file rather than as
  ``raw_data``, which Cognee would read as a URL, a path or a connection
  string when it looks like one. ``self_improvement`` is off, so a write runs
  no improve loop. The Otari kind, whether the text came from outside and
  when it was observed go in the document's ``external_metadata``, for the
  operator; nothing reads them back, so every item is a ``fact``.
* ``recall`` and ``search`` run a ``CHUNKS`` search, which retrieves passages
  and calls no model, on each dataset the member may see, and merge by score.
  A hit is a passage of a document, so each document counts once, with its
  best passage as its text; Otari writes are short, so a passage is usually
  the whole write. A dataset Cognee has not indexed yet answers no items.
  ``recall`` ignores earlier turns.
* ``get`` and ``forget`` look for the data item in each dataset the member may
  see (its raw text is read by dataset and id), so an id from another
  workspace or member is not found. Cognee keeps no author, so only a member
  who manages the workspace forgets a workspace item. Forgetting deletes the
  data item with its chunks and the graph it alone produced.
* ``erase`` deletes every dataset of the workspace.

Cognee has no feedback, review, tombstones or idempotency keys, and search
filters are not declared. The search needs Cognee's backend access control,
which keeps one store per dataset and which Cognee Cloud runs; without it
Cognee searches a store every dataset shares, and the adapter refuses the
answer (``access_control_required``). The API key travels as ``X-Api-Key``.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import asyncio
import json
import re
import string
import uuid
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

API = "/api/v1"
_PREFIX = "otari"
_SAFE = frozenset(string.ascii_letters + string.digits + "-")
# Cognee appends the error's class name to its message: ``<message> [<ErrorName>]``.
_ERROR_NAME = re.compile(r"\[([A-Z][A-Za-z0-9]{0,63})\]\s*$")
_MAX_TOP_K = 100


class CogneeProvider(AnyMemory):
    """Cognee, over its HTTP API (Cognee Cloud or a self-hosted server)."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="cognee",
        description="Cognee, a knowledge graph memory, over its HTTP API (Cognee Cloud or self-hosted)",
        requires_api_key=True,
        capabilities=frozenset({Capability.MEMBER_SCOPE}),
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self._declared is None:
            self._declared = self.METADATA.capabilities
        # The id of each owner's dataset found on this object. Cognee derives a dataset's id from its
        # name and owner, so one deleted and created again keeps it.
        self._datasets: dict[str, str] = {}

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """What the metadata declares, once listing the datasets shows Cognee takes the key."""
        if not isinstance(await self._json("GET", "/datasets"), list):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return self.METADATA.capabilities or frozenset()

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Cognee's answer when it is a success; a 404 is ``ItemNotFoundError``, any other error a ``ProviderError``."""
        name = self.METADATA.name
        headers = {"Accept": "application/json", "X-Api-Key": self._api_key or ""}
        response = await self._http.request(method, f"{self._api_base}{API}{path}", headers=headers, **kwargs)
        if response.is_success:
            return response
        tag = _error_tag(response)
        if response.status_code == httpx.codes.NOT_FOUND:
            raise ItemNotFoundError(name, 404, tag or "not_found")
        raise ProviderError(name, response.status_code, tag or f"http_{response.status_code}")

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._send(method, path, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise ProviderError(self.METADATA.name, response.status_code, "invalid_response") from None

    @staticmethod
    def _dataset(ctx: Context, scope: ItemScope) -> str:
        workspace = f"{_PREFIX}__{_part(ctx.workspace_id)}"
        return workspace if scope == "workspace" else f"{workspace}__{_part(ctx.member_id or '')}"

    def _owners(self, ctx: Context) -> list[tuple[str, ItemScope]]:
        """The datasets the member may read: their own, then the workspace's where it is shared."""
        owners: list[tuple[str, ItemScope]] = []
        if ctx.member_id is not None:
            owners.append((self._dataset(ctx, "member"), "member"))
        if ctx.shares or ctx.member_id is None:
            owners.append((self._dataset(ctx, "workspace"), "workspace"))
        return owners

    async def _list_datasets(self) -> list[tuple[str, str]]:
        """Every dataset the key may read, as (name, id)."""
        datasets = await self._json("GET", "/datasets")
        if not isinstance(datasets, list) or not all(isinstance(dataset, dict) for dataset in datasets):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        found = [(dataset.get("name"), dataset.get("id")) for dataset in datasets]
        if not all(isinstance(name, str) and isinstance(dataset_id, str) for name, dataset_id in found):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return found

    async def _visible(self, ctx: Context) -> list[tuple[str, ItemScope]]:
        """The id and scope of each dataset the member may read that exists, listing the datasets when one is new."""
        owners = self._owners(ctx)
        if any(name not in self._datasets for name, _ in owners):
            wanted = {name for name, _ in owners}
            ids: dict[str, list[str]] = {}
            for name, dataset_id in await self._list_datasets():
                if name in wanted:
                    ids.setdefault(name, []).append(dataset_id)
            for name, found in ids.items():
                # A dataset another user shared under the same name: which one is ours cannot be told.
                if len(found) > 1:
                    raise ProviderError(self.METADATA.name, None, "ambiguous_dataset")
                self._datasets[name] = found[0]
        return [(self._datasets[name], scope) for name, scope in owners if name in self._datasets]

    def _item(self, hit: Mapping[str, Any], scope: ItemScope) -> Item:
        try:
            document, text, score = hit["document_id"], hit["text"], hit.get("score")
            if not isinstance(document, str) or not isinstance(text, str) or isinstance(score, bool):
                raise TypeError
            created = hit.get("created_at")
            if created is not None and (isinstance(created, bool) or not isinstance(created, int | float)):
                raise TypeError
            return Item(
                id=str(uuid.UUID(document)),
                text=text,
                scope=scope,
                recorded_at=None if created is None else datetime.fromtimestamp(created / 1000, UTC),
                # Cognee scores a passage by its cosine distance, lower being closer.
                relevance=None if score is None else min(max(1.0 - float(score), 0.0), 1.0),
            )
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    async def _search_dataset(self, dataset_id: str, scope: ItemScope, query: str, limit: int) -> list[Item]:
        body = {"search_type": "CHUNKS", "query": query, "dataset_ids": [dataset_id], "top_k": limit}
        try:
            results = await self._json("POST", "/search", json=body)
        except ItemNotFoundError:
            # A dataset Cognee has not indexed yet, or one deleted meanwhile.
            return []
        name = self.METADATA.name
        if not isinstance(results, list) or not all(isinstance(result, dict) for result in results):
            raise ProviderError(name, None, "unexpected_response")
        items: list[Item] = []
        for result in results:
            if "dataset_id" not in result:
                # A passage outside a per-dataset entry: Cognee runs without access control.
                raise ProviderError(name, None, "access_control_required")
            if result["dataset_id"] != dataset_id:
                continue
            hits = result.get("search_result") or []
            if not isinstance(hits, list) or not all(isinstance(hit, dict) for hit in hits):
                raise ProviderError(name, None, "unexpected_response")
            items.extend(self._item(hit, scope) for hit in hits)
        return items

    async def _query(self, ctx: Context, query: str, limit: int) -> list[Item]:
        top_k = max(1, min(limit, _MAX_TOP_K))
        visible = await self._visible(ctx)
        found = await asyncio.gather(*(self._search_dataset(d, s, query, top_k) for d, s in visible))
        best: dict[str, Item] = {}
        for item in (item for owned in found for item in owned):
            kept = best.get(item.id)
            if kept is None or (item.relevance or 0.0) > (kept.relevance or 0.0):
                best[item.id] = item
        return sorted(best.values(), key=lambda item: item.relevance or 0.0, reverse=True)

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        return await self._query(ctx, turn, limit)

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        return await self._query(ctx, query, limit)

    async def _find(self, ctx: Context, item_id: str) -> tuple[str, Item]:
        """The dataset that holds the data item, among those the member may see, and the item; else not found."""
        try:
            data_id = str(uuid.UUID(item_id))
        except ValueError:
            # Cognee's data ids are UUIDs, and the id goes into a path.
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found") from None
        for dataset_id, scope in await self._visible(ctx):
            try:
                response = await self._send("GET", f"/datasets/{dataset_id}/data/{data_id}/raw")
            except ItemNotFoundError:
                continue
            try:
                text = response.content.decode("utf-8")
            except UnicodeDecodeError:
                raise ProviderError(self.METADATA.name, response.status_code, "invalid_response") from None
            return dataset_id, Item(id=data_id, text=text, scope=scope)
        raise ItemNotFoundError(self.METADATA.name, 404, "not_found")

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        return ItemWithHistory(item=(await self._find(ctx, item_id))[1])

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        if write.scope == "member" and ctx.member_id is None:
            raise ProviderError(self.METADATA.name, None, "member_required")
        metadata = {
            "otari_kind": write.kind,
            "otari_external": write.external,
            "otari_observed_at": write.observed_at.astimezone(UTC).isoformat(),
        }
        # Cognee matches an upload to a stored document by its file name, so each write has its own.
        file_name = f"otari-{write.idempotency_key or uuid.uuid4()}.txt"
        form = {
            "datasetName": self._dataset(ctx, write.scope),
            "run_in_background": "true",
            "self_improvement": "false",
            "external_metadata": json.dumps([metadata]),
        }
        files = {"data": (file_name, write.text.encode("utf-8"), "text/plain")}
        payload = await self._json("POST", "/remember", data=form, files=files)
        if not isinstance(payload, dict):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        return Receipt(state="accepted" if payload.get("status") == "completed" else "pending")

    async def _forget(self, ctx: Context, item_id: str) -> int:
        dataset_id, item = await self._find(ctx, item_id)
        if item.scope == "workspace" and not ctx.manages_workspace:
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        receipt = await self._json("DELETE", f"/datasets/{dataset_id}/data/{item.id}")
        if not isinstance(receipt, dict):
            raise ProviderError(self.METADATA.name, None, "unexpected_response")
        if receipt.get("status") == "not_found":
            raise ItemNotFoundError(self.METADATA.name, 404, "not_found")
        return 1

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        raise NotImplementedError  # pragma: no cover - refused earlier as a missing capability

    async def _erase(self, workspace_id: str) -> None:
        """Delete the workspace's dataset and every member's, matched by exact name or exact prefix."""
        workspace = f"{_PREFIX}__{_part(workspace_id)}"
        for name, dataset_id in await self._list_datasets():
            if name == workspace or name.startswith(f"{workspace}__"):
                try:
                    await self._send("DELETE", f"/datasets/{dataset_id}")
                except ItemNotFoundError:
                    pass
        self._datasets = {
            name: dataset_id
            for name, dataset_id in self._datasets.items()
            if name != workspace and not name.startswith(f"{workspace}__")
        }


def _part(value: str) -> str:
    """An id as part of a dataset name: letters, digits and ``-`` as they are, anything else as ``_<hex>``."""
    return "".join(char if char in _SAFE else "".join(f"_{byte:02x}" for byte in char.encode()) for char in value)


def _error_tag(response: httpx.Response) -> str | None:
    """A code-like value from Cognee's error body: its ``code``, else the error class it names."""
    try:
        payload = response.json() if response.content else None
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    detail = payload.get("detail")
    named = _ERROR_NAME.search(detail) if isinstance(detail, str) else None
    return safe_tag(payload.get("code")) or (safe_tag(named.group(1)) if named else None)
