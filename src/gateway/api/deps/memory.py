"""How a request reaches agent memory: its service, its caller, and what memory a request through the gateway gets.

Every agent-facing call goes through :class:`MemoryAccess`, which hands it to the backend the container's
``MemoryBackendResolver`` answers for the workspace.
"""

import secrets
from datetime import timedelta
from functools import partial
from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import State

from gateway.api.deps._base import ContainerDep, get_config, get_container, get_unit_of_work
from gateway.api.deps.auth import extract_credential_token, verify_api_key
from gateway.api.deps.traces import _person, is_workspace_member
from gateway.container import Container, memory_provider_types
from gateway.core.config import GatewayConfig
from gateway.core.database import get_db
from gateway.core.unit_of_work import UnitOfWork
from gateway.exceptions.memory_exceptions import NOT_A_MEMBER
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import MANAGEMENT_ROLES
from gateway.ports.content_key_port import ContentKeyPort
from gateway.ports.memory_backend_resolver_port import MemoryBackendChooser, MemoryBackendResolver
from gateway.ports.memory_ranking_port import MemoryRankingPort
from gateway.ports.model_provider_port import ModelProviderPort
from gateway.repositories.api_keys import ApiKeyRepository
from gateway.repositories.memory import MemoryRepositories
from gateway.repositories.tenancy import OrganizationMemberRepository, WorkspaceMemberRepository, WorkspaceRepository
from gateway.services.memory import (
    MemoryAccess,
    MemoryCaller,
    MemoryModels,
    MemoryProviderService,
    MemoryProviderTypes,
    MemoryService,
    MemoryToolAdmission,
    OrganizationProviderPolicy,
    RecallVectors,
    WorkspaceKeys,
)
from gateway.services.tenancy import ManagerChecks, OrganizationService
from gateway.services.tenancy.organization_guardrail_service import MemoryMandates
from gateway.services.usage_and_telemetry import MemoryUsageLedger, MemoryUsageMeter
from gateway.types.key_scope import KeyScope


def verify_memory_service_token(request: Request, config: Annotated[GatewayConfig, Depends(get_config)]) -> None:
    """Admit only a gateway of this deployment to the memory service, by ``memory_service_token``.

    Neither an API key nor the master key opens it: the service answers about any workspace, and only a gateway,
    which has already decided what each member may recall, is trusted to ask.
    """
    expected = config.memory_service_token
    token = extract_credential_token(request)
    if not config.memory_engine or not expected or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not a gateway of this deployment.")


def memory_keys_for(config: GatewayConfig, keys: ContentKeyPort | None) -> WorkspaceKeys:
    """The workspaces' memory data keys over ``keys``, rotated as the deployment says."""
    return WorkspaceKeys(keys, rotation=timedelta(days=config.memory_key_rotation_days))


def build_memory_service(
    uow: UnitOfWork,
    config: GatewayConfig,
    keys: WorkspaceKeys,
    container: Container,
    db: AsyncSession | None = None,
    *,
    recall_vectors: RecallVectors | None = None,
    ranking: MemoryRankingPort | None = None,
    provider_types: MemoryProviderTypes | None = None,
) -> MemoryService:
    """Build the memory service on a request's Unit of Work, or the consolidator's own.

    ``container`` serves the hosted providers memory's models may run on, read on the same Unit of Work.
    ``db`` is the request's session, for the management checks; the consolidator has no caller to check.
    ``recall_vectors`` is the process's opened embeddings, for automatic recall and erasing what it holds.
    ``ranking`` is the memory service recall and search rank on; None ranks in this process.
    ``provider_types`` lets a manager's switch change be checked against the workspace's memory provider.
    """
    managers = ManagerChecks(db, OrganizationService(db, membership_listener=None)) if db is not None else None
    repos = MemoryRepositories.on(uow)
    # Resolved when an experiment asks, never at construction: the resolver builds Otari's own memory from
    # this very function. Only a request's service, which has managers to ask, serves experiments.
    chooser = (
        (lambda: cast(MemoryBackendChooser, container.resolve(MemoryBackendResolver, None, uow=uow)))
        if db is not None
        else None
    )
    return MemoryService(
        uow,
        repos,
        keys,
        MemoryModels(config, container.resolve(ModelProviderPort, db, uow=uow)),
        MemoryUsageMeter(uow),
        config,
        managers,
        ledger=MemoryUsageLedger(uow),
        chooser=chooser,
        recall_vectors=recall_vectors,
        ranking=ranking,
        guardrails=MemoryMandates(config),
        switch_gate=(
            MemoryProviderService(
                uow, repos, provider_types, None, organization_providers=_organization_provider_policy(config)
            )
            if provider_types is not None
            else None
        ),
    )


