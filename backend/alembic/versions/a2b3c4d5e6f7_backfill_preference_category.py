"""回填 member_preference 空分类：修复对话记忆抽取未写 category 的历史习惯

LLM 抽取写入的偏好此前没有携带 category，导致全部落在「未分类」。
按 key 首段域回填，规则与 app.memory.service.DOMAIN_CATEGORY 保持一致。

Revision ID: a2b3c4d5e6f7
Revises: c9d0e1f2a3b4
Create Date: 2026-12-25 16:30:00.000000
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "a2b3c4d5e6f7"
down_revision: str | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATEGORY_BY_PREFIX = {
    "member": "member",
    "lifestyle": "lifestyle",
    "routine": "routine",
    "climate": "environment",
    "light": "environment",
    "cover": "environment",
    "curtain": "environment",
    "environment": "environment",
    "space": "space",
    "event": "event",
    "scene": "device",
    "device": "device",
    "media": "device",
    "energy": "energy",
}


def upgrade() -> None:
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
    # 数据回填不需要回退：清空会把已归类习惯重新变成未分类
    pass
