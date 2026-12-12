"""Agent memory's management API, a core feature switched by ``memory_enabled``.

Listed in ``CORE_FEATURES`` as ``FEATURE`` below. A workspace's managers turn its memory on and off, review what
waits for them and erase it; an organization's owners and admins turn it on or off for every workspace of it. The
feature also runs the consolidator, which decides what each proposal does to memory.
"""

import functools
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status

from gateway.api.deps import (
    CurrentIdentity,
    MemoryServiceDep,
    build_hosted_provider_service,
    build_memory_service,
    get_config,
    memory_keys_for,
    verify_master_key,
)
from gateway.core.config import GatewayConfig
from gateway.core.feature import CoreFeature
from gateway.core.surface import Surface
from gateway.ports.content_key_port import ContentKeyPort
from gateway.schemas.memory import (
    HeldProposalPublic,
    MemoryReviewQueuePublic,
    OrganizationMemoryPublic,
    OrganizationMemoryUpdate,
    ReviewedEntryPublic,
    WorkspaceMemoryErased,
    WorkspaceMemoryPublic,
    WorkspaceMemoryUpdate,
)
from gateway.services.memory import HeldProposal, MemoryConsolidator, SwitchChange, WorkspaceMemory

# The dashboard's and the operator's: a workspace's managers turn memory on and off, review what waits for them,
# and erase it.
workspace_router = APIRouter(
    prefix="/workspaces/{workspace_id}/memory", tags=["memory"], dependencies=[Depends(verify_master_key)]
)


def _workspace_public(memory: WorkspaceMemory, config: GatewayConfig) -> WorkspaceMemoryPublic:
    return WorkspaceMemoryPublic(
        workspace_id=memory.workspace_id,
        deployment_enabled=config.memory_enabled,
        organization_enabled=memory.organization_enabled,
        enabled=memory.enabled,
        workspace_scope_enabled=memory.workspace_scope_enabled,
        write_policy=memory.write_policy,
        hide_external=memory.hide_external,
        retention_days=memory.retention_days,
        deployment_retention_days=config.memory_retention_days,
        tombstone_days=memory.tombstone_days,
        entries=memory.entries,
        proposals_waiting=memory.proposals_waiting,
        proposals_held=memory.proposals_held,
    )


@workspace_router.get("")
async def get_workspace_memory(
    service: MemoryServiceDep,
    current_identity: CurrentIdentity,
    config: Annotated[GatewayConfig, Depends(get_config)],
    workspace_id: uuid.UUID,
) -> WorkspaceMemoryPublic:
    """A workspace's memory switches and how much it holds. An organization owner/admin, or this workspace's."""
    return _workspace_public(await service.workspace_memory(current_identity, workspace_id), config)


@workspace_router.put("")
async def set_workspace_memory(
    service: MemoryServiceDep,
    current_identity: CurrentIdentity,
    config: Annotated[GatewayConfig, Depends(get_config)],
    workspace_id: uuid.UUID,
    body: WorkspaceMemoryUpdate,
) -> WorkspaceMemoryPublic:
    """Set a workspace's memory switches. Turning memory off stops it at once and deletes nothing.

    An organization owner/admin, or an owner/admin of this workspace, may.
    """
    change = SwitchChange(
        enabled=body.enabled,
        workspace_scope_enabled=body.workspace_scope_enabled,
        write_policy=body.write_policy,
        hide_external=body.hide_external,
        retention_days=body.retention_days,
        tombstone_days=body.tombstone_days,
    )
    return _workspace_public(await service.change_switches(current_identity, workspace_id, change), config)


@workspace_router.delete("")
async def erase_workspace_memory(
    service: MemoryServiceDep, current_identity: CurrentIdentity, workspace_id: uuid.UUID
) -> WorkspaceMemoryErased:
    """Delete everything a workspace's memory holds, and the data keys it was sealed under.

    With the keys gone, nothing deleted opens from a backup either. The switches stay as they were.
    """
    erased = await service.erase(current_identity, workspace_id)
    return WorkspaceMemoryErased(
        workspace_id=workspace_id,
        entries=erased.entries,
        proposals=erased.proposals,
        reads=erased.reads,
        keys=erased.keys,
        tombstones=erased.tombstones,
    )


