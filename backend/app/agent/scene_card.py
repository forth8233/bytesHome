"""M2/M3 场景卡共享层（V2.0 6.1 场景卡标准）。

离家收尾 / 回家迎接 / 起夜微光 / 起床预备共用：
逐项清单（item）→ 影子记录或提案 → 逐项确认 → 执行前复核 →
逐项执行 → 回读 → 逐项反馈 → 撤销快照（执行前状态，期间手动改过不覆盖）。

硬规则不放松：安防动作（lock/alarm/camera 类）永不进场景卡动作清单，
只作提醒；L2a 语义在 M0 超时执行关闭时只先问（提案 pending，
过期由 proposals.process_expired_proposals 取消，绝不超时执行）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.grading import l1_eligibility_from_counts
from app.db.models import AuditLog, ProcessedEventLog, Proposal
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

# 安防域永不进场景动作（6.5 不自动开锁 / 7.2 安防封顶）；只提醒
SECURITY_DOMAINS = {"lock", "alarm_control_panel", "camera"}
UNAVAILABLE_STATES = {"unavailable", "unknown", ""}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def state_of(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("state", "")).lower()
    return str(raw or "").lower()


def attrs_of(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict) and isinstance(raw.get("attributes"), dict):
        return raw["attributes"]
    return {}


def snapshot_of(raw: Any) -> dict[str, Any]:
    """执行前状态快照（撤销恢复依据）：state + 关键属性。"""
    attrs = attrs_of(raw)
    kept = {
        k: attrs[k]
        for k in ("temperature", "target_temperature", "hvac_mode", "brightness",
                  "current_position", "position", "volume_level", "fan_mode",
                  "percentage")
        if k in attrs
    }
    if isinstance(raw, dict):
        for k in ("temperature", "brightness", "position"):
            if k in raw and k not in kept:
                kept[k] = raw[k]
    return {"state": state_of(raw), "attributes": kept}


def make_item(
    entity_id: str,
    kind: str,
    name: str,
    domain: str,
    service: str,
    data: dict[str, Any] | None,
    reverse: dict[str, Any] | None,
    *,
    snapshot: dict[str, Any],
    default_checked: bool = True,
    note: str = "",
    phase: str | None = None,
    target_state: str | None = None,
) -> dict[str, Any]:
    if domain in SECURITY_DOMAINS:
        raise ValueError(f"安防动作不进场景卡: {domain}.{service}")
    action: dict[str, Any] = {
        "domain": domain, "service": service, "entity_id": entity_id,
        "data": data or {}, "reverse": reverse,
        "item_id": entity_id, "item_kind": kind, "item_name": name,
        "snapshot_state": snapshot.get("state"), "snapshot": snapshot,
        "target_state": target_state, "phase": phase,
        "default_checked": default_checked,
    }
    return {
        "item_id": entity_id, "kind": kind, "entity_id": entity_id,
        "name": name, "default_checked": default_checked,
        "snapshot_state": snapshot.get("state"), "snapshot": snapshot,
        "note": note, "phase": phase, "action": action,
    }


def reverse_for_turn_off(entity_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """关机类动作的撤销：恢复执行前状态（灯亮度/空调模式/影音开机）。"""
    domain = entity_id.split(".", 1)[0]
    attrs = snapshot.get("attributes") or {}
    if domain == "climate":
        mode = snapshot.get("state") or attrs.get("hvac_mode")
        if mode and mode not in UNAVAILABLE_STATES and mode != "off":
            return {"domain": "climate", "service": "set_hvac_mode",
                    "entity_id": entity_id, "data": {"hvac_mode": mode}}
        return {"domain": "climate", "service": "turn_on",
                "entity_id": entity_id, "data": {}}
    data: dict[str, Any] = {}
    if domain == "light" and attrs.get("brightness") is not None:
        try:
            pct = round(float(attrs["brightness"]) / 255 * 100)
            if 1 <= pct <= 100:
                data["brightness_pct"] = pct
        except (TypeError, ValueError):
            pass
    return {"domain": domain, "service": "turn_on", "entity_id": entity_id,
            "data": data}


def l2a_semantics(m0: dict[str, Any] | None) -> dict[str, Any]:
    """L2a 语义 + M0 门禁：超时执行关时先问（pending 等人确认）。

    grade 保持 L2a、timeout_default=execute 是语义；M0
    timeout_execute_enabled=False 时 process_expired_proposals 会把
    过期提案取消（m0_timeout_execute_disabled），不会超时执行。
    """
    enabled = bool((m0 or {}).get("timeout_execute_enabled", False))
    return {
        "grade": "L2a",
        "timeout_default": "execute",
        "timeout_execute_enabled": enabled,
        "mode": "l2a" if enabled else "ask",
        "auto_execute": False,
    }


async def audit_shadow_plan(
    session: AsyncSession, *, scene_key: str, target: str,
    card: dict[str, Any], member_id: int | None = None,
) -> None:
    """影子运行：只记录本会做什么，不建提案、不执行、不打扰。"""
    add_audit(
        session, member_id=member_id, action=f"{scene_key}.shadow_plan",
        target=target,
        detail={"items": card.get("items") or [],
                "reminders": card.get("reminders") or [],
                "unknowns": card.get("unknowns") or [],
                "phrase": card.get("phrase", ""),
                "grade": card.get("grade"),
                "would_do": [i["action"] for i in card.get("items") or []]},
    )
    await session.commit()


async def shadow_already_recorded(
    session: AsyncSession, *, scene_key: str, target: str,
) -> bool:
    row = await session.scalar(
        select(AuditLog.id).where(
            AuditLog.action == f"{scene_key}.shadow_plan",
            AuditLog.target == target,
        ).limit(1)
    )
    return row is not None


# ---------- 逐项执行 / 回读 / 反馈 ----------

async def _readback(adapter: Any, action: dict[str, Any]) -> dict[str, Any] | None:
    getter = getattr(adapter, "get_state", None)
    if getter is None:
        return None
    try:
        raw = await getter(action["entity_id"])
    except Exception:  # noqa: BLE001 回读失败按未达目标报告
        return {"ok": False, "state": "unavailable"}
    state = state_of(raw)
    if state in UNAVAILABLE_STATES:
        return {"ok": False, "state": state or "unknown"}
    service = action.get("service")
    data = action.get("data") or {}
    target = action.get("target_state")
    if target:
        ok = state == target
    elif service == "turn_off":
        ok = state == "off"
    elif service == "turn_on":
        ok = state != "off"
    elif service == "set_cover_position":
        pos = attrs_of(raw).get("current_position")
        if pos is not None and data.get("position") is not None:
            ok = abs(float(pos) - float(data["position"])) <= 5 or state in (
                "opening", "closing")
        else:
            ok = state in ("open", "opening", "closed", "closing")
    elif service == "set_temperature":
        ok = state != "off"
        current = attrs_of(raw).get("temperature")
        if current is not None and data.get("temperature") is not None:
            ok = ok and abs(float(current) - float(data["temperature"])) <= 0.6
    elif service == "set_hvac_mode":
        ok = state == str(data.get("hvac_mode", "")).lower()
    else:
        ok = True
    return {"ok": ok, "state": state}


async def execute_items(
    actions: list[dict[str, Any]], *, adapter: Any, guard: Any, member: Any,
    scene_key: str, selected_item_ids: list[str] | None = None,
    current_states: dict[str, Any] | None = None,
    manually_operated: set[str] | None = None,
) -> dict[str, Any]:
    """逐项执行（不落库）：未勾选/手动操作/状态已变跳过，失败如实列出。"""
    selected = set(selected_item_ids) if selected_item_ids is not None else None
    manually_operated = manually_operated or set()
    current_states = current_states or {}
    completed, failed, skipped = [], [], []
    feedback: list[tuple[str, str]] = []

    for action in actions:
        item_id = action.get("item_id") or action.get("entity_id")
        entry = {"item_id": item_id, "entity_id": action.get("entity_id"),
                 "name": action.get("item_name", ""),
                 "snapshot": action.get("snapshot")}
        if selected is not None and item_id not in selected:
            skipped.append({**entry, "reason": "用户取消勾选"})
            feedback.append((action["entity_id"], "rejected"))
            continue
        if action["entity_id"] in manually_operated:
            skipped.append({**entry, "reason": "执行前有人手动操作，跳过该项"})
            continue
        current_raw = current_states.get(action["entity_id"])
        if current_raw is not None and action.get("snapshot_state") is not None:
            current = state_of(current_raw)
            if current != action["snapshot_state"] \
                    and current != action.get("target_state"):
                skipped.append({**entry, "reason": f"状态已变化（{current}），跳过该项"})
                continue
        if action.get("domain") in SECURITY_DOMAINS:
            failed.append({**entry, "reason": "安防动作不进场景卡"})
            feedback.append((action["entity_id"], "failed"))
            continue
        if guard is not None:
            result = await guard.check([action], member=member, source="scene")
            if not result.passed:
                failed.append({**entry, "reason": "; ".join(result.reasons)[:300]})
                feedback.append((action["entity_id"], "failed"))
                continue
        if adapter is None:
            failed.append({**entry, "reason": "执行通道不可用"})
            feedback.append((action["entity_id"], "failed"))
            continue
        try:
            payload = dict(action.get("data") or {})
            payload["entity_id"] = action["entity_id"]
            await adapter.call_service(action["domain"], action["service"], payload)
        except Exception as exc:  # noqa: BLE001 设备离线列未完成，不重试
            failed.append({**entry, "reason": str(exc)[:300]})
            feedback.append((action["entity_id"], "failed"))
            continue
        readback = await _readback(adapter, action)
        if readback is not None and not readback["ok"]:
            failed.append({**entry, "reason": f"回读未达目标状态（{readback['state']}）"})
            feedback.append((action["entity_id"], "failed"))
            continue
        completed.append({**entry, "action": action,
                          "readback_state": readback["state"] if readback else None})
        feedback.append((action["entity_id"], "approved"))

    return {
        "completed": completed, "failed": failed, "skipped": skipped,
        "partial": bool(completed and (failed or skipped)),
        "feedback": feedback,
        "reverse_actions": [
            {**c["action"]["reverse"], "item_id": c["item_id"],
             "expected_state": c["action"].get("target_state")
             or c.get("readback_state"),
             "snapshot": c["action"].get("snapshot")}
            for c in completed if c["action"].get("reverse")
        ],
        "snapshot": {c["entity_id"]: c["action"].get("snapshot") for c in completed},
        "scene_key": scene_key,
    }


async def _record_feedback(
    session_factory: async_sessionmaker[AsyncSession], *, scene_key: str,
    proposal_id: int, member: Any, feedback: list[tuple[str, str]],
    proposal_service: Any = None,
) -> None:
    async with session_factory() as session:
        for entity_id, outcome in feedback:  # 逐项反馈，取消勾选单独学习
            add_audit(session, member_id=getattr(member, "id", None),
                      action=f"{scene_key}.item_feedback", target=entity_id,
                      detail={"outcome": outcome, "proposal_id": proposal_id})
            if outcome == "approved":
                add_audit(session, member_id=getattr(member, "id", None),
                          action=f"{scene_key}.item_executed", target=entity_id,
                          detail={"proposal_id": proposal_id})
        await session.commit()
    if proposal_service is not None and member is not None:
        for entity_id, outcome in feedback:
            await proposal_service.record_feedback(
                member.id, [f"{scene_key}:{entity_id}"],
                f"scene:{scene_key}", outcome)


async def confirm_scene_card(
    session_factory: async_sessionmaker[AsyncSession], proposal_id: int, member: Any,
    *, scene_key: str, adapter: Any = None, guard: Any = None,
    proposal_service: Any = None,
    selected_item_ids: list[str] | None = None,
    current_states: dict[str, Any] | None = None,
    manually_operated: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """逐项确认执行一张场景卡提案；结果（含撤销快照）落 execution_result。"""
    now = now or _utcnow()
    if adapter is None and proposal_service is not None:
        adapter = getattr(proposal_service, "_adapter", None)
    if guard is None and proposal_service is not None:
        guard = getattr(proposal_service, "_guard", None)
    async with session_factory() as session:
        proposal = await session.get(Proposal, proposal_id)
        if proposal is None:
            raise ValueError("proposal not found")
        if proposal.status != "pending":
            raise ValueError(f"提案状态 {proposal.status}，不可确认")
        actions = json.loads(proposal.actions_json or "[]")

    if selected_item_ids is None:
        # 未传勾选 = 按卡片默认勾选执行（未学到项默认不勾，不擅自执行）
        selected_item_ids = [
            a.get("item_id") or a["entity_id"] for a in actions
            if a.get("default_checked", True)
        ]
    result = await execute_items(
        actions, adapter=adapter, guard=guard, member=member,
        scene_key=scene_key, selected_item_ids=selected_item_ids,
        current_states=current_states, manually_operated=manually_operated)
    feedback = result.pop("feedback")
    result["auto_executed"] = False
    async with session_factory() as session:
        proposal = await session.get(Proposal, proposal_id)
        if result["completed"] and not result["failed"]:
            proposal.status = "executed"
        elif result["failed"]:
            proposal.status = "failed"
        else:
            proposal.status = "cancelled"
        proposal.decision_source = "human"
        proposal.approved_at = now
        proposal.executed_at = now if result["completed"] else None
        proposal.execution_result = json.dumps(result, ensure_ascii=False)[:8000]
        add_audit(session, member_id=getattr(member, "id", None),
                  action=f"{scene_key}.confirmed", target=f"proposal:{proposal_id}",
                  detail={"completed": [c["item_id"] for c in result["completed"]],
                          "failed": [f["item_id"] for f in result["failed"]],
                          "skipped": [s["item_id"] for s in result["skipped"]]})
        await session.commit()
    await _record_feedback(session_factory, scene_key=scene_key,
                           proposal_id=proposal_id, member=member,
                           feedback=feedback, proposal_service=proposal_service)
    return result


async def undo_scene_item(
    session_factory: async_sessionmaker[AsyncSession], proposal_id: int,
    item_id: str, member: Any, *, scene_key: str, adapter: Any = None,
    guard: Any = None, proposal_service: Any = None,
    current_states: dict[str, Any] | None = None,
    manually_operated: set[str] | None = None,
) -> dict[str, Any]:
    """逐项撤销：按执行前快照恢复；期间手动改过则不覆盖，明确跳过。"""
    if adapter is None and proposal_service is not None:
        adapter = getattr(proposal_service, "_adapter", None)
    if guard is None and proposal_service is not None:
        guard = getattr(proposal_service, "_guard", None)
    async with session_factory() as session:
        proposal = await session.get(Proposal, proposal_id)
        if proposal is None:
            raise ValueError("proposal not found")
        result = json.loads(proposal.execution_result or "{}")
        executed_at = proposal.executed_at
    if not isinstance(result, dict):
        raise ValueError("无执行记录，无法撤销")
    reverse = next((r for r in result.get("reverse_actions") or []
                    if r.get("item_id") == item_id), None)
    if reverse is None:
        raise ValueError("该项无反向动作信息，无法自动撤销")
    if item_id in (result.get("undone_items") or []):
        raise ValueError("该项已撤销")
    entity_id = reverse.get("entity_id") or item_id
    manual = set(manually_operated or set())
    if entity_id in manual:
        return {"item_id": item_id, "undone": False, "skipped": True,
                "reason": "期间有人手动操作，不覆盖手动调整"}
    current_raw = (current_states or {}).get(entity_id)
    expected = reverse.get("expected_state")
    if current_raw is not None and expected \
            and state_of(current_raw) != str(expected).lower():
        return {"item_id": item_id, "undone": False, "skipped": True,
                "reason": f"当前状态 {state_of(current_raw)} 与执行后不一致，"
                          "疑似手动改过，不覆盖"}
    if current_raw is None and executed_at is not None:
        async with session_factory() as session:
            human = await session.scalar(
                select(ProcessedEventLog.id).where(
                    ProcessedEventLog.entity_id == entity_id,
                    ProcessedEventLog.origin.in_(("human_ui", "human_physical")),
                    ProcessedEventLog.occurred_at >= executed_at,
                ).limit(1))
        if human is not None:
            return {"item_id": item_id, "undone": False, "skipped": True,
                    "reason": "期间有人手动操作，不覆盖手动调整"}
    if guard is not None:
        checked = await guard.check([reverse], member=member, source="scene_undo")
        if not checked.passed:
            raise ValueError(
                f"action guard rejected: {'; '.join(checked.reasons)[:300]}")
    if adapter is None:
        raise ValueError("执行通道不可用")
    payload = dict(reverse.get("data") or {})
    payload["entity_id"] = entity_id
    await adapter.call_service(reverse["domain"], reverse["service"], payload)
    async with session_factory() as session:
        proposal = await session.get(Proposal, proposal_id)
        result = json.loads(proposal.execution_result or "{}")
        result.setdefault("undone_items", []).append(item_id)
        proposal.execution_result = json.dumps(result, ensure_ascii=False)[:8000]
        add_audit(session, member_id=getattr(member, "id", None),
                  action=f"{scene_key}.item_undone", target=item_id,
                  detail={"proposal_id": proposal_id})
        await session.commit()
    if proposal_service is not None and member is not None:
        await proposal_service.record_feedback(
            member.id, [f"{scene_key}:{entity_id}"], f"scene:{scene_key}", "undone")
    return {"item_id": item_id, "undone": True}


async def record_manual_revert(
    session: AsyncSession, *, scene_key: str, entity_id: str,
    member_id: int | None = None, proposal_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """记录执行后手动改回（喂 L1 评估撤销率分子 + 错例回放集）。"""
    payload = {"proposal_id": proposal_id, **(detail or {})}
    payload.setdefault("scene", scene_key)
    payload.setdefault("entity_id", entity_id)
    add_audit(session, member_id=member_id,
              action=f"{scene_key}.manual_reverted", target=entity_id,
              detail=payload)
    await session.commit()


# ---------- L1 评估门槛（按场景统计，只建议不自动开） ----------

async def evaluate_l1_eligibility(
    session: AsyncSession, scene_key: str, *, m0_l1_enabled: bool = False,
) -> dict[str, Any]:
    """统计该场景执行/撤销/手动改回，判定是否建议打开 L1。

    执行数优先取逐项审计 `{scene}.item_executed`，无则按已执行提案
    的 completed 条目（再无则提案数）计；撤销取 item_undone +
    proposal.undone（该场景提案）+ undone_items；手动改回取
    `{scene}.manual_reverted`。达标只建议，M0 开关默认仍关、不自动开。
    """
    audits = (await session.scalars(
        select(AuditLog).where(AuditLog.action.in_((
            f"{scene_key}.item_executed", f"{scene_key}.item_undone",
            f"{scene_key}.manual_reverted", "proposal.undone")))
    )).all()
    executed_items = sum(1 for a in audits
                         if a.action == f"{scene_key}.item_executed")
    undone = sum(1 for a in audits if a.action == f"{scene_key}.item_undone")
    manual = sum(1 for a in audits
                 if a.action == f"{scene_key}.manual_reverted")

    proposals = (await session.scalars(
        select(Proposal).where(
            (Proposal.source == scene_key)
            | (Proposal.trace_id.like(f"{scene_key}:%"))
            | (Proposal.trace_id.like(f"scene:{scene_key}%")))
    )).all()
    proposal_ids = {p.id for p in proposals}
    undone += sum(
        1 for a in audits if a.action == "proposal.undone"
        and a.target.removeprefix("proposal:").isdigit()
        and int(a.target.removeprefix("proposal:")) in proposal_ids)
    executed = executed_items
    if not executed:
        for proposal in proposals:
            if proposal.status != "executed":
                continue
            try:
                result = json.loads(proposal.execution_result or "{}")
            except (ValueError, TypeError):
                result = {}
            if isinstance(result, dict) and result.get("completed"):
                executed += len(result["completed"])
                undone += len(result.get("undone_items") or [])
            elif isinstance(result, dict) and result.get("results"):
                executed += sum(1 for r in result["results"] if r.get("ok"))
            else:
                executed += 1
    return l1_eligibility_from_counts(
        executed, undone, manual, scene_key=scene_key,
        m0_l1_enabled=m0_l1_enabled)
