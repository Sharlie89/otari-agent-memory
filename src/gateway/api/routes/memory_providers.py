"""Memory providers: the ones a deployment connects, the ones an organization connects for itself, and the one each
organization and workspace uses.

Mounted with agent memory (``routes/memory.py`` lists these routers in its feature). Three levels, each with its
own gate:

- The operator connects providers (``/memory/providers``). Two gates on that router, as on subagent routers:
  ``verify_master_key`` asks whether the caller authenticated, and the operator gate whether that caller may act
  deployment-wide, refusing everyone else with the 404 ``/api/v1/admin`` answers. **No endpoint here returns a
  key**, only its last four characters.
- An organization's owners and admins choose the provider its workspaces use (``/organizations/me/memory/provider``),
  and may connect providers of their own that only it sees (``/organizations/me/memory/providers``), where the
  deployment's ``memory_organization_providers`` allows it.
- A workspace's managers choose among what the organization allows, or inherit (``/workspaces/{id}/memory/provider``).

A change to the deployment's default or to an organization's provider moves the workspaces below it, so each has an
``impact`` preview that changes nothing, and the write itself is refused with 409 until it says how to apply it
(``moves``): all of them, or only those holding no memory yet, the others pinned where they are.
"""

import uuid

from fastapi import APIRouter, Depends, status

from gateway.api.deps import (
    CurrentIdentity,
    MemoryProviderServiceDep,
    require_deployment_operator_or_absent,
    verify_master_key,
)
from gateway.schemas.memory import (
    MemoryProviderCreate,
    MemoryProviderDefaultImpactRequest,
    MemoryProviderImpactPublic,
    MemoryProviderPublic,
    MemoryProvidersPublic,
    MemoryProviderTestPublic,
    MemoryProviderUpdate,
    OrganizationMemoryProviderPublic,
    OrganizationMemoryProviderUpdate,
    OrganizationOwnedMemoryProviderCreate,
    OrganizationOwnedMemoryProvidersPublic,
    OrganizationOwnedMemoryProviderUpdate,
    WorkspaceMemoryProviderPublic,
    WorkspaceMemoryProviderUpdate,
)

provider_router = APIRouter(
    prefix="/memory/providers",
    tags=["memory-providers"],
    dependencies=[Depends(verify_master_key), Depends(require_deployment_operator_or_absent)],
)


@provider_router.get("")
async def list_memory_providers(service: MemoryProviderServiceDep) -> MemoryProvidersPublic:
    """List the connected memory providers, and the provider types this deployment can connect."""
    return await service.list_providers()


@provider_router.post(
    "/default/impact",
    responses={404: {"description": "No provider has this id."}},
)
async def preview_memory_provider_default(
    service: MemoryProviderServiceDep, body: MemoryProviderDefaultImpactRequest
) -> MemoryProviderImpactPublic:
    """What making a provider the deployment's default, or Otari's own memory where null, would do. Changes nothing.

    Counts the organizations and workspaces that would switch provider, and how many already hold memory.
    """
    return await service.default_impact(body.provider_id)


@provider_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "The name is taken, or making it the default moves workspaces and moves is unset."},
        422: {"description": "The provider could not work."},
    },
)
async def create_memory_provider(service: MemoryProviderServiceDep, body: MemoryProviderCreate) -> MemoryProviderPublic:
    """Connect a memory provider, and ask it what it can do.

    One that does not answer is stored with its type's default capabilities until a connection test succeeds.
    """
    return await service.create_provider(body)


@provider_router.patch(
    "/{provider_id}",
    responses={
        404: {"description": "No provider has this id."},
        409: {"description": "The default changes, which moves workspaces, and moves is unset."},
    },
)
async def update_memory_provider(
    service: MemoryProviderServiceDep, provider_id: uuid.UUID, body: MemoryProviderUpdate
) -> MemoryProviderPublic:
    """Change a memory provider, switch it off, or make it the default.

    An omitted field keeps its stored value, the key included while the address stays the same. Switching it
    off leaves the workspaces that use it with no memory until they choose another; nothing moves.
    """
    return await service.update_provider(provider_id, body)


@provider_router.delete(
    "/{provider_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: {"description": "No provider has this id."},
        409: {"description": "It is the default, or an organization or workspace chose it."},
    },
)
async def delete_memory_provider(service: MemoryProviderServiceDep, provider_id: uuid.UUID) -> None:
    """Remove a memory provider and its key, once nobody chose it and it is not the default."""
    await service.delete_provider(provider_id)


@provider_router.post("/{provider_id}/test", responses={404: {"description": "No provider has this id."}})
async def test_memory_provider(service: MemoryProviderServiceDep, provider_id: uuid.UUID) -> MemoryProviderTestPublic:
    """Ask a memory provider what it can do, and store the capabilities it declares."""
    return await service.test_provider(provider_id)


organization_provider_router = APIRouter(
    prefix="/organizations/me/memory/provider", tags=["memory"], dependencies=[Depends(verify_master_key)]
)


@organization_provider_router.get("")
async def get_organization_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity
) -> OrganizationMemoryProviderPublic:
    """The memory provider the caller's organization uses, and what its workspaces may choose. Owners and admins."""
    return await service.organization_provider(current_identity)


