"""V2.3 空间中心管理：空间扩展列 + 关系/放置/能力/目标/策略/成员关系/影子/技能表。

Revision ID: f1a2b3c4d5e6
Revises: e5f6a7b8c9d0
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: str | tuple[str, ...] | None = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None

SPACE_COLS = [
    ("space_type", sa.String(24), "room"), ("aliases_json", sa.Text(), "[]"),
    ("physical", sa.Boolean(), True), ("privacy_level", sa.String(16), "normal"),
    ("usage_type", sa.String(32), ""), ("enabled", sa.Boolean(), True),
    ("configuration_version", sa.Integer(), 1),
]


def upgrade() -> None:
    with op.batch_alter_table("space") as batch:
        for name, type_, default in SPACE_COLS:
            batch.add_column(sa.Column(name, type_, nullable=False, server_default=str(default).lower() if isinstance(default, bool) else str(default)))
        batch.add_column(sa.Column("parent_space_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("ha_area_id", sa.String(128), nullable=True))
        batch.add_column(sa.Column("ha_floor_id", sa.String(128), nullable=True))
        batch.add_column(sa.Column("updated_at", sa.DateTime(), nullable=True))
        batch.create_foreign_key("fk_space_parent", "space", ["parent_space_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_space_parent_space_id", "space", ["parent_space_id"])
    op.create_index("ix_space_ha_area_id", "space", ["ha_area_id"])
    op.create_table("space_relation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("from_space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="CASCADE"), nullable=False),
        sa.Column("to_space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="CASCADE"), nullable=False),
        sa.Column("relation_type", sa.String(24), nullable=False),
        sa.Column("source", sa.String(24), nullable=False, server_default="manual"),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("valid_to", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("from_space_id", "to_space_id", "relation_type", name="uq_space_relation"))
    op.create_table("device_placement",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("device_id", sa.String(128), nullable=False),
        sa.Column("entity_id", sa.String(160), nullable=False, server_default=""),
        sa.Column("physical_space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="SET NULL"), nullable=True),
        sa.Column("management_space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="SET NULL"), nullable=True),
        sa.Column("control_scope_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("observation_scope_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("load_type", sa.String(32), nullable=False, server_default="unknown"),
        sa.Column("placement_source", sa.String(24), nullable=False, server_default="manual"),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("verified_by_user", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("valid_to", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False))
    op.create_table("capability",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("device_id", sa.String(128), nullable=False),
        sa.Column("entity_id", sa.String(160), nullable=False, server_default=""),
        sa.Column("capability_type", sa.String(64), nullable=False),
        sa.Column("domain", sa.String(24), nullable=False, server_default=""),
        sa.Column("supported_actions_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("constraints_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("risk_class", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("load_type", sa.String(32), nullable=False, server_default="unknown"),
        sa.Column("reversible", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("requires_confirmation", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("availability", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("space_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("verified_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("device_id", "capability_type", name="uq_capability_device_type"))
    op.create_table("environment_goal",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="CASCADE"), nullable=False),
        sa.Column("domain", sa.String(24), nullable=False),
        sa.Column("metric", sa.String(48), nullable=False),
        sa.Column("target_value", sa.Float(), nullable=True),
        sa.Column("target_min", sa.Float(), nullable=True),
        sa.Column("target_max", sa.Float(), nullable=True),
        sa.Column("deadband", sa.Float(), nullable=False, server_default="0"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("applicable_activity_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("applicable_time_windows_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("member_scope_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("source", sa.String(32), nullable=False, server_default="explicit_user"),
        sa.Column("approval_status", sa.String(16), nullable=False, server_default="approved"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("member.id", ondelete="SET NULL"), nullable=True),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False))
    op.create_table("environment_policy",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False, server_default=""),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("member.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source", sa.String(24), nullable=False, server_default="user"),
        sa.Column("space_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("domains_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("capability_types_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("allowed_actions_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("thresholds_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("time_windows_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("max_frequency_per_day", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False))
    op.create_table("space_membership",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("member_id", sa.Integer(), sa.ForeignKey("member.id", ondelete="CASCADE"), nullable=False),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="CASCADE"), nullable=False),
        sa.Column("relation_type", sa.String(24), nullable=False, server_default="regular_user"),
        sa.Column("access_level", sa.String(16), nullable=False, server_default="view"),
        sa.Column("valid_from", sa.DateTime(), nullable=False),
        sa.Column("valid_to", sa.DateTime(), nullable=True),
        sa.Column("consent_ref", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("member_id", "space_id", "relation_type", name="uq_space_membership"))
    op.create_table("shadow_assessment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("space.id", ondelete="CASCADE"), nullable=False),
        sa.Column("domain", sa.String(24), nullable=False),
        sa.Column("metric", sa.String(48), nullable=False, server_default=""),
        sa.Column("observed_value", sa.Float(), nullable=True),
        sa.Column("gap_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("candidates_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("explanation", sa.Text(), nullable=False, server_default=""),
        sa.Column("matched_manual", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False))
    op.create_table("skill_registration",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("skill_key", sa.String(64), nullable=False),
        sa.Column("name", sa.String(128), nullable=False, server_default=""),
        sa.Column("version", sa.String(32), nullable=False, server_default="0.1.0"),
        sa.Column("permissions_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("domains_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("member.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("skill_key", name="uq_skill_key"))


def downgrade() -> None:
    for table in ("skill_registration", "shadow_assessment", "space_membership",
                  "environment_policy", "environment_goal", "capability",
                  "device_placement", "space_relation"):
        op.drop_table(table)
    op.drop_index("ix_space_ha_area_id", table_name="space")
    op.drop_index("ix_space_parent_space_id", table_name="space")
    with op.batch_alter_table("space") as batch:
        batch.drop_constraint("fk_space_parent", type_="foreignkey")
        for name in ("updated_at", "ha_floor_id", "ha_area_id", "parent_space_id",
                     "configuration_version", "enabled", "usage_type",
                     "privacy_level", "physical", "aliases_json", "space_type"):
            batch.drop_column(name)
