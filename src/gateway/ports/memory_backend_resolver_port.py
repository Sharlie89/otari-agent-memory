"""Which backend keeps a workspace's memory: the one place Otari chooses it.

Every memory call Otari serves, a tool call or automatic recall, asks this once
it has authorized the caller and read the workspace's switches, and hands the
call to the backend it answers. The core adapter answers by what the deployment,
the workspace's organization and the workspace chose: Otari's own memory, or a
memory service the deployment connected.
"""

from typing import Protocol

from gateway.ports.memory_backend_port import MemoryBackend, MemoryContext


class MemoryBackendResolver(Protocol):
    """Answers which backend serves one authorized memory call."""

    async def backend_for(self, ctx: MemoryContext) -> MemoryBackend:
        """The backend that keeps the memory of ``ctx``'s workspace.

        Raises:
            MemoryBackendError: the workspace's backend could not be reached or built.
        """
        ...


__all__ = ["MemoryBackendResolver"]
