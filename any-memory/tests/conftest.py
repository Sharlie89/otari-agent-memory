"""Shared helpers: a provider on a recording MockTransport."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from any_memory import AnyMemory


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


@pytest.fixture
def make_provider() -> Callable[..., tuple[AnyMemory, Recorder]]:
    def build(
        provider: str, answer: Callable[[httpx.Request], httpx.Response], **kwargs: Any
    ) -> tuple[AnyMemory, Recorder]:
        recorder = Recorder(answer)
        client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
        kwargs.setdefault("api_base", "https://memory.example.com")
        return AnyMemory.create(provider, client=client, **kwargs), recorder

    return build
