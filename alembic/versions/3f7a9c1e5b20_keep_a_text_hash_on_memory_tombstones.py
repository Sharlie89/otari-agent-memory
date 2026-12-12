"""Keep a keyed hash of a forgotten item's text on its tombstone, the embedding becoming optional.

An item another memory service kept is forgotten through Otari, which leaves a
tombstone of its own: an HMAC of the item's normalized text under the workspace
data key the row names, and its embedding where the deployment embeds. Either
may be all a tombstone holds, never neither.

- ``memory_tombstones.text_hash``: the keyed hash, nullable.
- ``memory_tombstones.embedding_sealed`` / ``embedding_model``: nullable, both
  or neither.

Revision ID: 3f7a9c1e5b20
Revises: c601120de27b
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f7a9c1e5b20"
down_revision: str | Sequence[str] | None = "c601120de27b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_TOMBSTONES = "memory_tombstones"


def upgrade() -> None:
    with op.batch_alter_table(MEMORY_TOMBSTONES) as batch:
        batch.add_column(sa.Column("text_hash", sa.String(length=64), nullable=True))
        batch.alter_column("embedding_sealed", existing_type=sa.Text(), nullable=True)
        batch.alter_column("embedding_model", existing_type=sa.String(length=255), nullable=True)
        batch.create_check_constraint(
            "check_memory_tombstones_embedding", "(embedding_sealed IS NULL) = (embedding_model IS NULL)"
        )
        batch.create_check_constraint(
            "check_memory_tombstones_kept", "embedding_sealed IS NOT NULL OR text_hash IS NOT NULL"
        )


def downgrade() -> None:
    # A tombstone that holds only a text hash has nothing the older schema can keep.
    _unfenced(f"DELETE FROM {MEMORY_TOMBSTONES} WHERE embedding_sealed IS NULL")
    with op.batch_alter_table(MEMORY_TOMBSTONES) as batch:
        batch.drop_constraint("check_memory_tombstones_kept", type_="check")
        batch.drop_constraint("check_memory_tombstones_embedding", type_="check")
        batch.alter_column("embedding_model", existing_type=sa.String(length=255), nullable=False)
        batch.alter_column("embedding_sealed", existing_type=sa.Text(), nullable=False)
        batch.drop_column("text_hash")


def _unfenced(statement: str) -> None:
    """Run ``statement`` over every row of the fenced table, whatever workspace the session names."""
    if op.get_bind().dialect.name != "postgresql":
        op.execute(statement)
        return
    op.execute(f"ALTER TABLE {MEMORY_TOMBSTONES} NO FORCE ROW LEVEL SECURITY")
    op.execute(statement)
    op.execute(f"ALTER TABLE {MEMORY_TOMBSTONES} FORCE ROW LEVEL SECURITY")
