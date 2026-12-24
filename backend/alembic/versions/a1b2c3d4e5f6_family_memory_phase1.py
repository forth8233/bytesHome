"""family memory phase 1: person model, space, family_event, preference category

Revision ID: a1b2c3d4e5f6
Revises: f7a0c6e4b2d8
Create Date: 2026-12-24 22:40:00.000000

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "a1b2c3d4e5f6"
down_revision: str | None = "f7a0c6e4b2d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# key 首段 -> 8 类家庭记忆 category（存量回填，其余留空）
_CATEGORY_BY_PREFIX = {
    "climate": "environment",
    "light": "environment",
    "scene": "device",
    "device": "device",
    "routine": "routine",
    "energy": "energy",
    "lifestyle": "lifestyle",
}


def upgrade() -> None:
    op.create_table(
        "space",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("floor", sa.String(length=32), nullable=True),
        sa.Column("room_type", sa.String(length=32), nullable=False, server_default="normal"),
        sa.Column("primary_member_id", sa.Integer(), nullable=True),
        sa.Column("entity_prefix", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["primary_member_id"], ["member.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "family_event",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=128), nullable=False),
        sa.Column("event_date", sa.Date(), nullable=False),
        sa.Column("recurrence", sa.String(length=16), nullable=False, server_default="yearly"),
        sa.Column("remind_days_before", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("member_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    # Member 扩为人的模型
    op.add_column(
        "member",
        sa.Column("relation", sa.String(length=16), nullable=False, server_default="other"),
    )
    op.add_column("member", sa.Column("birth_year", sa.Integer(), nullable=True))
    op.add_column(
        "member",
        sa.Column("age_group", sa.String(length=16), nullable=False, server_default="adult"),
    )
    # SQLite 加带 FK 的列需 batch 模式
    with op.batch_alter_table("member") as batch_op:
        batch_op.add_column(sa.Column("home_room_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_member_home_room", "space", ["home_room_id"], ["id"], ondelete="SET NULL"
        )
    op.add_column(
        "member",
        sa.Column("is_resident", sa.Boolean(), nullable=False, server_default=sa.true()),
    )

    # MemberPreference 补三列
    op.add_column(
        "member_preference",
        sa.Column("category", sa.String(length=16), nullable=False, server_default=""),
    )
    op.add_column("member_preference", sa.Column("valid_until", sa.DateTime(), nullable=True))
    op.add_column(
        "member_preference",
        sa.Column("evidence_count", sa.Integer(), nullable=False, server_default="0"),
    )

    # 存量回填：按 key 首段映射 category
    bind = op.get_bind()
    for prefix, category in _CATEGORY_BY_PREFIX.items():
        bind.execute(
            sa.text(
                "UPDATE member_preference SET category = :category "
                "WHERE category = '' AND key LIKE :pattern"
            ),
            {"category": category, "pattern": f"{prefix}.%"},
        )


def downgrade() -> None:
    op.drop_column("member_preference", "evidence_count")
    op.drop_column("member_preference", "valid_until")
    op.drop_column("member_preference", "category")

    op.drop_column("member", "is_resident")
    with op.batch_alter_table("member") as batch_op:
        batch_op.drop_constraint("fk_member_home_room", type_="foreignkey")
        batch_op.drop_column("home_room_id")
    op.drop_column("member", "age_group")
    op.drop_column("member", "birth_year")
    op.drop_column("member", "relation")

    op.drop_table("family_event")
    op.drop_table("space")
