"""A small in-memory memory provider that implements the protocol, as an httpx transport handler.

The conformance script's test serves it to show the script passes a conforming
provider, with a knob per way of being wrong to show it catches a broken one.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

Stored = dict[str, Any]


def _error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": "no"}})


@dataclass
class ReferenceProvider:
    """A conforming provider, with a knob per way of being wrong."""

    capabilities: tuple[str, ...] = ("member_scope", "feedback", "search_filters")
    token: str | None = None
    leak_across_workspaces: bool = False
    leak_across_members: bool = False
    duplicate_on_repeat_key: bool = False
    forget_leaves_item: bool = False
    erase_leaves_items: bool = False
    bad_item_shape: bool = False
    protocol_version: str = "1"
    answer_404_as_200: bool = False
    seen_headers: list[httpx.Headers] = field(default_factory=list)
    items: dict[str, Stored] = field(default_factory=dict)
    keys: dict[str, httpx.Response] = field(default_factory=dict)

    def _visible(self, ctx: dict[str, Any], stored: Stored) -> bool:
        if stored["workspace_id"] != ctx["workspace_id"] and not self.leak_across_workspaces:
            return False
        if stored["scope"] == "member":
            return stored["member_id"] == ctx.get("member_id") or self.leak_across_members
        return bool(ctx.get("shares", True)) or stored["member_id"] == ctx.get("member_id")

    def _public(self, stored: Stored, relevance: float = 0.5) -> Stored:
        item = {key: stored[key] for key in ("id", "text", "kind", "scope")}
        item["relevance"] = relevance
        if self.bad_item_shape:
            del item["id"]
        return item

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen_headers.append(request.headers)
        if self.token is not None and request.headers.get("Authorization") != f"Bearer {self.token}":
            return _error(401, "unauthorized")
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        route = (request.method, request.url.path)
        if route == ("GET", "/v1/capabilities"):
            return httpx.Response(
                200,
                json={
                    "protocol_version": self.protocol_version,
                    "name": "reference",
                    "capabilities": list(self.capabilities),
                },
            )
        handler = {
            ("POST", "/v1/recall"): self._recall,
            ("POST", "/v1/search"): self._search,
            ("POST", "/v1/items"): self._add,
            ("POST", "/v1/items/get"): self._get,
            ("POST", "/v1/items/forget"): self._forget,
            ("POST", "/v1/items/confirm"): self._confirm,
            ("POST", "/v1/items/flag"): self._flag,
            ("POST", "/v1/erase"): self._erase,
        }.get(route)
        if handler is None:
            return _error(404, "not_found")
        key = request.headers.get("Idempotency-Key")
        if key and key in self.keys and not self.duplicate_on_repeat_key:
            return self.keys[key]
        if route != ("POST", "/v1/erase") and "context" not in body:
            return _error(400, "invalid_request")
        response = handler(body)
        if key:
            self.keys[key] = response
        return response

    def _match(self, ctx: dict[str, Any], query: str, limit: int, kinds: list[str] | None = None) -> list[Stored]:
        words = [word for word in query.lower().split() if word]
        found = [
            stored
            for stored in self.items.values()
            if self._visible(ctx, stored)
            and any(word in stored["text"].lower() for word in words)
            and (kinds is None or stored["kind"] in kinds)
        ]
        return found[:limit]

    def _recall(self, body: dict[str, Any]) -> httpx.Response:
        found = self._match(body["context"], body["turn"], body["limit"])
        return httpx.Response(200, json={"items": [self._public(stored) for stored in found]})

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        filters = body.get("filters") or {}
        found = self._match(body["context"], body["query"], body["limit"], filters.get("kinds"))
        return httpx.Response(200, json={"items": [self._public(stored) for stored in found]})

    def _add(self, body: dict[str, Any]) -> httpx.Response:
        ctx, item = body["context"], body["item"]
        item_id = f"mem_{uuid.uuid4().hex[:8]}"
        self.items[item_id] = {
            "id": item_id,
            "workspace_id": ctx["workspace_id"],
            "member_id": ctx.get("member_id"),
            "text": item["text"],
            "kind": item["kind"],
            "scope": item["scope"],
        }
        return httpx.Response(200, json={"state": "accepted", "id": item_id})

    def _find(self, body: dict[str, Any]) -> Stored | None:
        stored = self.items.get(body["item_id"])
        return stored if stored is not None and self._visible(body["context"], stored) else None

    def _get(self, body: dict[str, Any]) -> httpx.Response:
        stored = self._find(body)
        if stored is None:
            return httpx.Response(200, json={}) if self.answer_404_as_200 else _error(404, "not_found")
        return httpx.Response(200, json={"item": self._public(stored), "versions": []})

    def _forget(self, body: dict[str, Any]) -> httpx.Response:
        stored = self._find(body)
        if stored is None:
            return _error(404, "not_found")
        if not self.forget_leaves_item:
            del self.items[stored["id"]]
        return httpx.Response(200, json={"deleted": 1})

    def _feedback(self, body: dict[str, Any], ok: httpx.Response) -> httpx.Response:
        if "feedback" not in self.capabilities:
            return _error(501, "capability_not_supported")
        return ok if self._find(body) is not None else _error(404, "not_found")

    def _confirm(self, body: dict[str, Any]) -> httpx.Response:
        return self._feedback(body, httpx.Response(200, json={"confidence": 0.9, "status": "active"}))

    def _flag(self, body: dict[str, Any]) -> httpx.Response:
        return self._feedback(body, httpx.Response(204))

    def _erase(self, body: dict[str, Any]) -> httpx.Response:
        if not self.erase_leaves_items:
            self.items = {
                key: stored for key, stored in self.items.items() if stored["workspace_id"] != body["workspace_id"]
            }
        return httpx.Response(204)
