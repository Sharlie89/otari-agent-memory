"""Add ``memory_provider_calls`` and ``memory_providers.call_pricing``: what each call to a memory provider cost.

- ``memory_provider_calls``: one row per call Otari made to a memory provider it does not run, with its operation,
  outcome, latency and, where the provider has a rate, its cost, which is charged to the budgets of the key,
  member and workspace that caused it in the same transaction. It keeps no content. Usage rows, not memory: it
  is read across the workspaces a caller may see, so it is not under memory's row-level security.
- ``memory_providers.call_pricing``: the rate an operator set a provider, per call or per operation. Null for
  every provider stored before this revision, whose calls are counted and timed and never priced.

Revision ID: d5e7f9a1b3c6
Revises: c4d2a8e6f1b3
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5e7f9a1b3c6"
down_revision: str | Sequence[str] | None = "c4d2a8e6f1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_PROVIDERS = "memory_providers"
MEMORY_PROVIDER_CALLS = "memory_provider_calls"

_OPERATIONS = ("recall", "search", "get", "add", "forget", "confirm", "flag", "erase")
_OUTCOMES = ("ok", "pending", "held", "not_found", "unsupported", "timeout", "error", "cancelled", "over_budget")


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def upgrade() -> None:
    with op.batch_alter_table(MEMORY_PROVIDERS) as batch:
        batch.add_column(sa.Column("call_pricing", sa.JSON(), nullable=True))

    op.create_table(
        MEMORY_PROVIDER_CALLS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("provider_id", sa.Uuid(), nullable=True),
        sa.Column("provider_name", sa.String(length=64), nullable=False),
        sa.Column("provider_type", sa.String(length=32), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("results", sa.Integer(), nullable=True),
        sa.Column("api_key_id", sa.String(), nullable=True),
        sa.Column("member_id", sa.Uuid(), nullable=True),
        sa.Column("session_id", sa.String(length=255), nullable=True),
        sa.Column("cost", sa.Numeric(18, 6), nullable=True),
        sa.Column("counts_toward_budget", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_one_of("operation", _OPERATIONS), name="check_memory_provider_calls_operation"),
        sa.CheckConstraint(_one_of("outcome", _OUTCOMES), name="check_memory_provider_calls_outcome"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["memory_providers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["member_id"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_memory_provider_calls_workspace_created_at", MEMORY_PROVIDER_CALLS, ["workspace_id", "created_at"]
    )
    op.create_index("ix_memory_provider_calls_provider_id", MEMORY_PROVIDER_CALLS, ["provider_id"])
    op.create_index("ix_memory_provider_calls_api_key_id", MEMORY_PROVIDER_CALLS, ["api_key_id"])
    op.create_index("ix_memory_provider_calls_member_id", MEMORY_PROVIDER_CALLS, ["member_id"])


def downgrade() -> None:
    op.drop_index("ix_memory_provider_calls_member_id", table_name=MEMORY_PROVIDER_CALLS)
    op.drop_index("ix_memory_provider_calls_api_key_id", table_name=MEMORY_PROVIDER_CALLS)
    op.drop_index("ix_memory_provider_calls_provider_id", table_name=MEMORY_PROVIDER_CALLS)
    op.drop_index("ix_memory_provider_calls_workspace_created_at", table_name=MEMORY_PROVIDER_CALLS)
    op.drop_table(MEMORY_PROVIDER_CALLS)
    with op.batch_alter_table(MEMORY_PROVIDERS) as batch:
        batch.drop_column("call_pricing")