def get_memory_provider_types(request: Request) -> MemoryProviderTypes:
    """This app's memory provider types, the ones the container's resolver builds from too."""
    return app_memory_provider_types(request.app.state)


def app_memory_provider_types(state: State) -> MemoryProviderTypes:
    """The memory provider types ``state`` holds, registered by the composition root on first use."""
    types: MemoryProviderTypes | None = getattr(state, "memory_provider_types", None)
    if types is None:
        types = memory_provider_types()
        state.memory_provider_types = types
    return types


def build_app_memory_provider_service(uow: UnitOfWork, state: State) -> MemoryProviderService:
    """The provider service the container's resolver selects a workspace's provider with, on ``uow``."""
    config: GatewayConfig = state.config
    return build_memory_provider_service(uow, app_memory_provider_types(state), config)


def _organization_provider_policy(config: GatewayConfig) -> OrganizationProviderPolicy:
    """Whether organizations may connect memory providers of their own, and where those may live, as configured."""
    return OrganizationProviderPolicy(
        enabled=config.memory_organization_providers,
        allow_private_hosts=config.memory_organization_providers_allow_private_hosts,
    )


def build_memory_provider_service(
    uow: UnitOfWork, types: MemoryProviderTypes, config: GatewayConfig, db: AsyncSession | None = None
) -> MemoryProviderService:
    """Build the memory provider service. ``db`` is the request's session, for the management checks."""
    managers = ManagerChecks(db, OrganizationService(db, membership_listener=None)) if db is not None else None
    return MemoryProviderService(
        uow, MemoryRepositories.on(uow), types, managers, organization_providers=_organization_provider_policy(config)
    )


def get_memory_provider_service(
    uow: Annotated[UnitOfWork, Depends(get_unit_of_work)],
    db: Annotated[AsyncSession, Depends(get_db)],
    types: Annotated[MemoryProviderTypes, Depends(get_memory_provider_types)],
    config: Annotated[GatewayConfig, Depends(get_config)],
) -> MemoryProviderService:
    """The request's memory provider service."""
    return build_memory_provider_service(uow, types, config, db)


def get_memory_keys(request: Request) -> WorkspaceKeys:
    """This app's memory data keys, built on first use and held for every request, so opened keys are shared."""
    return _app_memory_keys(request.app.state)


def _app_memory_keys(state: State) -> WorkspaceKeys:
    keys: WorkspaceKeys | None = getattr(state, "memory_keys", None)
    if keys is None:
        config: GatewayConfig = state.config
        container: Container = state.container
        keys = memory_keys_for(config, container.resolve(ContentKeyPort, None))
        state.memory_keys = keys
    return keys


def get_recall_vectors(request: Request) -> RecallVectors | None:
    """This app's opened recall embeddings, held for every request; None where the deployment holds none.

    A gateway that hands ranking to a memory service holds none: the service does.
    """
    return _app_recall_vectors(request.app.state)


def _app_recall_vectors(state: State) -> RecallVectors | None:
    config: GatewayConfig = state.config
    if not config.memory_recall_cache or config.memory_service_url:
        return None
    held: RecallVectors | None = getattr(state, "memory_recall_vectors", None)
    if held is None:
        held = RecallVectors()
        state.memory_recall_vectors = held
    return held


def get_memory_ranking(request: Request) -> MemoryRankingPort | None:
    """The memory service this app hands recall's ranking to; None where it ranks in its own process."""
    return _app_memory_ranking(request.app.state)


def _app_memory_ranking(state: State) -> MemoryRankingPort | None:
    config: GatewayConfig = state.config
    if not config.memory_service_url:
        return None
    container: Container = state.container
    ranking: MemoryRankingPort = container.resolve(MemoryRankingPort, None)
    return ranking


def build_app_memory_service(uow: UnitOfWork, state: State) -> MemoryService:
    """The memory service Otari's own memory backend runs on ``uow``, over the app's keys, embeddings and ranking.

    Handed to the container, which builds that backend; it reads the app's state when a call is made.
    """
    container: Container = state.container
    return build_memory_service(
        uow,
        state.config,
        _app_memory_keys(state),
        container,
        recall_vectors=_app_recall_vectors(state),
        ranking=_app_memory_ranking(state),
    )


def _memory_access_on(uow: UnitOfWork, service: MemoryService, container: Container) -> MemoryAccess:
    """Otari's side of memory on ``uow``: ``service`` for the switches, and the backend the container resolves."""
    return MemoryAccess(
        service, container.resolve(MemoryBackendResolver, None, uow=uow), key_exempt=partial(_key_exempt, uow)
    )


