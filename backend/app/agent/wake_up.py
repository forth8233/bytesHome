"""M3 起床预备场景卡（V2.0 6.7 场景卡 ⑤）。

信号：工作日/节假日日历 + 起床时间（家庭填写或明确授权的闹钟）。
动作：起床前 10 分钟空调调到常用值；到点缓开卧室窗帘 / 渐亮灯。
前一晚提议一次，确认后次日按阶段执行；未确认不自动执行。
排除：节假日未设置起床；同卧室另有人作息不同默认只提醒（L3）；
恶劣天气不开窗帘之外的任何通风设备。档位 L2a 语义，M0 超时执行
关闭时先问；老人/儿童房不进 L1（本场景恒不自动）。影子默认开。
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.grading import THRESHOLD_VERSION
from app.agent.scene_card import (
    audit_shadow_plan,
    confirm_scene_card,
    execute_items,
    l2a_semantics,
    make_item,
    shadow_already_recorded,
    snapshot_of,
    state_of,
    undo_scene_item,
)
from app.db.models import AuditLog, Proposal
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

SCENE_KEY = "wake_up"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "shadow_mode": True,
    "wake_time": "07:00",
    "holiday_wake_time": "",  # 节假日未设置 = 节假日不触发
    "holiday_dates": [],
    "workday_dates": [],  # 调休上班日
    "pre_wake_minutes": 10,
    "propose_hour": 20,  # 前一晚提议时段起点
    "climate_entities": [],  # [{entity_id, temperature, hvac_mode}]
    "curtain_entities": [],  # [{entity_id, position}]
    "light_entities": [],  # [{entity_id, brightness_pct}]
    "ventilation_entity_id": "",
    "room_type": "normal",
    "shared_room_different_schedule": False,
}


def _config(context: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(context.get("wake_up") or context.get("config") or {})
    if "shadow_mode" in context:
        cfg["shadow_mode"] = context["shadow_mode"]
    return cfg


def _states(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = context.get("entity_states") or context.get("states") or {}
    return raw if isinstance(raw, dict) else {}


def _parse_hhmm(value: Any) -> time | None:
    try:
        hour, minute = str(value).split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return None


def is_holiday(day: date, cfg: dict[str, Any],
               context: dict[str, Any]) -> bool:
    calendar = context.get("calendar") or {}
    if calendar.get("is_holiday") is not None:
        return bool(calendar["is_holiday"])
    if context.get("is_holiday") is not None:
        return bool(context["is_holiday"])
    iso = day.isoformat()
    if iso in (cfg.get("workday_dates") or []):
        return False
    if iso in (cfg.get("holiday_dates") or []):
        return True
    return day.weekday() >= 5


def wake_time_for(day: date, cfg: dict[str, Any],
                  context: dict[str, Any]) -> time | None:
    if is_holiday(day, cfg, context):
        return _parse_hhmm(cfg.get("holiday_wake_time") or
                           context.get("holiday_wake_time"))
    return _parse_hhmm(context.get("wake_time") or cfg.get("wake_time"))


def build_wake_up_card(
    now: datetime, context: dict[str, Any], *,
    target_date: date | None = None,
) -> dict[str, Any]:
    """纯判定 + 分阶段逐项清单（pre_wake 空调 / wake 窗帘渐亮通风）。"""
    cfg = _config(context)
    states = _states(context)
    day = target_date or now.date()
    reasons: list[str] = []
    reminders: list[dict[str, Any]] = []
    unknowns: list[str] = []
    holiday = is_holiday(day, cfg, context)
    wake = wake_time_for(day, cfg, context)
    if wake is None:
        reasons.append("节假日未设置起床时间" if holiday else "未设置起床时间")
    if context.get("paused"):
        reasons.append("暂停中")

    shared_different = bool(
        context.get("shared_room_different_schedule",
                    cfg.get("shared_room_different_schedule")))
    severe_weather = bool(context.get("severe_weather")
                          or (context.get("weather") or {}).get("severe"))
    items: list[dict[str, Any]] = []

    def name_of(entity_id: str, fallback: str) -> str:
        attrs = (states.get(entity_id) or {}).get("attributes") or {}
        return str(attrs.get("friendly_name") or fallback)

    for entry in cfg.get("climate_entities") or []:
        if isinstance(entry, str):
            entry = {"entity_id": entry}
        entity_id = entry.get("entity_id", "")
        temperature = entry.get("temperature", context.get("usual_temperature"))
        if not entity_id or temperature is None:
            continue
        raw = states.get(entity_id)
        if raw is None or state_of(raw) in ("unavailable", "unknown"):
            unknowns.append(f"{entity_id} 状态未知")
            continue
        attrs = raw.get("attributes") or {}
        current = attrs.get("temperature")
        if state_of(raw) != "off" and current is not None \
                and abs(float(current) - float(temperature)) <= 0.1:
            continue
        data: dict[str, Any] = {"temperature": float(temperature)}
        if entry.get("hvac_mode"):
            data["hvac_mode"] = entry["hvac_mode"]
        reverse = (
            {"domain": "climate", "service": "set_temperature",
             "entity_id": entity_id, "data": {"temperature": float(current)}}
            if current is not None and state_of(raw) != "off"
            else {"domain": "climate", "service": "turn_off",
                  "entity_id": entity_id, "data": {}})
        items.append(make_item(
            entity_id, "climate", name_of(entity_id, "卧室空调"),
            "climate", "set_temperature", data, reverse,
            snapshot=snapshot_of(raw), phase="pre_wake",
            target_state=entry.get("hvac_mode")))

    for entry in cfg.get("curtain_entities") or []:
        if isinstance(entry, str):
            entry = {"entity_id": entry}
        entity_id = entry.get("entity_id", "")
        if not entity_id:
            continue
        raw = states.get(entity_id)
        if raw is None or state_of(raw) in ("unavailable", "unknown"):
            unknowns.append(f"{entity_id} 状态未知")
            continue
        position = int(entry.get("position", 100))
        current_pos = (raw.get("attributes") or {}).get("current_position")
        if current_pos is not None and float(current_pos) >= position:
            continue
        reverse_pos = int(float(current_pos)) if current_pos is not None else 0
        items.append(make_item(
            entity_id, "curtain", name_of(entity_id, "卧室窗帘"),
            "cover", "set_cover_position", {"position": position},
            {"domain": "cover", "service": "set_cover_position",
             "entity_id": entity_id, "data": {"position": reverse_pos}},
            snapshot=snapshot_of(raw), phase="wake",
            note="缓开窗帘"))

    for entry in cfg.get("light_entities") or []:
        if isinstance(entry, str):
            entry = {"entity_id": entry}
        entity_id = entry.get("entity_id", "")
        if not entity_id:
            continue
        raw = states.get(entity_id)
        if raw is None or state_of(raw) in ("unavailable", "unknown"):
            unknowns.append(f"{entity_id} 状态未知")
            continue
        brightness = int(entry.get("brightness_pct", 60))
        if state_of(raw) == "on":
            current_b = (raw.get("attributes") or {}).get("brightness")
            if current_b is not None and \
                    round(float(current_b) / 255 * 100) >= brightness:
                continue
        reverse = (
            {"domain": "light", "service": "turn_off",
             "entity_id": entity_id, "data": {}}
            if state_of(raw) == "off"
            else {"domain": "light", "service": "turn_on",
                  "entity_id": entity_id, "data": {}})
        items.append(make_item(
            entity_id, "light", name_of(entity_id, "卧室灯"),
            "light", "turn_on",
            {"brightness_pct": brightness, "transition": 120},
            reverse, snapshot=snapshot_of(raw), phase="wake",
            target_state="on", note="渐亮"))

    ventilation_id = cfg.get("ventilation_entity_id") or ""
    if ventilation_id:
        if severe_weather:
            reminders.append({"entity_id": ventilation_id, "kind": "ventilation",
                              "name": "通风设备",
                              "text": "天气恶劣，不开通风设备"})
        else:
            raw = states.get(ventilation_id)
            if raw is not None and state_of(raw) == "off":
                domain = ventilation_id.split(".", 1)[0]
                if domain in ("fan", "switch"):
                    items.append(make_item(
                        ventilation_id, "fresh_air",
                        name_of(ventilation_id, "新风"), domain, "turn_on", {},
                        {"domain": domain, "service": "turn_off",
                         "entity_id": ventilation_id, "data": {}},
                        snapshot=snapshot_of(raw), phase="wake",
                        target_state="on"))

    if shared_different:
        # 同卧室作息不同：默认只提醒，不生成可执行清单
        reminders.append({"entity_id": "", "kind": "schedule",
                          "name": "起床预备",
                          "text": "同卧室作息不同，只提醒不自动调整"})
        reasons.append("同卧室作息不同，只提醒")
        items = []
    if not items and not shared_different:
        reasons.append("没有可预备项，不打扰")

    semantics = l2a_semantics(context.get("m0"))
    room_type = cfg.get("room_type") or context.get("room_type", "normal")
    triggered = bool(items) and not reasons
    wake_at = datetime.combine(day, wake) if wake else None
    return {
        "scene_key": SCENE_KEY, "triggered": triggered, "reasons": reasons,
        "items": items if triggered else [],
        "reminders": reminders, "unknowns": unknowns,
        "grade": "L3" if shared_different else semantics["grade"],
        "timeout_default": semantics["timeout_default"],
        "timeout_execute_enabled": semantics["timeout_execute_enabled"],
        "room_type": room_type,  # 老人/儿童房不进 L1：本场景恒 L2a/L3
        "is_holiday": holiday,
        "wake_at": wake_at.isoformat() if wake_at else None,
        "target_date": day.isoformat(),
        "phrase": (f"明早 {wake:%H:%M} 起床预备："
                   + "、".join(i["name"] for i in items) + "，可以吗？"
                   if triggered and wake else ""),
        "buttons": ["就这样", "改一下", "明早别管"],
    }


class WakeUpService:
    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession],
                 config=None, proposal_service=None, adapter=None,
                 guard=None) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._adapter = adapter or getattr(proposal_service, "_adapter", None)
        self._guard = guard or getattr(proposal_service, "_guard", None)

    def _settings(self, context: dict[str, Any]) -> dict[str, Any]:
        cfg: dict[str, Any] = {}
        if self._config is not None:
            try:
                settings = self._config.global_settings() or {}
            except Exception:  # noqa: BLE001
                settings = {}
            cfg.update(settings.get("wake_up") or {})
            context.setdefault("m0", settings.get("m0") or {})
            if settings.get("wake_time"):
                context.setdefault("wake_time", settings["wake_time"])
        cfg.update(context.get("wake_up") or {})
        return {**DEFAULT_CONFIG, **cfg}

    async def evaluate(self, now: datetime | None = None,
                       context: dict[str, Any] | None = None) -> dict[str, Any]:
        """前一晚提议 / 次日分阶段执行已确认计划；影子只记录。"""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        context = dict(context or {})
        cfg = self._settings(context)
        context["wake_up"] = cfg
        if not cfg.get("enabled", True):
            return {"triggered": False, "mode": "disabled",
                    "reasons": ["起床预备未启用"], "items": []}
        shadow = bool(cfg.get("shadow_mode", True))
        phase = context.get("phase")
        if phase is None:
            phase = "propose" if now.hour >= int(cfg["propose_hour"]) else "execute"

        if phase == "propose":
            target_day = now.date() + timedelta(days=1)
            card = build_wake_up_card(now, context, target_date=target_day)
            if not card["triggered"]:
                return {**card, "mode": "shadow" if shadow else "waiting",
                        "phase": phase, "executed": False, "proposal_id": None}
            target = f"wake_up:{target_day.isoformat()}"
            if shadow:
                async with self._session_factory() as session:
                    if await shadow_already_recorded(
                            session, scene_key=SCENE_KEY, target=target):
                        return {**card, "mode": "shadow", "phase": phase,
                                "executed": False, "proposal_id": None,
                                "already_recorded": True}
                    await audit_shadow_plan(
                        session, scene_key=SCENE_KEY, target=target, card=card,
                        member_id=context.get("member_id"))
                return {**card, "mode": "shadow", "phase": phase,
                        "executed": False, "proposal_id": None}
            async with self._session_factory() as session:
                proposed = await session.scalar(
                    select(AuditLog.id).where(
                        AuditLog.action == "wake_up.proposed",
                        AuditLog.target == target).limit(1))
            if proposed is not None:
                return {**card, "mode": "ask", "phase": phase,
                        "executed": False, "proposal_id": None,
                        "already_recorded": True}
            if self._proposals is None:
                return {**card, "mode": "ask", "phase": phase,
                        "executed": False, "proposal_id": None,
                        "reasons": ["提案服务未接线，只生成卡片"]}
            actions = [i["action"] for i in card["items"]]
            created, status = await self._proposals.create(
                entity_id=actions[0]["entity_id"], event_type="scene:wake_up",
                actions=actions, thought="起床预备前一晚提议（V2.0 6.7）",
                suggestion=card["phrase"], risk_level="low",
                risk_source="code", trace_id=target,
                member_id=context.get("member_id"), source=SCENE_KEY,
                grade=card["grade"],
                # 计划须人工确认：永不超时执行（否则前一晚就会执行）
                timeout_default="skip", auto_execute=False,
                expire_seconds=max(900, int((
                    datetime.combine(target_day, time(12, 0)) - now
                ).total_seconds())),
                context={"trigger": {"scene": SCENE_KEY,
                                     "target_date": target_day.isoformat()},
                         "device_states": {
                             i["entity_id"]: {"state": i["snapshot_state"]}
                             for i in card["items"]},
                         "presence": {}, "model": "rule", "prompt_version": "",
                         "threshold_version": THRESHOLD_VERSION})
            async with self._session_factory() as session:
                add_audit(session, member_id=context.get("member_id"),
                          action="wake_up.proposed", target=target,
                          detail={"proposal_id":
                                  created["id"] if created else None,
                                  "items": [i["item_id"]
                                            for i in card["items"]]})
                await session.commit()
            return {**card, "mode": "ask", "phase": phase, "executed": False,
                    "proposal_id": created["id"] if created else None,
                    "proposal_status": status}

        # execute 阶段：只执行前一晚已确认的计划，按 pre_wake/wake 分段
        card = build_wake_up_card(now, context, target_date=now.date())
        if shadow:
            if card["triggered"]:
                target = f"wake_up:{now.date().isoformat()}"
                async with self._session_factory() as session:
                    if not await shadow_already_recorded(
                            session, scene_key=SCENE_KEY, target=target):
                        await audit_shadow_plan(
                            session, scene_key=SCENE_KEY, target=target,
                            card=card, member_id=context.get("member_id"))
            return {**card, "mode": "shadow", "phase": phase,
                    "executed": False, "proposal_id": None}
        plan = await self._confirmed_plan(now.date())
        if plan is None:
            return {**card, "mode": "waiting", "phase": phase,
                    "executed": False, "proposal_id": None,
                    "reasons": ["次日计划未确认，不自动执行"]}
        proposal_id, actions, done_phases = plan
        wake_at = datetime.fromisoformat(card["wake_at"]) if card["wake_at"] else None
        if wake_at is None:
            return {**card, "mode": "waiting", "phase": phase,
                    "executed": False, "proposal_id": proposal_id,
                    "reasons": card["reasons"]}
        due: list[str] = []
        if now >= wake_at - timedelta(minutes=float(cfg["pre_wake_minutes"])) \
                and "pre_wake" not in done_phases:
            due.append("pre_wake")
        if now >= wake_at and "wake" not in done_phases:
            due.append("wake")
        if not due:
            return {**card, "mode": "waiting", "phase": phase,
                    "executed": False, "proposal_id": proposal_id,
                    "reasons": ["未到执行时段或本阶段已执行"]}
        # 执行前刷新快照：以当前状态重建同实体动作的快照/撤销
        fresh = {i["entity_id"]: i["action"] for i in card["items"]}
        due_actions = []
        already_done = []
        for action in actions:
            if action.get("phase") not in due:
                continue
            refreshed = fresh.get(action["entity_id"])
            if refreshed is None:
                # 已是目标状态（或手动调好）：不重复执行、不覆盖
                already_done.append(action["entity_id"])
                continue
            due_actions.append(refreshed)
        member = context.get("member")
        result = await execute_items(
            due_actions, adapter=self._adapter, guard=self._guard,
            member=member, scene_key=SCENE_KEY,
            selected_item_ids=[a.get("item_id") or a["entity_id"]
                               for a in due_actions],
            current_states=context.get("current_states"),
            manually_operated=set(context.get("manually_operated") or []))
        feedback = result.pop("feedback")
        for entity_id in already_done:
            result["skipped"].append(
                {"item_id": entity_id, "entity_id": entity_id,
                 "reason": "已是目标状态，跳过"})
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            stored = json.loads(proposal.execution_result or "{}")
            if not isinstance(stored, dict):
                stored = {}
            stored.setdefault("completed", []).extend(result["completed"])
            stored.setdefault("failed", []).extend(result["failed"])
            stored.setdefault("skipped", []).extend(result["skipped"])
            stored.setdefault("reverse_actions", []).extend(
                result["reverse_actions"])
            stored.setdefault("snapshot", {}).update(result["snapshot"])
            stored["done_phases"] = sorted(set(done_phases) | set(due))
            stored["scene_key"] = SCENE_KEY
            stored["auto_executed"] = False
            all_phases = {a.get("phase") for a in actions}
            if all_phases <= set(stored["done_phases"]):
                proposal.status = "executed" if stored["completed"] \
                    and not stored["failed"] else "failed"
                proposal.executed_at = now
            proposal.execution_result = json.dumps(
                stored, ensure_ascii=False)[:8000]
            add_audit(session, member_id=context.get("member_id"),
                      action="wake_up.executed",
                      target=f"proposal:{proposal_id}",
                      detail={"phases": due,
                              "completed": [c["item_id"]
                                            for c in result["completed"]],
                              "failed": [f["item_id"] for f in result["failed"]]})
            for entity_id, outcome in feedback:
                add_audit(session, member_id=context.get("member_id"),
                          action="wake_up.item_feedback", target=entity_id,
                          detail={"outcome": outcome,
                                  "proposal_id": proposal_id})
                if outcome == "approved":
                    add_audit(session, member_id=context.get("member_id"),
                              action="wake_up.item_executed", target=entity_id,
                              detail={"proposal_id": proposal_id})
            await session.commit()
        if self._proposals is not None and member is not None:
            for entity_id, outcome in feedback:
                await self._proposals.record_feedback(
                    member.id, [f"wake_up:{entity_id}"], "scene:wake_up", outcome)
        return {**card, "mode": "executed", "phase": phase, "due_phases": due,
                "executed": bool(result["completed"]),
                "proposal_id": proposal_id, "result": result}

    async def _confirmed_plan(
        self, day: date
    ) -> tuple[int, list[dict[str, Any]], list[str]] | None:
        async with self._session_factory() as session:
            proposal = await session.scalar(
                select(Proposal).where(
                    Proposal.source == SCENE_KEY,
                    Proposal.trace_id == f"wake_up:{day.isoformat()}",
                    Proposal.status.in_(("approved", "executing")),
                ).order_by(Proposal.id.desc()).limit(1))
            if proposal is None:
                return None
            stored = json.loads(proposal.execution_result or "{}")
            if not isinstance(stored, dict) or not stored.get("plan_confirmed"):
                return None
            return (proposal.id, json.loads(proposal.actions_json or "[]"),
                    stored.get("done_phases") or [])

    async def confirm_plan(self, proposal_id: int, member, *,
                           selected_item_ids: list[str] | None = None,
                           now: datetime | None = None) -> dict[str, Any]:
        """前一晚确认次日计划：只登记计划，不立即执行。"""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ValueError("proposal not found")
            if proposal.status != "pending":
                raise ValueError(f"提案状态 {proposal.status}，不可确认")
            actions = json.loads(proposal.actions_json or "[]")
            if selected_item_ids is not None:
                selected = set(selected_item_ids)
                rejected = [a for a in actions
                            if (a.get("item_id") or a["entity_id"]) not in selected]
                actions = [a for a in actions
                           if (a.get("item_id") or a["entity_id"]) in selected]
                proposal.actions_json = json.dumps(actions, ensure_ascii=False)
            else:
                rejected = []
            proposal.status = "approved"
            proposal.decision_source = "human"
            proposal.approved_at = now
            proposal.execution_result = json.dumps(
                {"plan_confirmed": True, "pending_execution": False,
                 "done_phases": [], "completed": [], "failed": [],
                 "skipped": [], "reverse_actions": [], "snapshot": {},
                 "scene_key": SCENE_KEY}, ensure_ascii=False)
            add_audit(session, member_id=getattr(member, "id", None),
                      action="wake_up.plan_confirmed",
                      target=f"proposal:{proposal_id}",
                      detail={"items": [a.get("item_id") for a in actions],
                              "rejected": [a.get("item_id") for a in rejected]})
            for action in rejected:  # 逐项拒绝单独学习
                add_audit(session, member_id=getattr(member, "id", None),
                          action="wake_up.item_feedback",
                          target=action["entity_id"],
                          detail={"outcome": "rejected",
                                  "proposal_id": proposal_id})
            await session.commit()
        if self._proposals is not None and member is not None:
            for action in rejected:
                await self._proposals.record_feedback(
                    member.id, [f"wake_up:{action['entity_id']}"],
                    "scene:wake_up", "rejected")
        return {"proposal_id": proposal_id, "plan_confirmed": True,
                "items": [a.get("item_id") or a["entity_id"] for a in actions]}

    async def confirm_card(self, proposal_id: int, member, **kwargs) -> dict[str, Any]:
        """兼容逐项确认入口（立即执行）；前一晚计划请用 confirm_plan。"""
        return await confirm_scene_card(
            self._session_factory, proposal_id, member, scene_key=SCENE_KEY,
            adapter=self._adapter, guard=self._guard,
            proposal_service=self._proposals, **kwargs)

    async def undo_item(self, proposal_id: int, item_id: str, member,
                        **kwargs) -> dict[str, Any]:
        return await undo_scene_item(
            self._session_factory, proposal_id, item_id, member,
            scene_key=SCENE_KEY, adapter=self._adapter, guard=self._guard,
            proposal_service=self._proposals, **kwargs)
