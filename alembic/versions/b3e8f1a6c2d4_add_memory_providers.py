"""Add memory providers, and which one an organization and a workspace use.

- ``memory_providers``: another company's memory service a deployment
  connected: its type, name, address, key (encrypted), declared routing
  locality, whether it is on, whether it is the deployment's default, and the
  capabilities it declared. At most one is the default.
- ``memory_organization_settings``: ``provider_mode`` (inherit, builtin or
  external) and ``provider_id``, whether its workspaces may choose their own
  (``workspaces_choose_provider``), and the localities it allows.
- ``memory_workspace_settings``: ``provider_mode`` and ``provider_id``, and each
  provider's own settings as the workspace chose them (``provider_settings``), and
  whether its choice was pinned when a change above it would have moved it
  (``provider_pinned``).

A provider a level chose is restricted from deletion rather than cascaded, so
no level loses its provider without someone choosing another.

Revision ID: b3e8f1a6c2d4
Revises: 74ee86cd94e7
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3e8f1a6c2d4"
down_revision: str | Sequence[str] | None = "74ee86cd94e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_PROVIDERS = "memory_providers"
MEMORY_ORGANIZATION_SETTINGS = "memory_organization_settings"
MEMORY_WORKSPACE_SETTINGS = "memory_workspace_settings"

_MODES = "provider_mode IN ('inherit', 'builtin', 'external')"
_PROVIDER_MATCHES_MODE = "(provider_mode = 'external') = (provider_id IS NOT NULL)"


def upgrade() -> None:
    op.create_table(
        MEMORY_PROVIDERS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("api_base", sa.String(length=1024), nullable=True),
        sa.Column("encrypted_api_key", sa.Text(), nullable=True),
        sa.Column("api_key_last4", sa.String(length=4), nullable=True),
        sa.Column("routing_locality", sa.String(length=16), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("capabilities", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("capabilities_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("routing_locality IN ('local', 'private', 'cloud')", name="check_memory_providers_locality"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_index(
        "uq_memory_providers_default",
        MEMORY_PROVIDERS,
        ["is_default"],
        unique=True,
        sqlite_where=sa.text("is_default"),
        postgresql_where=sa.text("is_default"),
    )

    with op.batch_alter_table(MEMORY_ORGANIZATION_SETTINGS) as batch:
        batch.add_column(sa.Column("provider_mode", sa.String(length=16), server_default="inherit", nullable=False))
        batch.add_column(sa.Column("provider_id", sa.Uuid(), nullable=True))
        batch.add_column(
            sa.Column("workspaces_choose_provider", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch.add_column(sa.Column("allowed_localities", sa.JSON(), nullable=True))
        batch.create_foreign_key(
            "memory_organization_settings_provider_id_fkey",
            MEMORY_PROVIDERS,
            ["provider_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch.create_index("ix_memory_organization_settings_provider_id", ["provider_id"])
        batch.create_check_constraint("check_memory_organization_settings_provider_mode", _MODES)
        batch.create_check_constraint("check_memory_organization_settings_provider", _PROVIDER_MATCHES_MODE)

    with op.batch_alter_table(MEMORY_WORKSPACE_SETTINGS) as batch:
        batch.add_column(sa.Column("provider_mode", sa.String(length=16), server_default="inherit", nullable=False))
        batch.add_column(sa.Column("provider_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("provider_settings", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("provider_pinned", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch.create_foreign_key(
            "memory_workspace_settings_provider_id_fkey",
            MEMORY_PROVIDERS,
            ["provider_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch.create_index("ix_memory_workspace_settings_provider_id", ["provider_id"])
        batch.create_check_constraint("check_memory_settings_provider_mode", _MODES)
        batch.create_check_constraint("check_memory_settings_provider", _PROVIDER_MATCHES_MODE)


def downgrade() -> None:
    with op.batch_alter_table(MEMORY_WORKSPACE_SETTINGS) as batch:
        batch.drop_constraint("check_memory_settings_provider", type_="check")
        batch.drop_constraint("check_memory_settings_provider_mode", type_="check")
        batch.drop_index("ix_memory_workspace_settings_provider_id")
        batch.drop_constraint("memory_workspace_settings_provider_id_fkey", type_="foreignkey")
        batch.drop_column("provider_pinned")
        batch.drop_column("provider_settings")
        batch.drop_column("provider_id")
        batch.drop_column("provider_mode")

    with op.batch_alter_table(MEMORY_ORGANIZATION_SETTINGS) as batch:
        batch.drop_constraint("check_memory_organization_settings_provider", type_="check")
        batch.drop_constraint("check_memory_organization_settings_provider_mode", type_="check")
        batch.drop_index("ix_memory_organization_settings_provider_id")
        batch.drop_constraint("memory_organization_settings_provider_id_fkey", type_="foreignkey")
        batch.drop_column("allowed_localities")
        batch.drop_column("workspaces_choose_provider")
        batch.drop_column("provider_id")
        batch.drop_column("provider_mode")

    op.drop_index("uq_memory_providers_default", table_name=MEMORY_PROVIDERS)
    op.drop_table(MEMORY_PROVIDERS)