async def _key_exempt(uow: UnitOfWork, api_key_id: str) -> bool:
    """Whether the key is exempt from budgets now; a key since deleted is not."""
    async with uow:
        key = await ApiKeyRepository(uow).get(api_key_id)
    return key is not None and key.exclude_from_budget


def get_memory_service(
    uow: Annotated[UnitOfWork, Depends(get_unit_of_work)],
    db: Annotated[AsyncSession, Depends(get_db)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    keys: Annotated[WorkspaceKeys, Depends(get_memory_keys)],
    container: ContainerDep,
    recall_vectors: Annotated[RecallVectors | None, Depends(get_recall_vectors)],
    ranking: Annotated[MemoryRankingPort | None, Depends(get_memory_ranking)],
    provider_types: Annotated[MemoryProviderTypes, Depends(get_memory_provider_types)],
) -> MemoryService:
    """The request's memory service. The consolidator builds its own through ``build_memory_service``."""
    return build_memory_service(
        uow,
        config,
        keys,
        container,
        db,
        recall_vectors=recall_vectors,
        ranking=ranking,
        provider_types=provider_types,
    )


def get_memory_access(
    uow: Annotated[UnitOfWork, Depends(get_unit_of_work)],
    service: Annotated[MemoryService, Depends(get_memory_service)],
    container: ContainerDep,
) -> MemoryAccess:
    """What an agent's memory calls on this request run through, on the request's Unit of Work."""
    return _memory_access_on(uow, service, container)


async def memory_caller_for(
    db: AsyncSession, api_key: APIKey, *, session_id: str | None = None, model: str | None = None
) -> MemoryCaller | None:
    """The member a key speaks for, in the key's own workspace; None for a key that names no active member.

    A service key, or a billing user no person stands behind, names none. Memory never takes the workspace
    or the member from a request body.
    """
    workspace = await WorkspaceRepository(db).get(api_key.workspace_id)
    person = _person(api_key.user_id)
    if (
        workspace is None
        or person is None
        or not await is_workspace_member(db, api_key.workspace_id, api_key.user_id, workspace)
    ):
        return None
    membership = await OrganizationMemberRepository(db).get_active_by_organization_and_user(
        workspace.organization_id, person
    )
    seat = await WorkspaceMemberRepository(db).get_by_workspace_and_user(api_key.workspace_id, person)
    organization_manager = membership is not None and membership.role in MANAGEMENT_ROLES
    workspace_role = seat.role if seat is not None and seat.status == "active" else None
    return MemoryCaller(
        workspace_id=api_key.workspace_id,
        member_id=person,
        is_manager=organization_manager or workspace_role in MANAGEMENT_ROLES,
        # A workspace viewer recalls what the workspace knows and writes nothing to it.
        can_write=organization_manager or workspace_role != "viewer",
        key_may_write=KeyScope.MEMORY_WRITE in api_key.scopes,
        api_key_id=api_key.id,
        budget_exempt=api_key.exclude_from_budget,
        session_id=session_id[:255] if session_id else None,
        model=model[:255] if model else None,
    )


async def get_memory_caller(
    request: Request,
    api_key: Annotated[APIKey, Depends(verify_api_key)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MemoryCaller:
    """The member a key speaks for on the MCP endpoint.

    Raises:
        HTTPException: 403 when the key names no active member of its workspace.
    """
    session_id = request.headers.get("Otari-Session-Id") or request.headers.get("Mcp-Session-Id")
    caller = await memory_caller_for(db, api_key, session_id=session_id)
    if caller is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=NOT_A_MEMBER)
    return caller


def get_memory_tool_admission(
    request: Request, db: Annotated[AsyncSession, Depends(get_db)]
) -> MemoryToolAdmission | None:
    """What admits memory's tools to a request, or None where the deployment does not offer memory.

    The caller is resolved on ``db``, the request's own session.
    """
    config: GatewayConfig = request.app.state.config
    if not config.memory_enabled:
        return None
    keys = get_memory_keys(request)
    container = get_container(request)
    recall_vectors = get_recall_vectors(request)
    ranking = get_memory_ranking(request)
    return MemoryToolAdmission(
        lambda uow: _memory_access_on(
            uow,
            build_memory_service(uow, config, keys, container, recall_vectors=recall_vectors, ranking=ranking),
            container,
        ),
        partial(memory_caller_for, db),
    )


MemoryServiceDep = Annotated[MemoryService, Depends(get_memory_service)]
MemoryAccessDep = Annotated[MemoryAccess, Depends(get_memory_access)]
MemoryProviderServiceDep = Annotated[MemoryProviderService, Depends(get_memory_provider_service)]
MemoryCallerDep = Annotated[MemoryCaller, Depends(get_memory_caller)]
