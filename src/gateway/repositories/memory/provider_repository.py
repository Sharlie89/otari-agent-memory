"""Data access for ``memory_providers``. Flushes, never commits.

Not fenced by workspace: a row is the deployment's, or one organization's (``organization_id``), and holds no
content. Which organization's rows a caller reads is the service's to say. The service hands this repository an
encrypted key: the plaintext never lands in a column.
"""

import uuid
from collections.abc import Sequence
from typing import Any, Never

from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.exc import IntegrityError

from gateway.core.unit_of_work import UnitOfWork
from gateway.exceptions.memory_exceptions import MemoryProviderConflictError
from gateway.models.memory import (
    MEMORY_PROVIDER_DEFAULT_INDEX,
    MEMORY_PROVIDER_DEPLOYMENT_NAME_INDEX,
    MEMORY_PROVIDER_ORGANIZATION_NAME_INDEX,
    MemoryProvider,
)
from gateway.repositories.base_repository import BaseRepository

# SQLite reports a violated unique index by table and columns, PostgreSQL by name. Both name indexes end on the name.
_SQLITE_DEFAULT_VIOLATION = f"UNIQUE constraint failed: {MemoryProvider.__tablename__}.is_default"
_SQLITE_NAME_VIOLATION = f"{MemoryProvider.__tablename__}.name"
_NAME_INDEXES = (MEMORY_PROVIDER_DEPLOYMENT_NAME_INDEX, MEMORY_PROVIDER_ORGANIZATION_NAME_INDEX)


class MemoryProviderRepository(BaseRepository[MemoryProvider, Never, Never]):
    """Read and change the stored memory providers: the deployment's and each organization's own."""

    def __init__(self, uow: UnitOfWork) -> None:
        super().__init__(uow, MemoryProvider)

    async def list_all(self) -> Sequence[MemoryProvider]:
        """Every stored provider, every organization's included, oldest first, read fresh."""
        return await self._listed()

    async def list_deployment(self) -> Sequence[MemoryProvider]:
        """The deployment's providers, oldest first."""
        return await self._listed(MemoryProvider.organization_id.is_(None))

    async def list_for(self, organization_id: uuid.UUID) -> Sequence[MemoryProvider]:
        """What one organization may choose among: the deployment's providers and its own, oldest first."""
        return await self._listed(
            or_(MemoryProvider.organization_id.is_(None), MemoryProvider.organization_id == organization_id)
        )

    async def list_owned(self, organization_id: uuid.UUID) -> Sequence[MemoryProvider]:
        """The providers one organization connected itself, oldest first."""
        return await self._listed(MemoryProvider.organization_id == organization_id)

    async def _listed(self, *where: ColumnElement[bool]) -> Sequence[MemoryProvider]:
        # Read fresh, so a change another step of the same block made is seen.
        statement = (
            select(MemoryProvider)
            .where(*where)
            .order_by(MemoryProvider.created_at, MemoryProvider.id)
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(statement)).scalars().all()

    async def get(self, provider_id: uuid.UUID) -> MemoryProvider | None:
        """One provider by id, or None."""
        return await self.db.get(MemoryProvider, provider_id)

    async def insert(self, **fields: Any) -> MemoryProvider:
        """Add a provider from the fields the service checked.

        Raises:
            MemoryProviderConflictError: the name is taken, or another provider became the default at once.
        """
        return await self.save(MemoryProvider(**fields))

    async def save(self, row: MemoryProvider) -> MemoryProvider:
        """Flush ``row`` and read its defaults back.

        Raises:
            MemoryProviderConflictError: the name is taken, or another provider became the default at once.
        """
        self.db.add(row)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            message = str(exc.orig)
            if _SQLITE_NAME_VIOLATION in message or any(index in message for index in _NAME_INDEXES):
                raise MemoryProviderConflictError("A memory provider with that name already exists.") from None
            if MEMORY_PROVIDER_DEFAULT_INDEX in message or _SQLITE_DEFAULT_VIOLATION in message:
                raise MemoryProviderConflictError(
                    "Another memory provider was made the default at the same moment. Reload and try again."
                ) from None
            raise
        await self.db.refresh(row)
        return row

    async def clear_default_but(self, provider_id: uuid.UUID) -> None:
        """Make no provider but this one the default."""
        await self.db.execute(
            update(MemoryProvider)
            .where(MemoryProvider.is_default, MemoryProvider.id != provider_id)
            .values(is_default=False)
        )
        await self.db.flush()

    async def delete_row(self, row: MemoryProvider) -> None:
        """Remove ``row``. Flushed, not committed."""
        await self.db.delete(row)
        await self.db.flush()
