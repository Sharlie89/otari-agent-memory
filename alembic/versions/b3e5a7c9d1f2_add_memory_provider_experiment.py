"""Add the memory provider comparison: two provider columns on the settings and the events it counts.

- ``memory_workspace_settings.experiment_baseline_provider`` / ``experiment_challenger_provider``: the opaque
  provider ids arm A and arm B of a provider comparison are served by; both null for a memory-vs-none experiment.
  A comparison needs the two to differ.
- ``memory_provider_events``: one row per recall, search or write a provider answered for a session in an
  experiment arm, with its outcome and latency, never content. Fenced by workspace under forced row-level
  security, as the other memory tables are.

Revision ID: b3e5a7c9d1f2
Revises: b3e8f1a6c2d4
Create Date: 2026-11-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3e5a7c9d1f2"
down_revision: str | Sequence[str] | None = "b3e8f1a6c2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_PROVIDER_EVENTS = "memory_provider_events"
MEMORY_WORKSPACE_SETTINGS = "memory_workspace_settings"

_CURRENT_WORKSPACE = "NULLIF(current_setting('otari.memory_workspace', true), '')::uuid"


def upgrade() -> None:
    with op.batch_alter_table(MEMORY_WORKSPACE_SETTINGS) as batch:
        batch.add_column(sa.Column("experiment_baseline_provider", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("experiment_challenger_provider", sa.String(length=64), nullable=True))
        batch.create_check_constraint(
            "check_memory_settings_experiment_providers",
            "(experiment_challenger_provider IS NULL) = (experiment_baseline_provider IS NULL)",
        )
        batch.create_check_constraint(
            "check_memory_settings_experiment_providers_differ",
            "experiment_challenger_provider IS NULL OR experiment_challenger_provider <> experiment_baseline_provider",
        )

    op.create_table(
        MEMORY_PROVIDER_EVENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("arm", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("results", sa.Integer(), nullable=True),
        sa.Column("write_state", sa.String(length=16), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_memory_provider_events_workspace_created_at", MEMORY_PROVIDER_EVENTS, ["workspace_id", "created_at"]
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"ALTER TABLE {MEMORY_PROVIDER_EVENTS} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {MEMORY_PROVIDER_EVENTS} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {MEMORY_PROVIDER_EVENTS}_workspace ON {MEMORY_PROVIDER_EVENTS} "
            f"USING (workspace_id = {_CURRENT_WORKSPACE}) WITH CHECK (workspace_id = {_CURRENT_WORKSPACE})"
        )


def downgrade() -> None:
    # Dropping the table drops its policy with it.
    op.drop_index("ix_memory_provider_events_workspace_created_at", table_name=MEMORY_PROVIDER_EVENTS)
    op.drop_table(MEMORY_PROVIDER_EVENTS)
    with op.batch_alter_table(MEMORY_WORKSPACE_SETTINGS) as batch:
        batch.drop_constraint("check_memory_settings_experiment_providers_differ", type_="check")
        batch.drop_constraint("check_memory_settings_experiment_providers", type_="check")
        batch.drop_column("experiment_challenger_provider")
        batch.drop_column("experiment_baseline_provider")
