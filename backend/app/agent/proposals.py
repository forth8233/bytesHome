from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.grading import normalize_grade
from app.db.models import AuditLog, Member, ProcessedEventLog, Proposal, UserFeedback
from app.services.audit import add_audit

if TYPE_CHECKING:  # pragma: no cover - 仅类型标注，避免运行时循环导入
    from app.rag.accumulate import RagAccumulationService

RAG_ACCUMULATION_SOURCE = "rag_accumulation"

logger = structlog.get_logger(__name__)

STATES = {
    "pending",
    "approved",
    "executing",
    "executed",
    "failed",
    "rejected",
    "timeout",
    "cancelled",
    "superseded",
}
TERMINAL = {"executed", "failed", "rejected", "timeout", "cancelled", "superseded"}


def proposal_signature(actions: list[dict[str, Any]]) -> str:
    blob = json.dumps(actions, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def dedupe_key(entity_id: str, event_type: str, actions: list[dict[str, Any]]) -> str:
    return hashlib.sha1(
        f"{entity_id}|{event_type}|{proposal_signature(actions)}".encode("utf-8")
    ).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _control_paused(settings: dict[str, Any]) -> bool:
    from app.services.control import is_paused

    try:
        return is_paused(settings)
    except Exception:  # noqa: BLE001
        return False


# ---- F7 决策快照（脱敏）----
# 只保留回放对比需要的结构化信号；凭据/联系方式/姓名类字段一律剔除，
# 字符串截断、集合限长，避免把原始对话或整屋状态原样落库。
_SENSITIVE_KEYS = {
    "token", "access_token", "refresh_token", "api_key", "apikey", "password",
    "secret", "authorization", "cookie", "credential", "credentials",
    "phone", "mobile", "email", "address", "id_card", "ssn",
    "name", "display_name", "friendly_name", "username", "member_name",
    "content", "message", "text", "transcript", "raw_output", "ip",
}
_DEVICE_ATTR_WHITELIST = {
    "temperature", "current_temperature", "hvac_mode", "hvac_action",
    "fan_mode", "brightness", "color_temp", "current_position", "position",
    "volume_level", "source", "device_class", "unit_of_measurement",
    "humidity", "current_humidity",
}
_SNAPSHOT_MAX_ITEMS = 20
_SNAPSHOT_MAX_STR = 200


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return None
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:_SNAPSHOT_MAX_ITEMS]:
            key_str = str(key)
            if key_str.lower() in _SENSITIVE_KEYS:
                continue
            out[key_str[:64]] = _sanitize_value(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v, depth + 1) for v in list(value)[:_SNAPSHOT_MAX_ITEMS]]
    if isinstance(value, str):
        cleaned = value.replace("<untrusted>", "").replace("</untrusted>", "")
        return cleaned[:_SNAPSHOT_MAX_STR]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:_SNAPSHOT_MAX_STR]


def _sanitize_device_states(raw: Any) -> dict[str, Any]:
    """设备状态只留 state + 白名单属性；接受 {entity_id: state} 或实体列表。"""
    entries: list[tuple[str, Any]] = []
    if isinstance(raw, dict):
        entries = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        entries = [
            (str(e.get("entity_id")), e) for e in raw
            if isinstance(e, dict) and e.get("entity_id")
        ]
    out: dict[str, Any] = {}
    for entity_id, state in entries[:_SNAPSHOT_MAX_ITEMS]:
        if isinstance(state, dict):
            attrs = state.get("attributes") or {}
            kept_attrs = {
                k: _sanitize_value(v) for k, v in attrs.items()
                if k in _DEVICE_ATTR_WHITELIST
            } if isinstance(attrs, dict) else {}
            # 实体列表形态属性可能平铺在条目上
            for k, v in state.items():
                if k in _DEVICE_ATTR_WHITELIST:
                    kept_attrs[k] = _sanitize_value(v)
            entry: dict[str, Any] = {"state": _sanitize_value(state.get("state"))}
            if kept_attrs:
                entry["attributes"] = kept_attrs
            if state.get("relation"):
                entry["relation"] = _sanitize_value(state.get("relation"))
            out[entity_id[:128]] = entry
        else:
            out[entity_id[:128]] = {"state": _sanitize_value(state)}
    return out


def build_decision_snapshot(context: dict[str, Any] | None) -> dict[str, Any]:
    """把调用方传入的决策上下文规范化为脱敏快照（F7）。

    接受别名字段：trigger/trigger_signal/event、device_states/
    related_device_states/entities、recalled_preferences/preferences、
    presence、model、prompt_version、threshold_version（或 versions 子字典）。
    无上下文时返回空字典（存量提案 context_json='{}'）。
    """
    if not context or not isinstance(context, dict):
        return {}
    versions = context.get("versions") if isinstance(context.get("versions"), dict) else {}
    snapshot: dict[str, Any] = {"schema_version": 1}
    trigger = context.get("trigger") or context.get("trigger_signal") or context.get("event")
    if trigger is not None:
        snapshot["trigger"] = _sanitize_value(trigger)
    device_states = (
        context.get("device_states") or context.get("related_device_states")
        or context.get("entities")
    )
    if device_states is not None:
        snapshot["device_states"] = _sanitize_device_states(device_states)
    preferences = context.get("recalled_preferences")
    if preferences is None:
        preferences = context.get("preferences")
    if preferences is not None:
        snapshot["recalled_preferences"] = _sanitize_value(preferences)
    if context.get("presence") is not None:
        snapshot["presence"] = _sanitize_value(context["presence"])
    model = context.get("model") or versions.get("model")
    if model is not None:
        snapshot["model"] = _sanitize_value(model)
    prompt_version = context.get("prompt_version") or versions.get("prompt_version")
    if prompt_version is not None:
        snapshot["prompt_version"] = _sanitize_value(prompt_version)
    threshold_version = context.get("threshold_version") or versions.get("threshold_version")
    if threshold_version is not None:
        snapshot["threshold_version"] = _sanitize_value(threshold_version)
    return snapshot


