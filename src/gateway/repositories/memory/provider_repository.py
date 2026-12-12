"""Data access for ``memory_providers``. Flushes, never commits.

Not fenced: the table is the deployment's, never a workspace's, and holds no content. The service hands this
repository an encrypted key: the plaintext never lands in a column.
"""

import uuid
from collections.abc import Sequence
from typing import Any, Never

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from gateway.core.unit_of_work import UnitOfWork
from gateway.exceptions.memory_exceptions import MemoryProviderConflictError
from gateway.models.memory import MEMORY_PROVIDER_DEFAULT_INDEX, MemoryProvider
from gateway.repositories.base_repository import BaseRepository

# SQLite reports a violated unique index by table and column, PostgreSQL by name.
_SQLITE_DEFAULT_VIOLATION = f"UNIQUE constraint failed: {MemoryProvider.__tablename__}.is_default"
_SQLITE_NAME_VIOLATION = f"UNIQUE constraint failed: {MemoryProvider.__tablename__}.name"
_POSTGRES_NAME_VIOLATION = f"{MemoryProvider.__tablename__}_name_key"


class MemoryProviderRepository(BaseRepository[MemoryProvider, Never, Never]):
    """Read and change the deployment's stored memory providers."""

    def __init__(self, uow: UnitOfWork) -> None:
        super().__init__(uow, MemoryProvider)

    async def list_all(self) -> Sequence[MemoryProvider]:
        """Every stored provider, oldest first, read fresh so a change another step made is seen."""
        statement = (
            select(MemoryProvider)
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
            if _SQLITE_NAME_VIOLATION in message or _POSTGRES_NAME_VIOLATION in message:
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
