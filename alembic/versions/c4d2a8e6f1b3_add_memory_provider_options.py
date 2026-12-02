"""Add ``memory_providers.options``: what an operator configured for a provider beyond its address and key.

Its provider type reads and checks it, such as the ``mcp`` type's mapping of a server's own tools onto memory's
operations. Null for a provider whose type takes none, which is every provider stored before this revision.

Revision ID: c4d2a8e6f1b3
Revises: b3e5a7c9d1f2
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4d2a8e6f1b3"
down_revision: str | Sequence[str] | None = "b3e5a7c9d1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_PROVIDERS = "memory_providers"


def upgrade() -> None:
    with op.batch_alter_table(MEMORY_PROVIDERS) as batch:
        batch.add_column(sa.Column("options", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(MEMORY_PROVIDERS) as batch:
        batch.drop_column("options")
