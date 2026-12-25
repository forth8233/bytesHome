from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ts() -> Mapped[datetime]:
    return mapped_column(DateTime, default=utcnow, nullable=False)


class Member(Base):
    __tablename__ = "member"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(64), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default="member")
    # 人的模型（家庭记忆一期）：关系/年龄段/常住空间，喂给主动分级硬规则
    relation: Mapped[str] = mapped_column(String(16), default="other")
    birth_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    age_group: Mapped[str] = mapped_column(String(16), default="adult")
    home_room_id: Mapped[int | None] = mapped_column(
        ForeignKey("space.id", ondelete="SET NULL"), nullable=True
    )
    is_resident: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_service: Mapped[str | None] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = _ts()
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RefreshToken(Base):
    __tablename__ = "refresh_token"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    jti: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _ts()


class MemberPreference(Base):
    __tablename__ = "member_preference"
    __table_args__ = (UniqueConstraint("member_id", "key", name="uq_pref_member_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(128))
    value: Mapped[str] = mapped_column(Text)
    # 结构化偏好：domain 由 key 首段推导，value_json 承载与 value_type 一致的值
    domain: Mapped[str] = mapped_column(String(32), default="")
    source: Mapped[str] = mapped_column(String(16), default="manual")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    scope: Mapped[str] = mapped_column(String(16), default="member")
    value_type: Mapped[str] = mapped_column(String(16), default="text")
    value_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 家庭记忆一期：8 类分类 / 时效 / 行为验证次数（空 category 兼容存量）
    category: Mapped[str] = mapped_column(String(16), default="")
    valid_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    evidence_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = _ts()


class HabitSuppression(Base):
    """习惯抑制标记（V2.0 8.3）：删除习惯后防重学，用户可解除。

    key/scope/member_id 与被删 MemberPreference 对应；expires_at 为空 =
    直到手动解除。学习路径（空间观察/非手动偏好写入）命中活跃标记即跳过。
    """

    __tablename__ = "habit_suppression"
    __table_args__ = (
        UniqueConstraint("key", "scope", "member_id",
                         name="uq_habit_suppression_key_scope_member"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(128), index=True)
    scope: Mapped[str] = mapped_column(String(16), default="member")
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="CASCADE"), nullable=True, index=True)
    category: Mapped[str] = mapped_column(String(16), default="")
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = _ts()


class Space(Base):
    """空间信息：房间归谁、什么类型（elderly/child 等），主动推理先定空间归属。"""

    __tablename__ = "space"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    floor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    room_type: Mapped[str] = mapped_column(String(32), default="normal")
    primary_member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True
    )
    entity_prefix: Mapped[str] = mapped_column(String(128), default="")
    # V2.3 M1 静态空间模型
    space_type: Mapped[str] = mapped_column(String(24), default="room")
    parent_space_id: Mapped[int | None] = mapped_column(
        ForeignKey("space.id", ondelete="SET NULL"), nullable=True, index=True)
    aliases_json: Mapped[str] = mapped_column(Text, default="[]")
    physical: Mapped[bool] = mapped_column(Boolean, default=True)
    privacy_level: Mapped[str] = mapped_column(String(16), default="normal")
    usage_type: Mapped[str] = mapped_column(String(32), default="")
    ha_area_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    ha_floor_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    configuration_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class SpaceRelation(Base):
    """V2.3 空间关系；推断关系默认待确认，不作权限/安全依据。"""
    __tablename__ = "space_relation"
    __table_args__ = (UniqueConstraint("from_space_id", "to_space_id", "relation_type",
                                       name="uq_space_relation"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    from_space_id: Mapped[int] = mapped_column(ForeignKey("space.id", ondelete="CASCADE"), index=True)
    to_space_id: Mapped[int] = mapped_column(ForeignKey("space.id", ondelete="CASCADE"), index=True)
    relation_type: Mapped[str] = mapped_column(String(24))  # contains/adjacent/connected/member_of
    source: Mapped[str] = mapped_column(String(24), default="manual")
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    valid_from: Mapped[datetime] = _ts()
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = _ts()


class DevicePlacement(Base):
    """V2.3 设备位置/管理归属/控制与感知范围，分别维护。"""
    __tablename__ = "device_placement"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[str] = mapped_column(String(128), index=True)
    entity_id: Mapped[str] = mapped_column(String(160), default="", index=True)
    physical_space_id: Mapped[int | None] = mapped_column(ForeignKey("space.id", ondelete="SET NULL"), nullable=True)
    management_space_id: Mapped[int | None] = mapped_column(ForeignKey("space.id", ondelete="SET NULL"), nullable=True)
    control_scope_json: Mapped[str] = mapped_column(Text, default="[]")
    observation_scope_json: Mapped[str] = mapped_column(Text, default="[]")
    load_type: Mapped[str] = mapped_column(String(32), default="unknown")
    placement_source: Mapped[str] = mapped_column(String(24), default="manual")
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    verified_by_user: Mapped[bool] = mapped_column(Boolean, default=False)
    valid_from: Mapped[datetime] = _ts()
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class Capability(Base):
    """V2.3 能力目录：设备是能力提供者，未知负载禁止主动自动控制。"""
    __tablename__ = "capability"
    __table_args__ = (UniqueConstraint("device_id", "capability_type", name="uq_capability_device_type"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[str] = mapped_column(String(128), index=True)
    entity_id: Mapped[str] = mapped_column(String(160), default="", index=True)
    capability_type: Mapped[str] = mapped_column(String(64), index=True)
    domain: Mapped[str] = mapped_column(String(24), default="")
    supported_actions_json: Mapped[str] = mapped_column(Text, default="[]")
    constraints_json: Mapped[str] = mapped_column(Text, default="{}")
    risk_class: Mapped[str] = mapped_column(String(16), default="unknown")
    load_type: Mapped[str] = mapped_column(String(32), default="unknown")
    reversible: Mapped[bool] = mapped_column(Boolean, default=False)
    requires_confirmation: Mapped[bool] = mapped_column(Boolean, default=True)
    availability: Mapped[str] = mapped_column(String(16), default="unknown")
    space_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class EnvironmentGoal(Base):
    """V2.3 环境目标：显式边界；画像是学习偏好，冲突时目标优先。"""
    __tablename__ = "environment_goal"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("space.id", ondelete="CASCADE"), index=True)
    domain: Mapped[str] = mapped_column(String(24), index=True)
    metric: Mapped[str] = mapped_column(String(48))
    target_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    deadband: Mapped[float] = mapped_column(Float, default=0.0)
    priority: Mapped[int] = mapped_column(Integer, default=50)
    applicable_activity_json: Mapped[str] = mapped_column(Text, default="[]")
    applicable_time_windows_json: Mapped[str] = mapped_column(Text, default="[]")
    member_scope_json: Mapped[str] = mapped_column(Text, default="[]")
    source: Mapped[str] = mapped_column(String(32), default="explicit_user")
    approval_status: Mapped[str] = mapped_column(String(16), default="approved")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("member.id", ondelete="SET NULL"), nullable=True)
    valid_from: Mapped[datetime] = _ts()
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class EnvironmentPolicy(Base):
    """V2.3 Policy：仅用户主动创建，学习/LLM 不得创建或扩大。"""
    __tablename__ = "environment_policy"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(24), default="user")
    space_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    domains_json: Mapped[str] = mapped_column(Text, default="[]")
    capability_types_json: Mapped[str] = mapped_column(Text, default="[]")
    allowed_actions_json: Mapped[str] = mapped_column(Text, default="[]")
    thresholds_json: Mapped[str] = mapped_column(Text, default="{}")
    time_windows_json: Mapped[str] = mapped_column(Text, default="[]")
    max_frequency_per_day: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active/paused/revoked/expired
    valid_from: Mapped[datetime] = _ts()
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class SpaceMembership(Base):
    __tablename__ = "space_membership"
    __table_args__ = (UniqueConstraint("member_id", "space_id", "relation_type",
                                       name="uq_space_membership"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("space.id", ondelete="CASCADE"), index=True)
    relation_type: Mapped[str] = mapped_column(String(24), default="regular_user")
    access_level: Mapped[str] = mapped_column(String(16), default="view")  # none/view/control/manage
    valid_from: Mapped[datetime] = _ts()
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    consent_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = _ts()


class ShadowAssessment(Base):
    """V2.3 M3 影子评估记录：只算不执行，可回放。"""
    __tablename__ = "shadow_assessment"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey("space.id", ondelete="CASCADE"), index=True)
    domain: Mapped[str] = mapped_column(String(24), index=True)
    metric: Mapped[str] = mapped_column(String(48), default="")
    observed_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    gap_json: Mapped[str] = mapped_column(Text, default="{}")
    candidates_json: Mapped[str] = mapped_column(Text, default="[]")
    explanation: Mapped[str] = mapped_column(Text, default="")
    matched_manual: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = _ts()


class SkillRegistration(Base):
    """V2.3 M6 Skills 注册表雏形：只提交结构化请求，统一过 ActionGuard。"""
    __tablename__ = "skill_registration"
    __table_args__ = (UniqueConstraint("skill_key", name="uq_skill_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    skill_key: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128), default="")
    version: Mapped[str] = mapped_column(String(32), default="0.1.0")
    permissions_json: Mapped[str] = mapped_column(Text, default="[]")
    domains_json: Mapped[str] = mapped_column(Text, default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("member.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts()


class FamilyEvent(Base):
    """重要事件：纪念日/生日等，进主动提醒（L3），不进自动执行。"""

    __tablename__ = "family_event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    recurrence: Mapped[str] = mapped_column(String(16), default="yearly")
    remind_days_before: Mapped[int] = mapped_column(Integer, default=1)
    member_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = _ts()


class MemberEntityPermission(Base):
    __tablename__ = "member_entity_permission"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    entity_pattern: Mapped[str] = mapped_column(String(128))
    can_view: Mapped[bool] = mapped_column(Boolean, default=True)
    can_control: Mapped[bool] = mapped_column(Boolean, default=False)


class ProcessedEventLog(Base):
    __tablename__ = "processed_event_log"
    __table_args__ = (Index("ix_event_entity_time", "entity_id", "occurred_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), index=True)
    entity_id: Mapped[str] = mapped_column(String(128))
    event_type: Mapped[str] = mapped_column(String(32))
    old_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    risk_pre: Mapped[str] = mapped_column(String(16), default="low")
    # M0/F1：状态变化来源归因 agent/ha_automation/human_ui/human_physical/unknown
    origin: Mapped[str] = mapped_column(String(24), default="unknown")
    window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dropped_count: Mapped[int] = mapped_column(Integer, default=0)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    received_at: Mapped[datetime] = _ts()


class Proposal(Base):
    __tablename__ = "proposal"
    __table_args__ = (
        Index("ix_proposal_status_expire", "status", "expire_at"),
        Index("ix_proposal_dedupe_status", "dedupe_key", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(64), index=True)
    event_log_id: Mapped[int | None] = mapped_column(
        ForeignKey("processed_event_log.id", ondelete="SET NULL"), nullable=True
    )
    entity_id: Mapped[str] = mapped_column(String(128), default="")
    trace_id: Mapped[str] = mapped_column(String(64), default="")
    source: Mapped[str] = mapped_column(String(16), default="proposal")
    risk_level: Mapped[str] = mapped_column(String(16), default="low")
    risk_source: Mapped[str] = mapped_column(String(16), default="code")
    # V1.7-d 主动分级：默认 L2b/skip 保持现有全审批行为
    grade: Mapped[str] = mapped_column(String(8), default="L2b")
    timeout_default: Mapped[str] = mapped_column(String(8), default="skip")
    # M0/F2：决策来源 human/timeout/rule；超时执行不算采纳。空=未决策/存量
    decision_source: Mapped[str] = mapped_column(String(16), default="")
    # M0/F3：至少一个通知渠道发送成功才允许超时默认执行
    notify_delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    thought: Mapped[str] = mapped_column(Text, default="")
    suggestion: Mapped[str] = mapped_column(Text, default="")
    actions_json: Mapped[str] = mapped_column(Text, default="[]")
    # V2.0/F7：脱敏决策快照（触发/设备状态/召回偏好/在场/模型与版本），供错例回放
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True
    )
    expire_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    operated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    execution_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class UserFeedback(Base):
    __tablename__ = "user_feedback"
    __table_args__ = (
        UniqueConstraint(
            "member_id", "action_signature", "event_type", name="uq_feedback_member_sig_event"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    action_signature: Mapped[str] = mapped_column(String(64), index=True)
    decision: Mapped[str] = mapped_column(String(16))
    count: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_rejects: Mapped[int] = mapped_column(Integer, default=0)
    last_triggered_at: Mapped[datetime] = _ts()


class AutoPolicy(Base):
    __tablename__ = "auto_policy"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64))
    action_signature: Mapped[str] = mapped_column(String(64))
    # 展示用元数据：签名仍用于精确匹配，刷新页面后不再丢失可读字段
    domain: Mapped[str] = mapped_column(String(32), default="")
    service: Mapped[str] = mapped_column(String(32), default="")
    entity_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    data_json: Mapped[str] = mapped_column(Text, default="{}")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _ts()


class ReasoningTrace(Base):
    __tablename__ = "reasoning_trace"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="proposal")
    provider: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    input_summary: Mapped[str] = mapped_column(Text, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    parsed_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _ts()


class SystemConfig(Base):
    __tablename__ = "system_config"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    encrypted: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ChatSession(Base):
    __tablename__ = "chat_session"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(128), default="")
    # 会话来源渠道："" = 网页/对话界面，feishu 等 = IM 渠道；channel_ref 是渠道内会话标识
    channel: Mapped[str] = mapped_column(String(16), default="", index=True)
    channel_ref: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_session.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    tool_calls_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _ts()


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(255), default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = _ts()


class EntityAlias(Base):
    __tablename__ = "entity_alias"
    __table_args__ = (UniqueConstraint("alias", name="uq_entity_alias_alias"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(128), index=True)
    alias: Mapped[str] = mapped_column(String(64), index=True)
    display_name: Mapped[str] = mapped_column(String(64), default="")
    area_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    domain: Mapped[str] = mapped_column(String(32), default="")
    can_control: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class IntentRule(Base):
    __tablename__ = "intent_rule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    kind: Mapped[str] = mapped_column(String(16), default="scene")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    match_json: Mapped[str] = mapped_column(Text, default="{}")
    action_json: Mapped[str] = mapped_column(Text, default="[]")
    reply_template: Mapped[str] = mapped_column(String(255), default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class IntentRuleVersion(Base):
    __tablename__ = "intent_rule_version"
    __table_args__ = (UniqueConstraint("rule_id", "version", name="uq_intent_rule_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_id: Mapped[int] = mapped_column(
        ForeignKey("intent_rule.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    snapshot_json: Mapped[str] = mapped_column(Text)
    changed_by: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _ts()


class VoiceLexiconEntry(Base):
    __tablename__ = "voice_lexicon_entry"
    __table_args__ = (
        UniqueConstraint("lexicon", "alias", name="uq_voice_lexicon_entry_alias"),
        Index("ix_voice_lexicon_entry_lexicon_enabled", "lexicon", "enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lexicon: Mapped[str] = mapped_column(String(32), index=True)
    term: Mapped[str] = mapped_column(String(64), default="")
    canonical: Mapped[str] = mapped_column(String(128), default="")
    alias: Mapped[str] = mapped_column(String(64), index=True)
    functions_json: Mapped[str] = mapped_column(Text, default="[]")
    unit: Mapped[str] = mapped_column(String(16), default="")
    numeric_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_type: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(16), default="manual")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class VoiceImportBatch(Base):
    __tablename__ = "voice_import_batch"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), default="")
    sha256: Mapped[str] = mapped_column(String(64), index=True, default="")
    counts_json: Mapped[str] = mapped_column(Text, default="{}")
    errors_json: Mapped[str] = mapped_column(Text, default="[]")
    imported_by: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = _ts()


class VoiceDeviceProfile(Base):
    __tablename__ = "voice_device_profile"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    device_type: Mapped[str] = mapped_column(String(32), default="")
    functions_json: Mapped[str] = mapped_column(Text, default="{}")
    steps_json: Mapped[str] = mapped_column(Text, default="{}")
    ranges_json: Mapped[str] = mapped_column(Text, default="{}")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class VoiceGroupList(Base):
    __tablename__ = "voice_group_list"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), default="")
    device_type: Mapped[str] = mapped_column(String(32), index=True)
    floor_id: Mapped[str] = mapped_column(String(64), default="")
    area_id: Mapped[str] = mapped_column(String(64), default="")
    entity_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AutomationDraft(Base):
    __tablename__ = "automation_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("member.id", ondelete="CASCADE"), index=True)
    confirm_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    yaml_content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = _ts()


class ChannelIdentity(Base):
    """IM 渠道账号与本地成员的绑定关系。"""

    __tablename__ = "channel_identity"
    __table_args__ = (
        UniqueConstraint("channel", "external_id", name="uq_channel_identity_external"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), index=True)
    external_id: Mapped[str] = mapped_column(String(128))
    member_id: Mapped[int] = mapped_column(
        ForeignKey("member.id", ondelete="CASCADE"), index=True
    )
    display_name: Mapped[str] = mapped_column(String(64), default="")
    # 各渠道的补充信息（飞书 chat_id / union_id、微信 iLink bot_id 等）
    meta_json: Mapped[str] = mapped_column(Text, default="{}")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ScheduledTask(Base):
    """语音/对话中解析出的定时任务（单次）。"""

    __tablename__ = "scheduled_task"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="CASCADE"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(16))  # relative/absolute/fuzzy/duration
    text: Mapped[str] = mapped_column(String(255))  # 原始指令文本
    summary: Mapped[str] = mapped_column(String(128))  # 用户可读描述
    actions_json: Mapped[str] = mapped_column(Text, default="[]")  # 规范化动作
    source_channel: Mapped[str] = mapped_column(String(16), default="")  # 设定来源渠道（""=网页）
    source_ref: Mapped[str] = mapped_column(String(128), default="")  # 设定来源会话标识（飞书 chat_id）
    run_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/cancelled/fired/failed
    result_text: Mapped[str] = mapped_column(Text, default="")
    fired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = _ts()


class ScheduledRun(Base):
    """定时任务执行记录（审查）。"""

    __tablename__ = "scheduled_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("scheduled_task.id", ondelete="CASCADE"), index=True
    )
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(16))  # ok/failed/skipped
    detail_json: Mapped[str] = mapped_column(Text, default="{}")  # 逐条结果/错误/guard 拒绝原因
    fired_at: Mapped[datetime] = _ts()


class RagKnowledge(Base):
    """RAG 向量常识库条目：碎片化自然语言家庭规则，语义检索用。

    member_id NULL = 全局常识（所有人可见），非 NULL = 该成员私有。
    embedding 存 array('f').tobytes()，embedding_dim 记录维度，model 记录生成模型。
    """

    __tablename__ = "rag_knowledge"
    __table_args__ = (
        UniqueConstraint("member_id", "title", name="uq_rag_member_title"),
        Index("ix_rag_member_enabled", "member_id", "enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    content: Mapped[str] = mapped_column(Text)
    tags: Mapped[str] = mapped_column(String(128), default="")
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="CASCADE"), nullable=True, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding_dim: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(64), default="")
    source: Mapped[str] = mapped_column(String(16), default="manual")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class RagCandidate(Base):
    """常识库自动积累候选池：待用户确认的候选常识。

    对话通道（source="chat"）与执行反馈通道（source="feedback"）写入候选，
    每日聚合器把 pending 候选汇成一条确认提案，用户确认后才进 rag_knowledge。
    frequency：同 dedupe_key 再次出现累加，作为聚合排序（频次越高的常识越像稳定事实）。
    status：pending → 待聚合；approved → 已入库；dismissed → 用户驳回，不再提议。
    """

    __tablename__ = "rag_candidate"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_rag_candidate_dedupe"),
        Index("ix_rag_candidate_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    content: Mapped[str] = mapped_column(Text)
    tags: Mapped[str] = mapped_column(String(128), default="")
    member_id: Mapped[int | None] = mapped_column(
        ForeignKey("member.id", ondelete="CASCADE"), nullable=True, index=True
    )
    source: Mapped[str] = mapped_column(String(16), default="chat")  # chat / feedback
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    frequency: Mapped[int] = mapped_column(Integer, default=1)
    dedupe_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