@organization_provider_router.post("/impact", responses={422: {"description": "The organization cannot use it."}})
async def preview_organization_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity, body: OrganizationMemoryProviderUpdate
) -> MemoryProviderImpactPublic:
    """What a change to the organization's memory provider would do to its workspaces. Changes nothing."""
    return await service.organization_impact(current_identity, body)


@organization_provider_router.put(
    "",
    responses={
        409: {"description": "The change moves workspaces and moves is unset."},
        422: {"description": "The organization cannot use it."},
    },
)
async def set_organization_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity, body: OrganizationMemoryProviderUpdate
) -> OrganizationMemoryProviderPublic:
    """Choose the memory provider the organization's workspaces use, and how far they may choose for themselves.

    A workspace's memory stays where it was written: a new provider starts from what it holds.
    """
    return await service.change_organization_provider(current_identity, body)


organization_owned_provider_router = APIRouter(
    prefix="/organizations/me/memory/providers", tags=["memory"], dependencies=[Depends(verify_master_key)]
)
_OWNED_OFF = {"description": "The deployment does not let organizations connect memory providers of their own."}
_OWNED_NOT_FOUND = {"description": "The organization connected no provider with this id."}


@organization_owned_provider_router.get("")
async def list_organization_owned_memory_providers(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity
) -> OrganizationOwnedMemoryProvidersPublic:
    """List the memory providers the caller's organization connected itself. Owners and admins.

    Says too whether the deployment lets it connect more, and whether an address may be private.
    """
    return await service.organization_owned_providers(current_identity)


@organization_owned_provider_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        403: _OWNED_OFF,
        409: {"description": "The organization, or the deployment, already has a provider of that name."},
        422: {"description": "The provider could not work, or its address is not public."},
    },
)
async def create_organization_owned_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity, body: OrganizationOwnedMemoryProviderCreate
) -> MemoryProviderPublic:
    """Connect a memory provider only the caller's organization and its workspaces see, and ask it what it can do.

    Its address must reach public addresses only, unless the operator allows private hosts. Choosing it is a
    separate step, on the organization's or a workspace's provider. A rate it is given prices its calls and
    charges the organization's budgets.
    """
    return await service.create_organization_provider(current_identity, body)


@organization_owned_provider_router.patch(
    "/{provider_id}",
    responses={
        403: _OWNED_OFF,
        404: _OWNED_NOT_FOUND,
        409: {"description": "The organization, or the deployment, already has a provider of that name."},
        422: {"description": "The provider could not work, or its address is not public."},
    },
)
async def update_organization_owned_memory_provider(
    service: MemoryProviderServiceDep,
    current_identity: CurrentIdentity,
    provider_id: uuid.UUID,
    body: OrganizationOwnedMemoryProviderUpdate,
) -> MemoryProviderPublic:
    """Change, or switch off, a memory provider the caller's organization connected.

    An omitted field keeps its stored value, the key included while the address stays the same. Switching it off
    leaves the workspaces that use it with no memory until they choose another; nothing moves.
    """
    return await service.update_organization_provider(current_identity, provider_id, body)


@organization_owned_provider_router.delete(
    "/{provider_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: _OWNED_NOT_FOUND,
        409: {"description": "The organization or one of its workspaces chose it."},
    },
)
async def delete_organization_owned_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity, provider_id: uuid.UUID
) -> None:
    """Remove a memory provider the caller's organization connected, and its key, once nobody chose it.

    Allowed while the deployment does not let organizations connect their own, so a key can always be taken back.
    """
    await service.delete_organization_provider(current_identity, provider_id)


@organization_owned_provider_router.post("/{provider_id}/test", responses={403: _OWNED_OFF, 404: _OWNED_NOT_FOUND})
async def test_organization_owned_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity, provider_id: uuid.UUID
) -> MemoryProviderTestPublic:
    """Ask a memory provider the caller's organization connected what it can do, and store what it declares."""
    return await service.test_organization_provider(current_identity, provider_id)


workspace_provider_router = APIRouter(
    prefix="/workspaces/{workspace_id}/memory/provider", tags=["memory"], dependencies=[Depends(verify_master_key)]
)


@workspace_provider_router.get("")
async def get_workspace_memory_provider(
    service: MemoryProviderServiceDep, current_identity: CurrentIdentity, workspace_id: uuid.UUID
) -> WorkspaceMemoryProviderPublic:
    """The memory provider the workspace runs on, what it may choose among, and which switches it takes.

    An organization owner/admin, or this workspace's.
    """
    return await service.workspace_provider(current_identity, workspace_id)


@workspace_provider_router.put(
    "",
    responses={
        403: {"description": "The organization does not let its workspaces choose."},
        422: {"description": "The workspace cannot use that provider, or a setting is wrong."},
    },
)
async def set_workspace_memory_provider(
    service: MemoryProviderServiceDep,
    current_identity: CurrentIdentity,
    workspace_id: uuid.UUID,
    body: WorkspaceMemoryProviderUpdate,
) -> WorkspaceMemoryProviderPublic:
    """Choose the workspace's memory provider, or inherit its organization's, and set that provider's settings."""
    return await service.change_workspace_provider(current_identity, workspace_id, body)
