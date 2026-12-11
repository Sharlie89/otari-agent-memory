"""Rejoin main's migration head and agent memory's into one, a second time.

Main went on after the first rejoin (``62f1e2f1da02``): ``f3c7a81d4e52`` (the
membership column naming why it ended) is main's head and ``e8a1c3f5b7d9`` (an
organization's own memory providers) is memory's. They touch different tables,
but leaving both as heads makes ``alembic upgrade head`` refuse to run at all
("Multiple head revisions are present").

This revision has no schema of its own. It only names both parents, so ``head``
resolves to a single revision again and the two branches apply in either order.
As at every merge point, ``alembic downgrade -1`` from here is ambiguous;
downgrade to a named revision instead.

Revision ID: a2f28f416d2b
Revises: e8a1c3f5b7d9, f3c7a81d4e52
Create Date: 2026-12-12
"""

from collections.abc import Sequence

revision: str = "a2f28f416d2b"
down_revision: str | Sequence[str] | None = ("e8a1c3f5b7d9", "f3c7a81d4e52")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Nothing to apply: this revision only rejoins the two branches."""


def downgrade() -> None:
    """Nothing to undo: this revision only rejoins the two branches."""
