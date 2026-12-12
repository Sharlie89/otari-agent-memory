"""The open Otari memory provider protocol, spoken to any service that implements it.

The contract is ``docs/memory-provider-protocol.md`` with the shapes in
``docs/public/memory-provider-openapi.yaml``; a company implements it and
connects with no Otari code. The service tells what it supports at
``GET /v1/capabilities``, once per provider object.

The service stores what it is sent as plaintext: Otari seals only its own
memory.
"""

import uuid
from collections.abc import Sequence
from typing import Any, ClassVar

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from any_memory._api import AnyMemory
from any_memory._errors import CapabilityNotSupportedError, ItemNotFoundError, ProviderError, safe_tag
from any_memory._types import (
    Capability,
    Context,
    FeedbackReceipt,
    FlagReason,
    Item,
    ItemWithHistory,
    ProviderMetadata,
    Receipt,
    SearchFilters,
    Write,
)

PROTOCOL_VERSION = "1"


class _Reply(BaseModel):
    # A field the service adds later breaks nothing.
    model_config = ConfigDict(extra="ignore")


class _Items(_Reply):
    items: list[Item]


class _ItemWithVersions(_Reply):
    item: Item
    versions: list[Item] = []


class _Forgotten(_Reply):
    deleted: int


class _Capabilities(_Reply):
    protocol_version: str
    name: str = ""
    capabilities: list[str]


def _context(ctx: Context) -> dict[str, Any]:
    return {
        "organization_id": ctx.organization_id,
        "workspace_id": ctx.workspace_id,
        "member_id": ctx.member_id,
        "session_id": ctx.session_id,
        "model": ctx.model,
        "manages_workspace": ctx.manages_workspace,
        "shares": ctx.shares,
        "settings": dict(ctx.settings),
    }


class OtariProtocolProvider(AnyMemory):
    """A memory service that implements the Otari memory provider protocol."""

    METADATA: ClassVar[ProviderMetadata] = ProviderMetadata(
        name="otari-protocol",
        description="Any service that implements the Otari memory provider protocol",
        requires_api_key=False,
        capabilities=None,
    )

    async def _discover_capabilities(self) -> frozenset[Capability]:
        """Ask the service what it supports; names this library does not know are ignored."""
        reply = self._parse(_Capabilities, await self._call("GET", "/v1/capabilities", None))
        if reply.protocol_version.split(".")[0] != PROTOCOL_VERSION:
            raise ProviderError(self.METADATA.name, None, "unsupported_protocol_version")
        known = {capability.value: capability for capability in Capability}
        return frozenset(known[name] for name in reply.capabilities if name in known)

    async def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        *,
        idempotent: bool = False,
        idempotency_key: str | None = None,
        item: bool = False,
    ) -> Any:
        """Send one call and return the decoded JSON body, or None for a 204.

        An idempotent call carries ``idempotency_key``, or a fresh one where it names none.
        """
        name = self.METADATA.name
        headers = {"Accept": "application/json", "Otari-Request-Id": str(uuid.uuid4())}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        if idempotent:
            headers["Idempotency-Key"] = idempotency_key or str(uuid.uuid4())
        kwargs: dict[str, Any] = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        response = await self._http.request(method, f"{self._api_base}{path}", **kwargs)
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise self._error(response, item)
        if response.status_code == httpx.codes.NO_CONTENT:
            return None
        try:
            return response.json()
        except ValueError:
            raise ProviderError(name, response.status_code, "invalid_response") from None

    def _error(self, response: httpx.Response, item: bool) -> Exception:
        name = self.METADATA.name
        status = response.status_code
        tag = None
        try:
            payload = response.json()
            error = payload.get("error") if isinstance(payload, dict) else None
            tag = safe_tag(error.get("code")) if isinstance(error, dict) else None
        except ValueError:
            pass
        if tag == "capability_not_supported" or status == httpx.codes.NOT_IMPLEMENTED:
            return CapabilityNotSupportedError(name, "unspecified")
        if status == httpx.codes.NOT_FOUND and item:
            return ItemNotFoundError(name, status, tag or "not_found")
        return ProviderError(name, status, tag or f"http_{status}")

    def _parse[T: BaseModel](self, model: type[T], payload: Any) -> T:
        try:
            return model.model_validate(payload)
        except ValidationError:
            raise ProviderError(self.METADATA.name, None, "unexpected_response") from None

    async def _recall(self, ctx: Context, turn: str, previous_turns: Sequence[str], limit: int) -> list[Item]:
        body = {"context": _context(ctx), "turn": turn, "previous_turns": list(previous_turns), "limit": limit}
        return self._parse(_Items, await self._call("POST", "/v1/recall", body)).items

    async def _search(self, ctx: Context, query: str, limit: int, filters: SearchFilters | None) -> list[Item]:
        body: dict[str, Any] = {"context": _context(ctx), "query": query, "limit": limit}
        if filters is not None:
            body["filters"] = {
                "kinds": sorted(filters.kinds) if filters.kinds is not None else None,
                "since": filters.since.isoformat() if filters.since else None,
                "until": filters.until.isoformat() if filters.until else None,
            }
        return self._parse(_Items, await self._call("POST", "/v1/search", body)).items

    async def _get(self, ctx: Context, item_id: str) -> ItemWithHistory:
        body = {"context": _context(ctx), "item_id": item_id}
        reply = self._parse(_ItemWithVersions, await self._call("POST", "/v1/items/get", body, item=True))
        return ItemWithHistory(item=reply.item, versions=tuple(reply.versions))

    async def _add(self, ctx: Context, write: Write) -> Receipt:
        body = {
            "context": _context(ctx),
            "item": {
                "text": write.text,
                "kind": write.kind,
                "scope": write.scope,
                "external": write.external,
                "observed_at": write.observed_at.isoformat(),
            },
        }
        reply = await self._call("POST", "/v1/items", body, idempotent=True, idempotency_key=write.idempotency_key)
        return self._parse(Receipt, reply)

    async def _forget(self, ctx: Context, item_id: str) -> int:
        body = {"context": _context(ctx), "item_id": item_id}
        reply = await self._call("POST", "/v1/items/forget", body, idempotent=True, item=True)
        return self._parse(_Forgotten, reply).deleted

    async def _confirm(self, ctx: Context, item_id: str) -> FeedbackReceipt | None:
        body = {"context": _context(ctx), "item_id": item_id}
        return self._feedback(await self._call("POST", "/v1/items/confirm", body, item=True))

    async def _flag(self, ctx: Context, item_id: str, reason: FlagReason) -> FeedbackReceipt | None:
        body = {"context": _context(ctx), "item_id": item_id, "reason": reason}
        return self._feedback(await self._call("POST", "/v1/items/flag", body, item=True))

    def _feedback(self, payload: Any) -> FeedbackReceipt | None:
        """A 204 says nothing about the item; a 200 says where it now stands."""
        return None if payload is None else self._parse(FeedbackReceipt, payload)

    async def _erase(self, workspace_id: str) -> None:
        await self._call("POST", "/v1/erase", {"workspace_id": workspace_id}, idempotent=True)
