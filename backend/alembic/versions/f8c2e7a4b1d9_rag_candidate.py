"""rag_candidate 常识积累候选池表

Revision ID: f8c2e7a4b1d9
Revises: e3b7c9d1f4a6
Create Date: 2026-11-20 10:00:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "f8c2e7a4b1d9"
down_revision: str | None = "e3b7c9d1f4a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rag_candidate",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=128), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("tags", sa.String(length=128), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("frequency", sa.Integer(), nullable=False),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["member_id"], ["member.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key", name="uq_rag_candidate_dedupe"),
    )
    op.create_index(
        op.f("ix_rag_candidate_status"), "rag_candidate", ["status"]
    )
    op.create_index(op.f("ix_rag_candidate_member_id"), "rag_candidate", ["member_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_rag_candidate_member_id"), table_name="rag_candidate")
    op.drop_index(op.f("ix_rag_candidate_status"), table_name="rag_candidate")
    op.drop_table("rag_candidate")