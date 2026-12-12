"""Add a workspace's automatic recall switches, and its offer of memory to every request.

- ``offer_to_every_request``: offer memory's tools to every request a member
  sends through the gateway, not only to one that asks for them.
- ``auto_recall``: search memory for each request's newest user turn and hand the
  model what is alike enough, with no tool call; with ``recall_min_similarity``
  (0.3-0.99) and ``recall_max_entries`` (1-5) bounding what it hands over.
- ``recall_rerank``, ``recall_min_relevance`` (0.05-0.99) and
  ``recall_rerank_skip_similarity`` (0.3-0.99 or null): check relevance with the
  deployment's rerank model, the score an entry must reach, and how alike the
  most alike entry must be for the check to be skipped.

Revision ID: c601120de27b
Revises: e96b96796b94
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c601120de27b"
down_revision: str | Sequence[str] | None = "e96b96796b94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_WORKSPACE_SETTINGS = "memory_workspace_settings"


def upgrade() -> None:
    with op.batch_alter_table(MEMORY_WORKSPACE_SETTINGS) as batch:
        batch.add_column(sa.Column("offer_to_every_request", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch.add_column(sa.Column("auto_recall", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch.add_column(sa.Column("recall_min_similarity", sa.Float(), server_default="0.65", nullable=False))
        batch.add_column(sa.Column("recall_max_entries", sa.Integer(), server_default="3", nullable=False))
        batch.add_column(sa.Column("recall_rerank", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch.add_column(sa.Column("recall_min_relevance", sa.Float(), server_default="0.8", nullable=False))
        batch.add_column(sa.Column("recall_rerank_skip_similarity", sa.Float(), nullable=True))
        batch.create_check_constraint(
            "check_memory_settings_recall_similarity", "recall_min_similarity BETWEEN 0.3 AND 0.99"
        )
        batch.create_check_constraint("check_memory_settings_recall_entries", "recall_max_entries BETWEEN 1 AND 5")
        batch.create_check_constraint(
            "check_memory_settings_recall_relevance", "recall_min_relevance BETWEEN 0.05 AND 0.99"
        )
        batch.create_check_constraint(
            "check_memory_settings_rerank_skip",
            "recall_rerank_skip_similarity IS NULL OR recall_rerank_skip_similarity BETWEEN 0.3 AND 0.99",
        )


def downgrade() -> None:
    with op.batch_alter_table(MEMORY_WORKSPACE_SETTINGS) as batch:
        batch.drop_constraint("check_memory_settings_rerank_skip", type_="check")
        batch.drop_constraint("check_memory_settings_recall_relevance", type_="check")
        batch.drop_constraint("check_memory_settings_recall_entries", type_="check")
        batch.drop_constraint("check_memory_settings_recall_similarity", type_="check")
        batch.drop_column("recall_rerank_skip_similarity")
        batch.drop_column("recall_min_relevance")
        batch.drop_column("recall_rerank")
        batch.drop_column("recall_max_entries")
        batch.drop_column("recall_min_similarity")
        batch.drop_column("auto_recall")
        batch.drop_column("offer_to_every_request")