class ProposalError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def serialize(proposal: Proposal) -> dict[str, Any]:
    return {
        "id": proposal.id,
        "dedupe_key": proposal.dedupe_key,
        "event_log_id": proposal.event_log_id,
        "entity_id": proposal.entity_id,
        "trace_id": proposal.trace_id,
        "source": proposal.source,
        "risk_level": proposal.risk_level,
        "risk_source": proposal.risk_source,
        "grade": proposal.grade,
        "timeout_default": proposal.timeout_default,
        "decision_source": proposal.decision_source,
        "notify_delivered": proposal.notify_delivered,
        "thought": proposal.thought,
        "suggestion": proposal.suggestion,
        "actions": _loads(proposal.actions_json),
        # F7 脱敏决策快照；存量提案为 {}
        "context": _loads(getattr(proposal, "context_json", None)) or {},
        "status": proposal.status,
        "member_id": proposal.member_id,
        "expire_at": _iso(proposal.expire_at),
        "approved_at": _iso(proposal.approved_at),
        "executed_at": _iso(proposal.executed_at),
        "operated_at": _iso(proposal.operated_at),
        "execution_result": _loads(proposal.execution_result, raw=True),
        "reject_reason": proposal.reject_reason,
        "created_at": _iso(proposal.created_at),
        "updated_at": _iso(proposal.updated_at),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _loads(value: str | None, *, raw: bool = False) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value if raw else []


_SECURITY_DOMAINS = {"lock", "alarm_control_panel", "camera", "valve"}
_REVERSIBLE_SERVICES = {"turn_on", "open_cover", "close_cover",
                        "media_play", "media_pause"}


def is_reversible_action(action: dict[str, Any]) -> bool:
    """动作是否可安全反向（D2 可逆校验）。

    关机类（turn_off，7.2 不进 L1）、安防域、scene/script（展开未知）
    一律不可逆；自带 reverse 的调节类可逆；开关/开合类互逆可逆；
    set_* 无 reverse 时原值未知，不可逆。判不准按不可逆。
    """
    if not isinstance(action, dict):
        return False
    domain = str(action.get("domain") or "")
    service = str(action.get("service") or "")
    if domain in _SECURITY_DOMAINS or domain in ("scene", "script"):
        return False
    if service == "turn_off":
        return False
    reverse = action.get("reverse")
    if isinstance(reverse, dict) and reverse.get("domain") \
            and reverse.get("service") \
            and str(reverse.get("domain")) not in _SECURITY_DOMAINS:
        return True
    return service in _REVERSIBLE_SERVICES


async def process_expired_proposals(
    session: AsyncSession,
    now: datetime | None = None,
) -> dict[str, Any]:
    """推进过期 pending 提案：一律转 timeout，不执行设备动作（V2.3 §10.1「超时不执行」）。

    L2a 已并入 L2b，超时默认执行分支随之删除；历史遗留的 L2a 待确认提案同样只转 timeout。
    返回的 auto_approved / cancelled 与对应 id 列表保留为空，兼容既有调用方。
    """
    current = now or _utcnow()
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    rows = list(
        (
            await session.execute(
                select(Proposal).where(
                    Proposal.status == "pending", Proposal.expire_at < current
                ).order_by(Proposal.expire_at, Proposal.id)
            )
        ).scalars().all()
    )
    timed_out_ids: list[int] = []
    for row in rows:
        result = await session.execute(
            update(Proposal)
            .where(Proposal.id == row.id, Proposal.status == "pending")
            .values(status="timeout", operated_at=current, updated_at=current)
        )
        if not result.rowcount:
            continue
        add_audit(
            session,
            member_id=row.member_id,
            action="proposal.timeout",
            target=f"proposal:{row.id}",
            detail={
                "grade": normalize_grade(row.grade),
                "timeout_default": "skip",
                "from_status": "pending",
                "to_status": "timeout",
                "pending_execution": False,
                "cancel_reason": None,
                "decision_source": "",
            },
        )
        await session.commit()
        timed_out_ids.append(row.id)
    return {
        "scanned": len(rows),
        "auto_approved": 0,
        "timed_out": len(timed_out_ids),
        "cancelled": 0,
        "auto_approved_ids": [],
        "timed_out_ids": timed_out_ids,
        "cancelled_ids": [],
    }


def _action_reached_target(action: dict[str, Any], raw: Any) -> bool:
    """回读判定动作是否已达目标状态（重启恢复用，不重发）。"""
    if isinstance(raw, dict):
        state = str(raw.get("state", "")).lower()
        attrs = raw.get("attributes") or {}
    else:
        state, attrs = str(raw or "").lower(), {}
    if state in ("unavailable", "unknown", ""):
        return False
    target = action.get("target_state")
    if target:
        return state == str(target).lower()
    service = action.get("service")
    data = action.get("data") or {}
    if service == "turn_off":
        return state == "off"
    if service == "turn_on":
        return state != "off"
    if service == "set_hvac_mode":
        return state == str(data.get("hvac_mode", "")).lower()
    if service == "set_temperature":
        if state == "off":
            return False
        current = attrs.get("temperature")
        if current is not None and data.get("temperature") is not None:
            try:
                return abs(float(current) - float(data["temperature"])) <= 0.6
            except (TypeError, ValueError):
                return False
        return True
    if service == "set_cover_position":
        pos = attrs.get("current_position")
        if pos is not None and data.get("position") is not None:
            try:
                return abs(float(pos) - float(data["position"])) <= 5
            except (TypeError, ValueError):
                return False
        return state in ("open", "closed")
    return False  # 无法回读确认的动作按未达目标处理，绝不重发


async def recover_executing_proposals(
    session_factory: async_sessionmaker[AsyncSession], adapter: Any,
    now: datetime | None = None,
) -> dict[str, Any]:
    """7.6 重启恢复：executing 提案回读设备状态置 executed/failed，不重发。

    杀进程发生在执行中途时，动作可能已下发；恢复只读状态判定，
    全部达目标才 executed，否则 failed 并审计，永不再次 call_service。
    """
    current = now or _utcnow()
    summary = {"scanned": 0, "executed": 0, "failed": 0, "ids": []}
    async with session_factory() as session:
        rows = list((await session.execute(
            select(Proposal).where(Proposal.status == "executing")
            .order_by(Proposal.id))).scalars().all())
        pending = [(r.id, r.member_id, _loads(r.actions_json),
                    r.execution_result) for r in rows]
    summary["scanned"] = len(pending)
    getter = getattr(adapter, "get_state", None) if adapter else None
    for proposal_id, member_id, actions, prev_result in pending:
        checks = []
        all_reached = bool(actions)
        for action in actions:
            if not isinstance(action, dict) or not action.get("entity_id"):
                all_reached = False
                continue
            raw = None
            if getter is not None:
                try:
                    raw = await getter(action["entity_id"])
                except Exception:  # noqa: BLE001 回读失败按未达目标
                    raw = None
            reached = _action_reached_target(action, raw) \
                if raw is not None else False
            checks.append({"entity_id": action["entity_id"],
                           "reached": reached,
                           "state": (raw or {}).get("state")
                           if isinstance(raw, dict) else raw})
            all_reached = all_reached and reached
        final = "executed" if all_reached else "failed"
        prev = _loads(prev_result, raw=True)
        result = prev if isinstance(prev, dict) else {}
        result.update({"recovered_after_restart": True,
                       "recovery_checks": checks,
                       "resent": False})
        async with session_factory() as session:
            updated = await session.execute(
                update(Proposal)
                .where(Proposal.id == proposal_id,
                       Proposal.status == "executing")
                .values(status=final, operated_at=current,
                        updated_at=current,
                        executed_at=current if final == "executed" else None,
                        execution_result=json.dumps(
                            result, ensure_ascii=False)[:8000]))
            if not updated.rowcount:
                continue
            add_audit(session, member_id=member_id,
                      action="proposal.recovered_executing",
                      target=f"proposal:{proposal_id}",
                      detail={"to_status": final, "checks": checks,
                              "resent": False})
            await session.commit()
        summary[final] += 1
        summary["ids"].append(proposal_id)
    return summary


class ProposalService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        config,
        adapter=None,
        guard=None,
        sse=None,
        accumulation: "RagAccumulationService | None" = None,
    ) -> None:
        self._session_factory = session_factory
        self._config = config
        self._adapter = adapter
        self._guard = guard
        self._sse = sse
        self.accumulation = accumulation
        self.notifier = None
        self.context_sink = None  # callable(member_id, session_id, actions)  # 通知出口收敛到 create()，main 接线注入
        self.counters: dict[str, int] = {}

    # ---------- 查询 ----------

    @staticmethod
    def _assert_access(proposal: Proposal, member) -> None:
        """归属校验下沉服务层：系统提案（member_id=None）限 admin，
        普通成员只能看/操作自己的提案。member=None 为系统内部调用。"""
        if member is None or getattr(member, "role", "") == "admin":
            return
        if proposal.member_id != getattr(member, "id", None):
            raise ProposalError(404, "proposal not found")

    async def get(self, proposal_id: int, member=None) -> dict[str, Any]:
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            self._assert_access(proposal, member)
            return serialize(proposal)

    async def list(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        risk_level: str | None = None,
        member=None,
    ) -> dict[str, Any]:
        page = max(1, page)
        page_size = max(1, min(100, page_size))
        conditions = []
        if member is not None and getattr(member, "role", "") != "admin":
            conditions.append(Proposal.member_id == member.id)
        if status:
            conditions.append(Proposal.status == status)
        if risk_level:
            conditions.append(Proposal.risk_level == risk_level)
        async with self._session_factory() as session:
            total = await session.scalar(
                select(func.count()).select_from(Proposal).where(*conditions)
            )
            rows = (
                (
                    await session.execute(
                        select(Proposal)
                        .where(*conditions)
                        .order_by(Proposal.created_at.desc())
                        .offset((page - 1) * page_size)
                        .limit(page_size)
                    )
                )
                .scalars()
                .all()
            )
        return {
            "items": [serialize(row) for row in rows],
            "total": int(total or 0),
            "page": page,
            "page_size": page_size,
        }

    # ---------- 创建 ----------

    async def create(
        self,
        *,
        entity_id: str,
        actions: list[dict[str, Any]],
        suggestion: str,
        member_id: int | None = None,
        event_type: str = "manual",
        thought: str = "",
        risk_level: str = "high",
        risk_source: str = "code",
        trace_id: str = "",
        source: str = "proposal",
        event_log_id: int | None = None,
        grade: str = "L2b",
        timeout_default: str = "skip",
        auto_execute: bool = False,
        context: dict[str, Any] | None = None,
        expire_seconds: int | None = None,
        expire_at: datetime | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """创建提案。context 为 F7 决策快照原始上下文，落库前脱敏规范化。"""
        settings = self._config.global_settings()
        m0 = settings.get("m0") or {}
        grade = normalize_grade(grade)
        if auto_execute and grade != "L1":
            # auto_execute 只能对应 L1；其它档位一律降为待确认
            auto_execute = False
            timeout_default = "skip"
        if auto_execute and _control_paused(settings):
            auto_execute = False
            grade = "L2b"
            timeout_default = "skip"
        if auto_execute and not m0.get("l1_enabled", False):
            # M0：L1 关闭时不直达执行，降为 L2b 待确认
            auto_execute = False
            if grade == "L1":
                grade = "L2b"
                timeout_default = "skip"
        now = _utcnow()
        key = dedupe_key(entity_id, event_type, actions)
        dedupe_seconds = int(settings.get("proposal_dedupe_seconds", 600))
        timeout_seconds = int(expire_seconds) if expire_seconds else int(
            settings.get("proposal_timeout_seconds", 900))

        async with self._session_factory() as session:
            existing = (
                (
                    await session.execute(
                        select(Proposal).where(
                            Proposal.dedupe_key == key, Proposal.status == "pending"
                        )
                    )
                )
                .scalars()
                .all()
            )
            cutoff = now - timedelta(seconds=dedupe_seconds)
            if any(row.created_at >= cutoff for row in existing):
                self._count("duplicate")
                return None, "duplicate"
            for row in existing:
                await self._cas(session, row.id, "pending", "superseded")

            proposal = Proposal(
                dedupe_key=key,
                event_log_id=event_log_id,
                entity_id=entity_id,
                trace_id=trace_id,
                source=source,
                risk_level=risk_level,
                risk_source=risk_source,
                grade=grade,
                timeout_default=timeout_default,
                decision_source="rule" if auto_execute else "",
                thought=thought,
                suggestion=suggestion,
                actions_json=json.dumps(actions, ensure_ascii=False),
                context_json=json.dumps(
                    build_decision_snapshot(context), ensure_ascii=False
                ),
                # L1/已授权自动执行：直接进 approved 待消费，不等人工审批
                status="approved" if auto_execute else "pending",
                approved_at=now if auto_execute else None,
                execution_result=(
                    json.dumps(
                        {"auto_approved": True, "reason": "grade_auto_execute",
                         "grade": grade, "pending_execution": True},
                        ensure_ascii=False,
                    )
                    if auto_execute else None
                ),
                member_id=member_id,
                expire_at=expire_at or (now + timedelta(seconds=timeout_seconds)),
                created_at=now,
                updated_at=now,
            )
            session.add(proposal)
            await session.flush()
            add_audit(session, member_id=member_id, action="proposal.created",
                      target=f"proposal:{proposal.id}",
                      detail={"source": source, "grade": grade,
                              "risk_level": risk_level,
                              "auto_execute": auto_execute})
            await session.commit()
            await session.refresh(proposal)
            self._count("created")
            record = serialize(proposal)
        await self._notify_created(record)
        return record, "created"

    async def _notify_created(self, record: dict[str, Any]) -> None:
        """通知出口收敛：SSE + 通道通知 + delivered 回写，只此一处。

        场景/聊天/快路径提案都经 create() 到用户面前；通知失败只记录，
        不回滚提案（提案本身仍可在提案页看到）。"""
        await self._publish("proposal.created", record)
        if self.notifier is None or record.get("status") != "pending":
            return
        try:
            member = None
            async with self._session_factory() as session:
                if record.get("member_id") is not None:
                    member = await session.get(Member, record["member_id"])
                if member is None:
                    member = await session.scalar(
                        select(Member).where(Member.role == "admin",
                                             Member.enabled.is_(True))
                        .order_by(Member.id).limit(1))
            if member is None:
                return
            handler = getattr(self.notifier, "notify_proposal_status", None)
            if handler is not None:
                status = await handler(member, record)
                delivered = bool((status or {}).get("delivered"))
                accepted = bool((status or {}).get("accepted"))
            else:
                accepted = bool(await self.notifier.notify_proposal(member, record))
                delivered = False
            await self.mark_notify_delivered(record["id"], delivered)
            if not accepted:
                logger.warning("proposal.notify_not_accepted",
                               proposal_id=record["id"])
                await self._audit(record.get("member_id"),
                                  "proposal.notify_not_accepted",
                                  record["id"], {"delivered": delivered})
        except Exception:  # noqa: BLE001 - 通知失败不影响提案创建
            logger.exception("proposal.notify_created_failed",
                             proposal_id=record.get("id"))

    async def mark_notify_delivered(self, proposal_id: int, delivered: bool) -> None:
        """记录通知送达（F3 超时执行前置校验）。"""
        async with self._session_factory() as session:
            await session.execute(
                update(Proposal).where(Proposal.id == proposal_id)
                .values(notify_delivered=bool(delivered))
            )
            await session.commit()

    async def in_cooldown(self, member_id: int | None, signatures: list[str]) -> bool:
        if member_id is None or not signatures:
            return False
        settings = self._config.global_settings()
        threshold = int(settings.get("feedback_reject_threshold", 2))
        cooldown = int(settings.get("feedback_cooldown_seconds", 3600))
        cutoff = _utcnow() - timedelta(seconds=cooldown)
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(UserFeedback).where(
                            UserFeedback.member_id == member_id,
                            UserFeedback.action_signature.in_(tuple(set(signatures))),
                        )
                    )
                )
                .scalars()
                .all()
            )
        return any(
            row.consecutive_rejects >= threshold and row.last_triggered_at >= cutoff
            for row in rows
        )

    # ---------- 审批 ----------

    async def approve(self, proposal_id: int, member) -> dict[str, Any]:
        now = _utcnow()
        async with self._session_factory() as session:
            existing0 = await session.get(Proposal, proposal_id)
            if existing0 is None:
                raise ProposalError(404, "proposal not found")
            self._assert_access(existing0, member)
            if existing0.status == "pending":
                if existing0.expire_at is not None and existing0.expire_at <= now:
                    await self._cas(session, proposal_id, "pending", "timeout",
                                    decision_source="expired")
                    await self._audit(getattr(member, "id", None),
                                      "proposal.approve_expired", proposal_id, {})
                    raise ProposalError(410, "proposal has expired")
                if normalize_grade(existing0.grade) == "L3":
                    raise ProposalError(422, "L3 提案只提醒不执行，不能批准执行")
        # 起床预备：通用审批只登记次日计划，绝不立即执行（V2.0 6.7）
        async with self._session_factory() as session:
            existing = await session.get(Proposal, proposal_id)
            if existing is not None and existing.source == "wake_up" \
                    and existing.status == "pending":
                stored = _loads(existing.execution_result, raw=True)
                if not (isinstance(stored, dict)
                        and stored.get("plan_confirmed")):
                    existing.status = "approved"
                    existing.decision_source = "human"
                    existing.approved_at = now
                    existing.execution_result = json.dumps(
                        {"plan_confirmed": True, "pending_execution": False,
                         "done_phases": [], "completed": [], "failed": [],
                         "skipped": [], "reverse_actions": [],
                         "snapshot": {}, "scene_key": "wake_up"},
                        ensure_ascii=False)
                    add_audit(session, member_id=getattr(member, "id", None),
                              action="wake_up.plan_confirmed",
                              target=f"proposal:{proposal_id}",
                              detail={"via": "proposal_approve"})
                    await session.commit()
                    return serialize(existing)
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            if not await self._cas(
                session, proposal.id, "pending", "approved", approved_at=now, decision_source="human"
            ):
                raise ProposalError(409, "proposal was already handled")
            await session.refresh(proposal)
            actions = _loads(proposal.actions_json)
            event_type = "proposal"
            trace_suggestion = proposal.suggestion

        # 常识积累提案只入库不执行设备动作：guard 复核前旁路
        if proposal.source == RAG_ACCUMULATION_SOURCE:
            if self.accumulation is None:
                await self._fail(proposal_id, "rag accumulation service is not available")
                raise ProposalError(503, "rag accumulation service is not available")
            await self.accumulation.apply_approved(proposal)
            await self._cas(
                None,
                proposal_id,
                "approved",
                "executed",
                executed_at=_utcnow(),
                execution_result=json.dumps(
                    {"applied": True, "kind": "rag_accumulation"}, ensure_ascii=False
                ),
            )
            updated = await self.get(proposal_id)
            self._count("executed")
            await self._publish("proposal.updated", updated)
            logger.info(
                "proposal.executed",
                proposal_id=proposal_id,
                status="executed",
                    source=RAG_ACCUMULATION_SOURCE,
            )
            return updated

        if self._guard is None or self._adapter is None:
            await self._fail(proposal_id, "execution is not available")
            raise ProposalError(503, "execution is not available")

        guard = await self._guard.check(actions, member=member, source="proposal")
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:500]
            await self._fail(proposal_id, reason)
            raise ProposalError(422, f"action guard rejected: {reason}")

        if not await self._cas(None, proposal_id, "approved", "executing"):
            raise ProposalError(409, "proposal was already handled")

        # 只执行 guard 规范化后的 actions；reverse/item 元数据按序合并供撤销
        exec_actions = []
        for idx, checked in enumerate(getattr(guard, "actions", None) or actions):
            merged = dict(checked)
            if idx < len(actions) and isinstance(actions[idx], dict):
                for key in ("reverse", "target_state", "snapshot", "item_id"):
                    if key in actions[idx] and key not in merged:
                        merged[key] = actions[idx][key]
            exec_actions.append(merged)
        results: list[dict[str, Any]] = []
        ok = True
        for action in exec_actions:
            payload = dict(action.get("data") or {})
            if action.get("entity_id"):
                payload["entity_id"] = action["entity_id"]
            try:
                output = await self._adapter.call_service(
                    str(action.get("domain")), str(action.get("service")), payload
                )
                results.append({"action": action, "ok": True, "result": output})
            except Exception as exc:  # noqa: BLE001 - 单条失败即整体失败，不自动重试
                ok = False
                results.append({"action": action, "ok": False, "error": str(exc)[:300]})
                break

        final_status = "executed" if ok else "failed"
        completed_actions = [r["action"] for r in results if r.get("ok")]
        await self._cas(
            None,
            proposal_id,
            "executing",
            final_status,
            executed_at=_utcnow() if ok else None,
            execution_result=json.dumps(
                {"results": results, "auto_executed": False,
                 "completed": [{"item_id": a.get("item_id") or a.get("entity_id"),
                                "entity_id": a.get("entity_id"),
                                "action": a} for a in completed_actions],
                 "reverse_actions": [
                     {**a["reverse"],
                      "item_id": a.get("item_id") or a.get("entity_id"),
                      "expected_state": a.get("target_state"),
                      "snapshot": a.get("snapshot")}
                     for a in completed_actions
                     if isinstance(a.get("reverse"), dict)],
                 "snapshot": {a.get("entity_id"): a.get("snapshot")
                              for a in completed_actions}},
                ensure_ascii=False)[:8000],
        )
        if member is not None:
            await self.record_feedback(
                member.id,
                guard.signatures,
                event_type,
                "approved" if ok else "failed",
            )
            # 常识积累反馈通道：动作被用户确认达阈值时沉淀候选（失败静默）
            if ok and self.accumulation is not None:
                try:
                    await self.accumulation.maybe_feedback_candidate(proposal_id, member)
                except Exception:  # noqa: BLE001 - 候选写入失败不影响审批结果
                    logger.exception("proposal.accumulation.feedback_candidate_failed")
        await self._audit(getattr(member, "id", None), "proposal.approved",
                          proposal_id, {"status": final_status})
        if ok and self.context_sink is not None and completed_actions:
            try:
                owner = proposal.member_id or getattr(member, "id", None)
                if owner:
                    self.context_sink(owner, 0, completed_actions)
            except Exception:  # noqa: BLE001
                logger.exception("proposal.context_sink_failed")
        updated = await self.get(proposal_id)
        self._count(final_status)
        await self._publish("proposal.updated", updated)
        logger.info(
            "proposal.executed",
            proposal_id=proposal_id,
            status=final_status,
        )
        return updated

    async def reject(self, proposal_id: int, member, reason: str | None = None) -> dict[str, Any]:
        now = _utcnow()
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            self._assert_access(proposal, member)
            signatures = self._signatures_of(proposal)
            if not await self._cas(
                session,
                proposal_id,
                "pending",
                "rejected",
                reject_reason=(reason or "")[:255],
                operated_at=now,
                decision_source="human",
            ):
                raise ProposalError(409, "proposal was already handled")

        # 常识积累提案驳回：候选置 dismissed，阻止重复提议；无设备动作故不写反馈记忆
        if proposal.source == RAG_ACCUMULATION_SOURCE:
            if self.accumulation is not None:
                await self.accumulation.apply_rejected(proposal)
        elif member is not None:
            await self.record_feedback(member.id, signatures, "proposal", "rejected")
        await self._audit(getattr(member, "id", None), "proposal.rejected",
                          proposal_id, {"reason": (reason or "")[:200]})
        updated = await self.get(proposal_id)
        self._count("rejected")
        await self._publish("proposal.updated", updated)
        return updated

    async def cancel(self, proposal_id: int, member) -> dict[str, Any]:
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            self._assert_access(proposal, member)
            if not await self._cas(session, proposal_id, "pending", "cancelled", operated_at=_utcnow(), decision_source="human"):
                raise ProposalError(409, "proposal was already handled")
        await self._audit(getattr(member, "id", None), "proposal.cancelled",
                          proposal_id, {})
        updated = await self.get(proposal_id)
        self._count("cancelled")
        await self._publish("proposal.updated", updated)
        return updated

    # ---------- 待自动执行消费与一键撤销（V1.8 二期） ----------

    @staticmethod
    def _reverse_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """推导反向动作：优先用动作自带 reverse，其次开关类互逆；推导不出则不编造。"""
        swap = {"turn_on": "turn_off", "turn_off": "turn_on",
                "open_cover": "close_cover", "close_cover": "open_cover"}
        reversed_actions: list[dict[str, Any]] = []
        for action in reversed(actions):
            if isinstance(action.get("reverse"), dict):
                reversed_actions.append(action["reverse"])
            elif action.get("service") in swap:
                reversed_actions.append({
                    "domain": action.get("domain"),
                    "service": swap[action["service"]],
                    "entity_id": action.get("entity_id"),
                    "data": {},
                })
        return reversed_actions

    async def _run_actions(self, actions: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
        results: list[dict[str, Any]] = []
        for action in actions:
            payload = dict(action.get("data") or {})
            if action.get("entity_id"):
                payload["entity_id"] = action["entity_id"]
            try:
                output = await self._adapter.call_service(
                    str(action.get("domain")), str(action.get("service")), payload
                )
                results.append({"action": action, "ok": True, "result": output})
            except Exception as exc:  # noqa: BLE001 - 单条失败即整体失败，不自动重试
                results.append({"action": action, "ok": False, "error": str(exc)[:300]})
                return False, results
        return True, results

    async def process_auto_approved(self) -> dict[str, Any]:
        """消费待自动执行提案（L1 直达 approved）。

        逐条过 ActionGuard，校验通过才执行转 executed，失败转 failed 并审计。
        无 guard/adapter 时不消费、保持待执行，不假装成功。
        """
        summary = {"scanned": 0, "executed": 0, "failed": 0, "skipped": 0}
        if self._guard is None or self._adapter is None:
            return summary
        async with self._session_factory() as session:
            rows = (
                (await session.execute(
                    select(Proposal).where(Proposal.status == "approved")
                    .order_by(Proposal.approved_at, Proposal.id)
                )).scalars().all()
            )
            pending = []
            for row in rows:
                result = _loads(row.execution_result, raw=True)
                if isinstance(result, dict) and result.get("pending_execution"):
                    pending.append((row.id, row.member_id, row.grade,
                                    row.expire_at))
        summary["scanned"] = len(pending)
        settings = self._config.global_settings()
        l1_enabled = bool((settings.get("m0") or {}).get("l1_enabled", False))
        paused = _control_paused(settings)
        for proposal_id, member_id, grade, expire_at in pending:
            # 复查：过期/L1 关闭/全屋暂停/档位非 L1 一律不自动执行
            if expire_at is not None and expire_at <= _utcnow():
                if await self._cas(None, proposal_id, "approved", "timeout",
                                   decision_source="expired"):
                    await self._audit(member_id, "proposal.auto_expired",
                                      proposal_id, {"grade": grade})
                    summary["skipped"] += 1
                continue
            if paused or not l1_enabled or normalize_grade(grade) != "L1":
                summary["skipped"] += 1
                continue
            member = None
            if member_id is not None:
                async with self._session_factory() as session:
                    member = await session.get(Member, member_id)
                if member is not None and not member.enabled:
                    summary["skipped"] += 1
                    continue
            async with self._session_factory() as session:
                proposal = await session.get(Proposal, proposal_id)
                actions = _loads(proposal.actions_json) if proposal else []
            guard = await self._guard.check(actions, member=member, source="proposal_auto")
            if not guard.passed:
                reason = "; ".join(guard.reasons)[:500]
                if await self._cas(None, proposal_id, "approved", "failed",
                                   execution_result=json.dumps(
                                       {"auto_executed": False, "error": reason},
                                       ensure_ascii=False)):
                    await self._audit(member_id, "proposal.auto_execute_failed",
                                      proposal_id, {"grade": grade, "reason": reason})
                    summary["failed"] += 1
                else:
                    summary["skipped"] += 1
                continue
            if not await self._cas(None, proposal_id, "approved", "executing"):
                summary["skipped"] += 1
                continue
            exec_actions = []
            for idx, checked in enumerate(getattr(guard, "actions", None) or actions):
                merged = dict(checked)
                if idx < len(actions) and isinstance(actions[idx], dict):
                    for key in ("reverse", "target_state", "snapshot", "item_id"):
                        if key in actions[idx] and key not in merged:
                            merged[key] = actions[idx][key]
                exec_actions.append(merged)
            ok, results = await self._run_actions(exec_actions)
            final_status = "executed" if ok else "failed"
            payload = {
                "auto_executed": ok,
                "grade": grade,
                "results": results,
                "reverse_actions": self._reverse_actions(exec_actions) if ok else [],
            }
            await self._cas(
                None, proposal_id, "executing", final_status,
                executed_at=_utcnow() if ok else None,
                execution_result=json.dumps(payload, ensure_ascii=False)[:8000],
            )
            await self._audit(member_id, f"proposal.auto_{final_status}",
                              proposal_id, {"grade": grade})
            summary[final_status] += 1
            await self._publish("proposal.updated", await self.get(proposal_id))
        if summary["executed"]:
            self._count("auto_executed", summary["executed"])
        if summary["failed"]:
            self._count("auto_failed", summary["failed"])
        return summary

    async def undo(self, proposal_id: int, member) -> dict[str, Any]:
        """一键撤销已自动执行的提案：按记录的反向动作经 ActionGuard 执行。

        无反向信息明确返回不可撤销原因；撤销写审计并计入反馈（undone，供降档）。
        """
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            self._assert_access(proposal, member)
            status, result = proposal.status, _loads(proposal.execution_result, raw=True)
            signatures = self._signatures_of(proposal)
        if status != "executed" or not isinstance(result, dict):
            raise ProposalError(409, "只有已执行的提案可一键撤销")
        if result.get("undone"):
            raise ProposalError(409, "该提案已撤销")
        reverse = result.get("reverse_actions") or []
        if result.get("undone_items"):
            done = set(result["undone_items"])
            reverse = [r for r in reverse if r.get("item_id") not in done]
        if not reverse:
            raise ProposalError(422, "无反向动作信息，无法自动撤销，请手动调整")
        # 撤销快照保护：执行后有人手动改过目标设备，不覆盖手动调整
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            since = proposal.executed_at if proposal else None
            entities = {r.get("entity_id") for r in reverse if r.get("entity_id")}
            if since is not None and entities:
                manual = await session.scalar(
                    select(ProcessedEventLog.id).where(
                        ProcessedEventLog.entity_id.in_(entities),
                        ProcessedEventLog.origin.in_(
                            ("human_ui", "human_physical")),
                        ProcessedEventLog.occurred_at >= since,
                    ).limit(1))
                if manual is not None:
                    raise ProposalError(
                        409, "期间有人手动操作，不覆盖手动调整")
        if self._guard is None or self._adapter is None:
            raise ProposalError(503, "execution is not available")
        guard = await self._guard.check(reverse, member=member, source="proposal_undo")
        if not guard.passed:
            raise ProposalError(422, f"action guard rejected: {'; '.join(guard.reasons)[:500]}")
        ok, results = await self._run_actions(getattr(guard, "actions", None) or [])
        if not ok:
            await self._audit(getattr(member, "id", None), "proposal.undo_failed",
                              proposal_id, {"results": results})
            raise ProposalError(502, "撤销执行失败，请手动调整")
        result["undone"] = True
        result["undo_results"] = results
        async with self._session_factory() as session:
            await session.execute(
                update(Proposal).where(Proposal.id == proposal_id)
                .values(execution_result=json.dumps(result, ensure_ascii=False)[:8000],
                        operated_at=_utcnow(), updated_at=_utcnow())
            )
            add_audit(session, member_id=getattr(member, "id", None),
                      action="proposal.undone", target=f"proposal:{proposal_id}",
                      detail={"reverse_actions": reverse})
            await session.commit()
        if member is not None:
            await self.record_feedback(member.id, signatures, "proposal", "undone")
        self._count("undone")
        updated = await self.get(proposal_id)
        await self._publish("proposal.updated", updated)
        return updated

    async def _audit(self, member_id, action: str, proposal_id: int, detail: dict) -> None:
        async with self._session_factory() as session:
            add_audit(session, member_id=member_id, action=action,
                      target=f"proposal:{proposal_id}", detail=detail)
            await session.commit()

    # ---------- 超时扫描 ----------

    async def recover_executing(self) -> dict[str, Any]:
        """重启恢复 executing 提案（回读判定，不重发，见 7.6）。"""
        return await recover_executing_proposals(
            self._session_factory, self._adapter)

    async def sweep_expired(self) -> int:
        settings = self._config.global_settings()
        m0 = settings.get("m0") or {}
        async with self._session_factory() as session:
            result = await process_expired_proposals(session)
        for proposal_id in result["auto_approved_ids"]:
            await self._publish(
                "proposal.updated",
                {"proposal_id": proposal_id, "status": "approved", "auto_approved": True},
            )
        for proposal_id in result["timed_out_ids"]:
            await self._publish(
                "proposal.updated", {"proposal_id": proposal_id, "status": "timeout"}
            )
        processed = result["auto_approved"] + result["timed_out"]
        # 超时转待自动执行的提案同轮消费（过 ActionGuard 才执行）
        consumed = await self.process_auto_approved()
        if result["auto_approved"]:
            self._count("timeout_auto_approved", result["auto_approved"])
        if result["timed_out"]:
            self._count("timeout", result["timed_out"])
        if processed:
            logger.info(
                "proposal.expired_processed",
                auto_approved=result["auto_approved"],
                timed_out=result["timed_out"],
            )
        return processed

    async def run_sweeper(self, interval: float = 30.0) -> None:
        while True:
            try:
                await asyncio.sleep(interval)
                await self.sweep_expired()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 扫描失败不能终止后台任务
                logger.exception("proposal.sweep_failed")

    # ---------- 反馈记忆 ----------

    async def record_feedback(
        self,
        member_id: int,
        signatures: list[str],
        event_type: str,
        decision: str,
    ) -> None:
        if not signatures:
            return
        rejected = decision in ("rejected", "undone")  # 撤销与拒绝同为负反馈，喂降档
        now = _utcnow()
        try:
            async with self._session_factory() as session:
                for signature in dict.fromkeys(signatures):
                    row = await session.scalar(
                        select(UserFeedback).where(
                            UserFeedback.member_id == member_id,
                            UserFeedback.action_signature == signature,
                            UserFeedback.event_type == event_type,
                        )
                    )
                    if row is None:
                        session.add(
                            UserFeedback(
                                member_id=member_id,
                                event_type=event_type,
                                action_signature=signature,
                                decision=decision,
                                count=1,
                                consecutive_rejects=1 if rejected else 0,
                                last_triggered_at=now,
                            )
                        )
                    else:
                        row.count += 1
                        row.decision = decision
                        row.consecutive_rejects = row.consecutive_rejects + 1 if rejected else 0
                        row.last_triggered_at = now
                await session.commit()
        except Exception:  # noqa: BLE001 - 反馈写失败不影响审批结果
            logger.exception("proposal.feedback.write_failed")

    # ---------- 内部 ----------

    @staticmethod
    def _signatures_of(proposal: Proposal) -> list[str]:
        from app.safety.guard import action_signature

        signatures = []
        for action in _loads(proposal.actions_json):
            try:
                service = f"{action['domain']}.{action['service']}"
            except (KeyError, TypeError):
                continue
            signatures.append(
                action_signature(service, action.get("entity_id"), action.get("data") or {})
            )
        return signatures

    async def _cas(
        self,
        session: AsyncSession | None,
        proposal_id: int,
        expected: str,
        new: str,
        **values: Any,
    ) -> bool:
        if session is None:
            async with self._session_factory() as own_session:
                return await self._cas(own_session, proposal_id, expected, new, **values)
        values.setdefault("operated_at", _utcnow())
        values.setdefault("updated_at", _utcnow())
        result = await session.execute(
            update(Proposal)
            .where(Proposal.id == proposal_id, Proposal.status == expected)
            .values(status=new, **values)
        )
        await session.commit()
        return bool(result.rowcount)

    async def _fail(self, proposal_id: int, reason: str) -> None:
        await self._cas(
            None,
            proposal_id,
            "approved",
            "failed",
            execution_result=reason[:4000],
        )
        updated = await self.get(proposal_id)
        await self._publish("proposal.updated", updated)

    async def _publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._sse is None:
            return
        try:
            await self._sse.publish(event_type, payload)
        except Exception:  # noqa: BLE001 - 推送失败不影响主流程
            logger.exception("proposal.sse.publish_failed")

    def _count(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount
