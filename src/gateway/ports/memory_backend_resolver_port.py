"""Which backend keeps a workspace's memory: the one place Otari chooses it.

Every memory call Otari serves, a tool call or automatic recall, asks this once
it has authorized the caller and read the workspace's switches, and hands the
call to the backend it answers. The core adapter answers by what the deployment,
the workspace's organization and the workspace chose: Otari's own memory, or a
memory service the deployment connected.

:class:`MemoryBackendChooser` is the same seam for a caller that compares
backends, such as a savings experiment serving some sessions on another
provider: it resolves a named provider for a workspace, held to what the
workspace could choose, and lists the ones it could.
"""

import uuid
from dataclasses import dataclass
from typing import Protocol

from gateway.ports.memory_backend_port import MemoryBackend, MemoryCapability, MemoryContext


class MemoryBackendResolver(Protocol):
    """Answers which backend serves one authorized memory call."""

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        """The backend that keeps the memory of ``ctx``'s workspace.

        Raises:
            MemoryBackendError: the workspace's backend could not be reached or built.
        """
        ...


@dataclass(frozen=True)
class MemoryBackendOption:
    """A backend a workspace runs on or could choose; ``provider_id`` None is Otari's own memory."""

    provider_id: uuid.UUID | None
    name: str
    routing_locality: str | None
    capabilities: frozenset[MemoryCapability]
    available: bool = True


@dataclass(frozen=True)
class MemoryBackendChoices:
    """The backend a workspace runs on, and the others it could choose, each available."""

    current: MemoryBackendOption
    challengers: tuple[MemoryBackendOption, ...]


class MemoryBackendChooser(MemoryBackendResolver, Protocol):
    """A resolver that also serves a backend other than the workspace's own, among those it could choose."""

    async def backend_for_provider(self, ctx: MemoryContext, provider_id: uuid.UUID | None) -> MemoryBackend:
        """The backend of ``provider_id`` (None: Otari's own memory) for ``ctx``'s workspace.

        Raises:
            MemoryBackendError: the workspace could not choose it, or it could not be reached or built.
        """
        ...

    async def choices(self, ctx: MemoryContext) -> MemoryBackendChoices:
        """The backend ``ctx``'s workspace runs on, and the ones it could compare it with."""
        ...


__all__ = ["MemoryBackendChoices", "MemoryBackendChooser", "MemoryBackendOption", "MemoryBackendResolver"]
