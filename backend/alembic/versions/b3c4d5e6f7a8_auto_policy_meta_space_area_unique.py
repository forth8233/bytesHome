"""auto_policy 展示元数据 + space.ha_area_id 唯一索引

AutoPolicy 列表刷新后丢失 domain/service/entity_id/data，补列保存；
一个 HA 区域只能关联一个空间，避免 PATCH 把同一区域映射到多个空间。

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-12-25 18:10:00.000000
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "b3c4d5e6f7a8"
down_revision: str | None = "a2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("auto_policy", sa.Column("domain", sa.String(length=32), nullable=False, server_default=""))
    op.add_column("auto_policy", sa.Column("service", sa.String(length=32), nullable=False, server_default=""))
    op.add_column("auto_policy", sa.Column("entity_id", sa.String(length=160), nullable=True))
    op.add_column("auto_policy", sa.Column("data_json", sa.Text(), nullable=False, server_default="{}"))
    op.create_index("ux_space_ha_area_id", "space", ["ha_area_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ux_space_ha_area_id", table_name="space")
    op.drop_column("auto_policy", "data_json")
    op.drop_column("auto_policy", "entity_id")
    op.drop_column("auto_policy", "service")
    op.drop_column("auto_policy", "domain")
