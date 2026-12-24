"""M0 可信底座：decision_source / notify_delivered / origin。

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "c3d4e5f6a7b8"
down_revision: str | tuple[str, ...] | None = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proposal", sa.Column("decision_source", sa.String(16), nullable=False, server_default=""))
    op.add_column("proposal", sa.Column("notify_delivered", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("processed_event_log", sa.Column("origin", sa.String(24), nullable=False, server_default="unknown"))


def downgrade() -> None:
    op.drop_column("processed_event_log", "origin")
    op.drop_column("proposal", "notify_delivered")
    op.drop_column("proposal", "decision_source")
