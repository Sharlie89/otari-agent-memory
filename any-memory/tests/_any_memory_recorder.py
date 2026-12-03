"""A recorder for the requests a provider sends.

A module of its own rather than the conftest, so a test module imports it by a
name no other suite's conftest shadows when this package's tests run beside the
gateway's.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx


class Recorder:
    """Records every request a provider sends and answers through a function."""

    def __init__(self, answer: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._answer = answer

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._answer(request)

    def body(self, index: int = -1) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.requests[index].content)
        return loaded

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]
