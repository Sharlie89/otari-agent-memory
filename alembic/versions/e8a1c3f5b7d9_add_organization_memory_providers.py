"""Let an organization connect memory providers of its own: ``memory_providers.organization_id``.

Null for the deployment's providers, which every organization may choose, and the organization's id for one it
connected itself, which only it and its workspaces see. Such a row goes with its organization.

A name was unique across the table; it is now unique among the deployment's providers, and among each
organization's, so one organization's names neither collide with nor reveal another's. Two partial unique
indexes say so, and a check keeps an organization's provider from being the deployment's default.

Dropping the old unique constraint and adding the foreign key need a table rebuild on SQLite, so they go
through ``batch_alter_table`` with an explicit ``copy_from`` that declares the table completely: a constraint or
index left out of it is one the rebuild drops.

Downgrading removes every organization's own providers, after sending each level that chose one back to
inheriting, since the old unique name could not hold them.

Revision ID: e8a1c3f5b7d9
Revises: d5e7f9a1b3c6
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a1c3f5b7d9"
down_revision: str | Sequence[str] | None = "d5e7f9a1b3c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MEMORY_PROVIDERS = "memory_providers"
_NAME_KEY = "memory_providers_name_key"
_ORGANIZATION_FK = "memory_providers_organization_id_fkey"
_ORGANIZATION_INDEX = "ix_memory_providers_organization_id"
_DEPLOYMENT_NAME_INDEX = "uq_memory_providers_deployment_name"
_ORGANIZATION_NAME_INDEX = "uq_memory_providers_organization_name"
_OWNED_NOT_DEFAULT = "check_memory_providers_owned_not_default"
_DEFAULT_INDEX = "uq_memory_providers_default"


def _providers(*, owned: bool) -> sa.Table:
    """``memory_providers`` as it stands on one side of this revision, for ``copy_from``."""
    meta = sa.MetaData()
    columns: list[sa.schema.SchemaItem] = [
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
        sa.Column("options", sa.JSON(), nullable=True),
        sa.Column("call_pricing", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("routing_locality IN ('local', 'private', 'cloud')", name="check_memory_providers_locality"),
        sa.Index(
            _DEFAULT_INDEX,
            "is_default",
            unique=True,
            sqlite_where=sa.text("is_default"),
            postgresql_where=sa.text("is_default"),
        ),
    ]
    if owned:
        columns += [
            sa.Column("organization_id", sa.Uuid(), nullable=True),
            sa.ForeignKeyConstraint(
                ["organization_id"], ["organization.id"], name=_ORGANIZATION_FK, ondelete="CASCADE"
            ),
            sa.CheckConstraint("organization_id IS NULL OR NOT is_default", name=_OWNED_NOT_DEFAULT),
        ]
    else:
        columns.append(sa.UniqueConstraint("name", name=_NAME_KEY))
    return sa.Table(MEMORY_PROVIDERS, meta, *columns)


def upgrade() -> None:
    with op.batch_alter_table(MEMORY_PROVIDERS, copy_from=_providers(owned=False)) as batch:
        batch.drop_constraint(_NAME_KEY, type_="unique")
        batch.add_column(sa.Column("organization_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(_ORGANIZATION_FK, "organization", ["organization_id"], ["id"], ondelete="CASCADE")
        batch.create_check_constraint(_OWNED_NOT_DEFAULT, "organization_id IS NULL OR NOT is_default")
    op.create_index(_ORGANIZATION_INDEX, MEMORY_PROVIDERS, ["organization_id"])
    op.create_index(
        _DEPLOYMENT_NAME_INDEX,
        MEMORY_PROVIDERS,
        ["name"],
        unique=True,
        sqlite_where=sa.text("organization_id IS NULL"),
        postgresql_where=sa.text("organization_id IS NULL"),
    )
    op.create_index(
        _ORGANIZATION_NAME_INDEX,
        MEMORY_PROVIDERS,
        ["organization_id", "name"],
        unique=True,
        sqlite_where=sa.text("organization_id IS NOT NULL"),
        postgresql_where=sa.text("organization_id IS NOT NULL"),
    )


def downgrade() -> None:
    owned = "SELECT id FROM memory_providers WHERE organization_id IS NOT NULL"
    for table in ("memory_workspace_settings", "memory_organization_settings"):
        op.execute(
            f"UPDATE {table} SET provider_mode = 'inherit', provider_id = NULL "  # noqa: S608 - constant names
            f"WHERE provider_id IN ({owned})"
        )
    op.execute("DELETE FROM memory_providers WHERE organization_id IS NOT NULL")
    op.drop_index(_ORGANIZATION_NAME_INDEX, table_name=MEMORY_PROVIDERS)
    op.drop_index(_DEPLOYMENT_NAME_INDEX, table_name=MEMORY_PROVIDERS)
    op.drop_index(_ORGANIZATION_INDEX, table_name=MEMORY_PROVIDERS)
    with op.batch_alter_table(MEMORY_PROVIDERS, copy_from=_providers(owned=True)) as batch:
        batch.drop_constraint(_OWNED_NOT_DEFAULT, type_="check")
        batch.drop_constraint(_ORGANIZATION_FK, type_="foreignkey")
        batch.drop_column("organization_id")
        batch.create_unique_constraint(_NAME_KEY, ["name"])
