"""手动改回隐式反馈检测（V2.0 8.1：执行后 10 分钟内手动改回 = 负反馈）。

事件层识别：origin 为 human_ui/human_physical 的状态变化，若同实体在
10 分钟内有已执行提案动作、且新状态构成该动作的反向（同实体反向服务），
经 scene_card.record_manual_revert 写 `{scene}.manual_reverted` 审计，
喂 L1 撤销率（evaluate_l1_eligibility）与错例回放集（list_replay_cases）。

防误判：agent/ha_automation/unknown 来源不算；同方向操作（关了又关）
不算；状态未变（纯属性抖动）不算；不可用状态不算；同提案同实体只记一次。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, Proposal

logger = structlog.get_logger(__name__)

MANUAL_REVERT_WINDOW_MINUTES = 10
HUMAN_ORIGINS = ("human_ui", "human_physical")
_SCENE_ALIASES = {"bedtime": "bedtime_close", "scene": "proposal"}


def _loads(raw: Any, default: Any) -> Any:
    try:
        value = json.loads(raw or "")
    except (ValueError, TypeError):
        return default
    return value if isinstance(value, type(default)) else default


def proposal_scene_key(proposal: Proposal) -> str:
    """提案 -> 场景键：决策快照 trigger.scene 优先，其次 source/trace 前缀。"""
    context = _loads(getattr(proposal, "context_json", None), {})
    trigger = context.get("trigger") if isinstance(context, dict) else None
    scene = (trigger or {}).get("scene") if isinstance(trigger, dict) else None
    if not scene:
        scene = proposal.source or ""
    if not scene or scene in ("proposal", "scene", "adjustment"):
        trace = str(proposal.trace_id or "")
        head = trace.split(":", 1)[0] if ":" in trace else ""
        # adjustment:{scene}:{space} 形式取中段
        if head == "adjustment" and trace.count(":") >= 2:
            head = trace.split(":")[1]
        scene = head or scene or "proposal"
    return _SCENE_ALIASES.get(str(scene), str(scene))


def is_reverse_action(action: dict[str, Any], *, old_state: str | None,
                      new_state: str | None,
                      attributes: dict[str, Any] | None = None) -> bool:
    """新状态是否构成已执行动作的反向（同实体反向服务判定）。

    只认明确反向：turn_off 后被打开、turn_on 后被关掉、设定值被改离目标、
    窗帘位置被改离目标、模式被切走。判不准一律 False（宁漏勿误）。
    """
    if not isinstance(action, dict):
        return False
    service = str(action.get("service") or "")
    data = action.get("data") or {}
    attrs = attributes or {}
    new = str(new_state or "").lower()
    old = str(old_state or "").lower()
    if new in ("", "unavailable", "unknown"):
        return False
    if service == "set_temperature":
        current, target = attrs.get("temperature"), data.get("temperature")
        try:
            return current is not None and target is not None \
                and abs(float(current) - float(target)) > 0.6
        except (TypeError, ValueError):
            return False
    if service == "set_cover_position":
        current = attrs.get("current_position", attrs.get("position"))
        target = data.get("position")
        try:
            if current is not None and target is not None:
                return abs(float(current) - float(target)) > 5
        except (TypeError, ValueError):
            return False
        return (float(target or 0) == 0 and new in ("open", "opening")) or \
            (float(target or 0) > 0 and new in ("closed", "closing"))
    if service == "set_percentage":
        current, target = attrs.get("percentage"), data.get("percentage")
        try:
            return current is not None and target is not None \
                and abs(float(current) - float(target)) > 5
        except (TypeError, ValueError):
            return False
    if new == old:
        return False  # 状态未变不是改回（属性抖动/重复上报）
    if service == "turn_off":
        return new != "off"
    if service == "turn_on":
        return new == "off"
    if service == "open_cover":
        return new in ("closed", "closing")
    if service == "close_cover":
        return new in ("open", "opening")
    if service == "media_play":
        return new in ("paused", "off", "idle")
    if service == "media_pause":
        return new == "playing"
    if service == "set_hvac_mode":
        return new != str(data.get("hvac_mode") or "").lower()
    if service == "toggle":
        snapshot = action.get("snapshot_state")
        return snapshot is not None and new == str(snapshot).lower()
    # 通用兜底：回到执行前快照状态且偏离目标状态
    snapshot, target = action.get("snapshot_state"), action.get("target_state")
    if snapshot is not None and target is not None:
        return new == str(snapshot).lower() and new != str(target).lower()
    return False


def _completed_entity_ids(proposal: Proposal) -> set[str] | None:
    """已完成条目实体集合；无逐项记录时 None（按 actions_json 全量）。"""
    result = _loads(proposal.execution_result, {})
    if not isinstance(result, dict):
        return None
    completed = result.get("completed")
    if isinstance(completed, list) and completed:
        return {str(c.get("entity_id")) for c in completed
                if isinstance(c, dict) and c.get("entity_id")}
    results = result.get("results")
    if isinstance(results, list) and results:
        return {str((r.get("action") or {}).get("entity_id"))
                for r in results
                if isinstance(r, dict) and r.get("ok")
                and (r.get("action") or {}).get("entity_id")}
    return None


async def detect_manual_revert(
    session: AsyncSession, *, entity_id: str, origin: str,
    old_state: str | None, new_state: str | None,
    attributes: dict[str, Any] | None = None,
    occurred_at: datetime, member_id: int | None = None,
    window_minutes: int = MANUAL_REVERT_WINDOW_MINUTES,
) -> dict[str, Any] | None:
    """检测并记录一次手动改回；命中返回 {scene_key, proposal_id, ...}。"""
    if origin not in HUMAN_ORIGINS:
        return None
    when = occurred_at.replace(tzinfo=None) if occurred_at.tzinfo else occurred_at
    cutoff = when - timedelta(minutes=window_minutes)
    proposals = (await session.scalars(
        select(Proposal).where(
            Proposal.status == "executed",
            Proposal.executed_at.is_not(None),
            Proposal.executed_at >= cutoff,
            Proposal.executed_at <= when,
        ).order_by(Proposal.executed_at.desc()))).all()
    for proposal in proposals:
        completed = _completed_entity_ids(proposal)
        if completed is not None and entity_id not in completed:
            continue
        actions = [a for a in _loads(proposal.actions_json, [])
                   if isinstance(a, dict)
                   and str(a.get("entity_id")) == entity_id]
        matched = next(
            (a for a in actions if is_reverse_action(
                a, old_state=old_state, new_state=new_state,
                attributes=attributes)), None)
        if matched is None:
            continue
        scene_key = proposal_scene_key(proposal)
        # 同提案同实体只记一次（反复拨弄不重复计负反馈）
        existing = (await session.scalars(
            select(AuditLog).where(
                AuditLog.action == f"{scene_key}.manual_reverted",
                AuditLog.target == entity_id))).all()
        if any(_loads(row.detail_json, {}).get("proposal_id") == proposal.id
               for row in existing):
            return None
        from app.agent.scene_card import record_manual_revert

        await record_manual_revert(
            session, scene_key=scene_key, entity_id=entity_id,
            member_id=member_id or proposal.member_id,
            proposal_id=proposal.id,
            detail={
                "scene": scene_key, "entity_id": entity_id,
                "grade": proposal.grade, "suggestion": proposal.suggestion,
                "actions": actions,
                "context": _loads(getattr(proposal, "context_json", None), {}),
                "origin": origin, "old_state": old_state,
                "new_state": new_state,
                "executed_at": proposal.executed_at.isoformat()
                if proposal.executed_at else None,
                "reverted_at": when.isoformat(),
                "reason": "执行后10分钟内手动改回",
            })
        logger.info("manual_revert.detected", scene=scene_key,
                    entity_id=entity_id, proposal_id=proposal.id)
        return {"scene_key": scene_key, "proposal_id": proposal.id,
                "entity_id": entity_id, "grade": proposal.grade}
    return None
