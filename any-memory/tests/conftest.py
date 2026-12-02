"""Shared fixtures: a provider on a recording MockTransport."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from _any_memory_recorder import Recorder

from any_memory import AnyMemory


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
