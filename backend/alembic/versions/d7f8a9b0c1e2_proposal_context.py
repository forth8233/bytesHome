"""V2.0 F7 决策快照：proposal.context_json。

Revision ID: d7f8a9b0c1e2
Revises: c3d4e5f6a7b8
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "d7f8a9b0c1e2"
down_revision: str | tuple[str, ...] | None = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "proposal",
        sa.Column("context_json", sa.Text(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("proposal", "context_json")
