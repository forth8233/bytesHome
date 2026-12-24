"""V2.0 8.3 习惯抑制标记：habit_suppression 表。

Revision ID: e5f6a7b8c9d0
Revises: d7f8a9b0c1e2
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | tuple[str, ...] | None = "d7f8a9b0c1e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "habit_suppression",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False, server_default="member"),
        sa.Column("member_id", sa.Integer(),
                  sa.ForeignKey("member.id", ondelete="CASCADE"), nullable=True),
        sa.Column("category", sa.String(16), nullable=False, server_default=""),
        sa.Column("created_by", sa.Integer(),
                  sa.ForeignKey("member.id", ondelete="SET NULL"), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("key", "scope", "member_id",
                            name="uq_habit_suppression_key_scope_member"),
    )
    op.create_index("ix_habit_suppression_key", "habit_suppression", ["key"])
    op.create_index("ix_habit_suppression_member_id", "habit_suppression",
                    ["member_id"])


def downgrade() -> None:
    op.drop_index("ix_habit_suppression_member_id",
                  table_name="habit_suppression")
    op.drop_index("ix_habit_suppression_key", table_name="habit_suppression")
    op.drop_table("habit_suppression")