def _held_public(held: HeldProposal) -> HeldProposalPublic:
    proposal, entry = held.proposal, held.entry
    return HeldProposalPublic(
        id=proposal.id,
        text=proposal.text,
        kind=proposal.kind,
        trust=proposal.trust,
        reason=proposal.review_reason,
        author_user_id=proposal.provenance.author_user_id,
        session_id=proposal.provenance.session_id,
        model=proposal.provenance.model,
        created_at=proposal.created_at,
        expires_at=held.expires_at,
        entry=(
            ReviewedEntryPublic(
                id=entry.id, text=entry.text, version=entry.version, trust=entry.trust, observed_at=entry.observed_at
            )
            if entry is not None
            else None
        ),
    )


@workspace_router.get("/review")
async def get_memory_review_queue(
    service: MemoryServiceDep, current_identity: CurrentIdentity, workspace_id: uuid.UUID
) -> MemoryReviewQueuePublic:
    """The workspace's shared proposals the consolidator held for an admin, oldest first, opened.

    The same managers as the switches. A member's own proposals are never listed, nor held.
    """
    held = await service.review_queue(current_identity, workspace_id)
    return MemoryReviewQueuePublic(data=[_held_public(proposal) for proposal in held], count=len(held))


@workspace_router.post(
    "/review/{proposal_id}/approve",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: {"description": "The workspace has no shared proposal waiting for review by that id."},
        422: {"description": "It carries what memory never keeps, which no approval lets in."},
    },
)
async def approve_memory_proposal(
    service: MemoryServiceDep, current_identity: CurrentIdentity, workspace_id: uuid.UUID, proposal_id: uuid.UUID
) -> None:
    """Vouch for a held proposal: the consolidator's next pass applies it as reviewed.

    Neither the review policy nor a mandated guardrail holds it again. One held over an entry, a conflict or a
    change to a reviewed entry, replaces that entry as its next version.
    """
    await service.approve(current_identity, workspace_id, proposal_id)


@workspace_router.post(
    "/review/{proposal_id}/discard",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "The workspace has no shared proposal waiting for review by that id."}},
)
async def discard_memory_proposal(
    service: MemoryServiceDep, current_identity: CurrentIdentity, workspace_id: uuid.UUID, proposal_id: uuid.UUID
) -> None:
    """Delete a held proposal. It cannot be undone."""
    await service.discard(current_identity, workspace_id, proposal_id)


# The caller's active organization: its owners and admins turn memory on or off for every workspace of it.
organization_router = APIRouter(
    prefix="/organizations/me/memory", tags=["memory"], dependencies=[Depends(verify_master_key)]
)


@organization_router.get("")
async def get_organization_memory(
    service: MemoryServiceDep,
    current_identity: CurrentIdentity,
    config: Annotated[GatewayConfig, Depends(get_config)],
) -> OrganizationMemoryPublic:
    """The caller's organization's memory switch. Its owners and admins only."""
    memory = await service.organization_memory(current_identity)
    return OrganizationMemoryPublic(
        organization_id=memory.organization_id, deployment_enabled=config.memory_enabled, enabled=memory.enabled
    )


@organization_router.put("")
async def set_organization_memory(
    service: MemoryServiceDep,
    current_identity: CurrentIdentity,
    config: Annotated[GatewayConfig, Depends(get_config)],
    body: OrganizationMemoryUpdate,
) -> OrganizationMemoryPublic:
    """Turn memory on or off for every workspace of the caller's organization. Off deletes nothing.

    On lets each workspace's managers turn it on for their workspace; off stops recall in all of them at once.
    """
    memory = await service.change_organization_switch(current_identity, enabled=body.enabled)
    return OrganizationMemoryPublic(
        organization_id=memory.organization_id, deployment_enabled=config.memory_enabled, enabled=memory.enabled
    )


async def _consolidate(config: GatewayConfig) -> None:
    # A worker is handed the config alone, so it binds its own ports the way the app does,
    # overlay included: memory is sealed and opened under the same key source either way.
    from gateway.container import build_container  # noqa: PLC0415 - the composition root, needed by this worker only

    container = build_container(
        config.bootstrap,
        config=config,
        hosted_provider_service=functools.partial(build_hosted_provider_service, config=config),
    )
    keys = memory_keys_for(config, container.resolve(ContentKeyPort, None))
    try:
        await MemoryConsolidator(lambda uow: build_memory_service(uow, config, keys, container)).run()
    finally:
        keys.clear()


FEATURE = CoreFeature(
    name="memory",
    # Published while the deployment offers memory, so the dashboard shows its switches only then.
    surface=Surface("memory"),
    enabled=lambda config: config.memory_enabled,
    routers=lambda config: (workspace_router, organization_router),
    worker=_consolidate,
)
