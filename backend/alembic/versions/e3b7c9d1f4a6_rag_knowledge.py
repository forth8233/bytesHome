"""RAG 向量常识库表

Revision ID: e3b7c9d1f4a6
Revises: a5b1e9c7d3f2
Create Date: 2026-11-19 10:00:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "e3b7c9d1f4a6"
down_revision: str | None = "a5b1e9c7d3f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rag_knowledge",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=128), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("tags", sa.String(length=128), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("embedding", sa.LargeBinary(), nullable=True),
        sa.Column("embedding_dim", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["member_id"], ["member.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("member_id", "title", name="uq_rag_member_title"),
    )
    op.create_index(
        op.f("ix_rag_member_enabled"), "rag_knowledge", ["member_id", "enabled"]
    )
    op.create_index(op.f("ix_rag_knowledge_member_id"), "rag_knowledge", ["member_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_rag_knowledge_member_id"), table_name="rag_knowledge")
    op.drop_index(op.f("ix_rag_member_enabled"), table_name="rag_knowledge")
    op.drop_table("rag_knowledge")