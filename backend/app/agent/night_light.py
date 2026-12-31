"""M3 起夜微光场景卡（V2.0 6.6 场景卡 ④ + D1 默认）。

本地确定性规则，不经 LLM：深夜时段 + 过道/卫生间人体传感器（必需，
无则不做）→ 指定低亮度灯 10%；无人 3 分钟后关闭本场景自己打开的灯，
期间有人手动操作则不再关闭。灯已开 / 用户已手动操作时排除。

D1 默认：仅走廊/卫生间低亮度灯可单独授权（d1_authorized +
authorized_light_entity_ids）进自动；老人卧室内不开例外，老人/儿童房
不进 L1（硬规则）。自动执行还须 L1 资格达标（≥60 次、撤销率<5%，
只建议不自动开）且 M0 L1 开关打开；否则影子记录或先问提案。
影子模式默认开。
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.grading import THRESHOLD_VERSION
from app.core.timeutil import dedupe_cutoff_utc, local_to_utc_naive
from app.agent.scene_card import (
    audit_shadow_plan,
    confirm_scene_card,
    evaluate_l1_eligibility,
    make_item,
    snapshot_of,
    state_of,
    undo_scene_item,
)
from app.db.models import AuditLog, ProcessedEventLog
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

SCENE_KEY = "night_light"
D1_AREAS = {"corridor", "bathroom", "hallway", "toilet"}
PROTECTED_ROOM_TYPES = {"elderly", "child"}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "shadow_mode": True,
    "night_start": "23:00",
    "night_end": "06:00",
    "brightness_pct": 10,
    "max_brightness_pct": 20,  # D1 低亮度上限，配置超过也封顶
    "vacant_off_minutes": 3,
    # [{sensor_entity_id, light_entity_id, area, room_type}]
    "sensors": [],
    # D1 单独授权：默认关；打开后仅授权清单内的走廊/卫生间灯可自动
    "d1_authorized": False,
    "authorized_light_entity_ids": [],
}


def _config(context: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(context.get("night_light") or context.get("config") or {})
    if "shadow_mode" in context:
        cfg["shadow_mode"] = context["shadow_mode"]
    return cfg


def _states(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = context.get("entity_states") or context.get("states") or {}
    return raw if isinstance(raw, dict) else {}


def _parse_hhmm(value: Any, default: time) -> time:
    try:
        hour, minute = str(value).split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return default


def in_night_window(now: datetime, start: time, end: time) -> bool:
    current = now.time()
    if start <= end:
        return start <= current < end
    return current >= start or current < end  # 跨午夜


def d1_authorized_for(cfg: dict[str, Any], sensor: dict[str, Any]) -> bool:
    """D1：走廊/卫生间 + 单独授权 + 授权清单；老人/儿童房永不例外。"""
    if sensor.get("room_type") in PROTECTED_ROOM_TYPES:
        return False
    if str(sensor.get("area", "")).lower() not in D1_AREAS:
        return False
    if not cfg.get("d1_authorized"):
        return False
    authorized = cfg.get("authorized_light_entity_ids") or []
    return not authorized or sensor.get("light_entity_id") in authorized


def build_night_light_card(
    now: datetime, context: dict[str, Any]
) -> dict[str, Any]:
    """纯确定性判定（不经 LLM）。传感器必需，缺失不触发。"""
    cfg = _config(context)
    states = _states(context)
    reasons: list[str] = []
    unknowns: list[str] = []
    start = _parse_hhmm(cfg.get("night_start"), time(23, 0))
    end = _parse_hhmm(cfg.get("night_end"), time(6, 0))
    if not in_night_window(now, start, end):
        reasons.append("不在深夜时段")
    if context.get("paused"):
        reasons.append("暂停中")
    sensors = cfg.get("sensors") or context.get("sensors") or []
    if not sensors:
        reasons.append("未配置过道/卫生间人体传感器（必需信号缺失）")

    brightness = min(int(cfg.get("brightness_pct", 10)),
                     int(cfg.get("max_brightness_pct", 20)))
    brightness = max(1, brightness)
    manual = set(context.get("manually_operated") or
                 context.get("manual_entity_ids") or [])
    items: list[dict[str, Any]] = []
    triggered_sensors: list[dict[str, Any]] = []
    any_sensor_on = False
    for sensor in sensors:
        if not isinstance(sensor, dict):
            continue
        sensor_id = sensor.get("sensor_entity_id") or sensor.get("entity_id", "")
        light_id = sensor.get("light_entity_id", "")
        raw_sensor = states.get(sensor_id)
        if raw_sensor is None or state_of(raw_sensor) in ("unavailable", "unknown"):
            unknowns.append(f"{sensor_id} 状态未知")
            continue
        if state_of(raw_sensor) != "on":
            continue
        any_sensor_on = True
        if not light_id:
            unknowns.append(f"{sensor_id} 未指定微光灯")
            continue
        raw_light = states.get(light_id)
        if raw_light is None or state_of(raw_light) in ("unavailable", "unknown"):
            unknowns.append(f"{light_id} 状态未知")
            continue
        if state_of(raw_light) == "on":
            continue  # 灯已开着，排除
        if light_id in manual:
            continue  # 用户已手动操作，排除
        attrs = raw_light.get("attributes") or {}
        item = make_item(
            light_id, "light",
            str(attrs.get("friendly_name") or light_id),
            "light", "turn_on", {"brightness_pct": brightness},
            {"domain": "light", "service": "turn_off",
             "entity_id": light_id, "data": {}},
            snapshot=snapshot_of(raw_light), target_state="on",
            note=f"起夜微光 {brightness}%")
        item["area"] = sensor.get("area")
        item["room_type"] = sensor.get("room_type", "normal")
        item["d1_authorized"] = d1_authorized_for(cfg, sensor)
        item["sensor_entity_id"] = sensor_id
        item["action"]["sensor_entity_id"] = sensor_id
        items.append(item)
        triggered_sensors.append(sensor)

    if sensors and not any_sensor_on and not unknowns:
        reasons.append("过道/卫生间无人")
    if not items and not reasons:
        reasons.append("灯已开或已手动操作，不打扰")
    triggered = bool(items) and not reasons
    # 档位：全项 D1 授权且非老人儿童房才可能 L1（还须资格+M0，见 service）
    l1_candidate = bool(items) and all(
        i["d1_authorized"] and i["room_type"] not in PROTECTED_ROOM_TYPES
        for i in items)
    return {
        "scene_key": SCENE_KEY, "triggered": triggered, "reasons": reasons,
        "items": items if triggered else [], "reminders": [],
        "unknowns": unknowns, "brightness_pct": brightness,
        "l1_candidate": l1_candidate,
        "grade": "L1" if l1_candidate else "L2b",
        "phrase": "起夜微光" if triggered else "",
        "deterministic": True, "llm_used": False,
    }


class NightLightService:
    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession],
                 config=None, proposal_service=None, adapter=None,
                 guard=None) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._adapter = adapter or getattr(proposal_service, "_adapter", None)
        self._guard = guard or getattr(proposal_service, "_guard", None)

    def _settings(self, context: dict[str, Any]) -> tuple[dict[str, Any], dict]:
        cfg: dict[str, Any] = {}
        m0: dict[str, Any] = dict(context.get("m0") or {})
        if self._config is not None:
            try:
                settings = self._config.global_settings() or {}
            except Exception:  # noqa: BLE001
                settings = {}
            cfg.update(settings.get("night_light") or {})
            m0 = {**(settings.get("m0") or {}), **m0}
        cfg.update(context.get("night_light") or {})
        return {**DEFAULT_CONFIG, **cfg}, m0

    async def evaluate(self, now: datetime | None = None,
                       context: dict[str, Any] | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        context = dict(context or {})
        cfg, m0 = self._settings(context)
        context["night_light"] = cfg
        if not cfg.get("enabled", True):
            return {"triggered": False, "mode": "disabled",
                    "reasons": ["起夜微光未启用"], "items": []}
        # 无人回收优先：本场景自己开的灯，无人满 3 分钟关闭
        turned_off = await self._maybe_turn_off(now, context, cfg)
        card = build_night_light_card(now, context)
        shadow = bool(cfg.get("shadow_mode", True))
        if not card["triggered"]:
            return {**card, "mode": "shadow" if shadow else "waiting",
                    "executed": False, "proposal_id": None,
                    "turned_off": turned_off}
        night_key = now.date().isoformat()
        target = f"night_light:{night_key}:"
        target += ",".join(sorted(i["item_id"] for i in card["items"]))
        if shadow:
            async with self._session_factory() as session:
                recent = await session.scalar(
                    select(AuditLog.id).where(
                        AuditLog.action == "night_light.shadow_plan",
                        AuditLog.target == target,
                        AuditLog.created_at >= dedupe_cutoff_utc(now, timedelta(minutes=10)),
                    ).limit(1))
                if recent is not None:
                    return {**card, "mode": "shadow", "executed": False,
                            "proposal_id": None, "already_recorded": True,
                            "turned_off": turned_off}
                await audit_shadow_plan(
                    session, scene_key=SCENE_KEY, target=target, card=card,
                    member_id=context.get("member_id"))
            return {**card, "mode": "shadow", "executed": False,
                    "proposal_id": None, "turned_off": turned_off}

        async with self._session_factory() as session:
            recent = await session.scalar(
                select(AuditLog.id).where(
                    AuditLog.action == "night_light.triggered",
                    AuditLog.target == target,
                    AuditLog.created_at >= dedupe_cutoff_utc(now, timedelta(minutes=5)),
                ).limit(1))
        if recent is not None:
            return {**card, "mode": "ask", "executed": False,
                    "proposal_id": None, "already_recorded": True,
                    "turned_off": turned_off}
        # 自动门禁：D1 授权 + L1 资格达标 + M0 L1 开关，三者缺一先问
        eligible = context.get("l1_eligible")
        if eligible is None:
            async with self._session_factory() as session:
                report = await evaluate_l1_eligibility(
                    session, SCENE_KEY,
                    m0_l1_enabled=bool(m0.get("l1_enabled", False)))
            eligible = report["eligible"]
        auto = bool(card["l1_candidate"] and eligible
                    and m0.get("l1_enabled", False))
        grade = "L1" if auto else "L2b"
        if self._proposals is None:
            return {**card, "mode": "auto" if auto else "ask", "grade": grade,
                    "executed": False, "proposal_id": None,
                    "reasons": ["提案服务未接线，只生成卡片"],
                    "turned_off": turned_off}
        actions = [i["action"] for i in card["items"]]
        created, status = await self._proposals.create(
            entity_id=actions[0]["entity_id"], event_type="scene:night_light",
            actions=actions, thought="起夜微光（本地确定性规则，不经 LLM）",
            suggestion=card["phrase"], risk_level="low", risk_source="code",
            trace_id=f"night_light:{night_key}:{now:%H%M}",
            member_id=context.get("member_id"), source=SCENE_KEY,
            grade=grade, timeout_default="skip", auto_execute=auto,
            context={"trigger": {"scene": SCENE_KEY, "deterministic": True},
                     "device_states": {
                         i["entity_id"]: {"state": i["snapshot_state"]}
                         for i in card["items"]},
                     "presence": {}, "model": "rule", "prompt_version": "",
                     "threshold_version": THRESHOLD_VERSION})
        proposal_id = created["id"] if created else None
        executed = False
        if auto and proposal_id is not None:
            summary = await self._proposals.process_auto_approved()
            executed = summary.get("executed", 0) > 0
            if executed:
                await self._record_own_on(now, card, proposal_id, context)
        async with self._session_factory() as session:
            add_audit(session, member_id=context.get("member_id"),
                      action="night_light.triggered", target=target,
                      detail={"proposal_id": proposal_id, "grade": grade,
                              "auto": auto, "executed": executed,
                              "items": [i["item_id"] for i in card["items"]]})
            await session.commit()
        return {**card, "mode": "auto" if auto else "ask", "grade": grade,
                "executed": executed, "proposal_id": proposal_id,
                "proposal_status": status, "turned_off": turned_off}

    async def _record_own_on(self, now, card, proposal_id, context) -> None:
        async with self._session_factory() as session:
            for item in card["items"]:
                add_audit(session, member_id=context.get("member_id"),
                          action="night_light.turned_on", target=item["entity_id"],
                          detail={"proposal_id": proposal_id,
                                  "brightness_pct": card["brightness_pct"],
                                  "sensor_entity_id": item.get("sensor_entity_id"),
                                  "at": now.isoformat()})
            await session.commit()

    async def note_confirmed_on(self, proposal_id: int, card: dict[str, Any],
                                now: datetime | None = None) -> None:
        """先问确认开灯后登记为本场景自己开的灯（供无人回收）。"""
        await self._record_own_on(
            now or datetime.now(timezone.utc).replace(tzinfo=None),
            card, proposal_id, {})

    async def _maybe_turn_off(self, now, context, cfg) -> list[dict[str, Any]]:
        """无人满 vacant_off_minutes 关闭本场景自己开的灯；手动操作过不关。"""
        vacant = context.get("vacant_minutes")
        sensor_states = _states(context)
        sensors = cfg.get("sensors") or []
        # vacant 可按灯/传感器给出 dict，或全局数值
        results: list[dict[str, Any]] = []
        async with self._session_factory() as session:
            rows = (await session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "night_light.turned_on")
                .order_by(AuditLog.id.desc()).limit(20))).all()
            closed = {}
            for row in (await session.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "night_light.turned_off")
                    .order_by(AuditLog.id.desc()).limit(50))).all():
                closed.setdefault(row.target, row.id)
        seen: set[str] = set()
        for row in rows:
            light_id = row.target
            if light_id in seen or closed.get(light_id, 0) > row.id:
                continue  # 本轮自开灯已回收；新一轮 turned_on 不受旧记录影响
            seen.add(light_id)
            detail = json.loads(row.detail_json or "{}")
            sensor_id = detail.get("sensor_entity_id")
            # 传感器仍有人则不关
            if sensor_id and state_of(sensor_states.get(sensor_id)) == "on":
                continue
            minutes = None
            if isinstance(vacant, dict):
                minutes = vacant.get(light_id, vacant.get(sensor_id))
            elif vacant is not None:
                minutes = vacant
            if minutes is None:
                # 以传感器 last_changed 推算无人时长（调用方已组装时优先）
                raw = sensor_states.get(sensor_id) or {}
                changed = raw.get("last_changed")
                if isinstance(changed, str):
                    try:
                        parsed = datetime.fromisoformat(
                            changed.replace("Z", "+00:00"))
                        if parsed.tzinfo is not None:
                            parsed = parsed.astimezone(timezone.utc) \
                                .replace(tzinfo=None)
                        minutes = (now - parsed).total_seconds() / 60
                    except ValueError:
                        minutes = None
            if minutes is None or float(minutes) < float(cfg["vacant_off_minutes"]):
                continue
            manual = set(context.get("manually_operated") or
                         context.get("manual_entity_ids") or [])
            raw_light = sensor_states.get(light_id)
            brightness_now = None
            if raw_light is not None:
                raw_brightness = (raw_light.get("attributes") or {}).get("brightness")
                if raw_brightness is not None:
                    brightness_now = round(float(raw_brightness) / 255 * 100)
            if light_id in manual or (
                    brightness_now is not None
                    and abs(brightness_now - int(detail.get("brightness_pct", 10))) > 5):
                results.append({"entity_id": light_id, "turned_off": False,
                                "reason": "期间有人手动操作，不关闭"})
                continue
            if raw_light is not None and state_of(raw_light) == "off":
                continue
            if cfg.get("shadow_mode", True):
                async with self._session_factory() as session:
                    add_audit(session, member_id=context.get("member_id"),
                              action="night_light.shadow_turn_off",
                              target=light_id,
                              detail={"vacant_minutes": minutes})
                    await session.commit()
                results.append({"entity_id": light_id, "turned_off": False,
                                "mode": "shadow",
                                "reason": "影子运行，只记录本会关闭"})
                continue
            # 撤回本场景自己的临时动作，不视为关机类；仍过 ActionGuard
            action = {"domain": "light", "service": "turn_off",
                      "entity_id": light_id, "data": {}}
            async with self._session_factory() as session:
                human = await session.scalar(
                    select(ProcessedEventLog.id).where(
                        ProcessedEventLog.entity_id == light_id,
                        ProcessedEventLog.origin.in_(
                            ("human_ui", "human_physical")),
                        ProcessedEventLog.occurred_at >= row.created_at,
                    ).limit(1))
            if human is not None:
                results.append({"entity_id": light_id, "turned_off": False,
                                "reason": "期间有人手动操作，不关闭"})
                continue
            if self._guard is not None:
                checked = await self._guard.check(
                    [action], member=None, source="scene")
                if not checked.passed:
                    results.append({"entity_id": light_id, "turned_off": False,
                                    "reason": "; ".join(checked.reasons)[:200]})
                    continue
            if self._adapter is None:
                results.append({"entity_id": light_id, "turned_off": False,
                                "reason": "执行通道不可用"})
                continue
            await self._adapter.call_service(
                "light", "turn_off", {"entity_id": light_id})
            async with self._session_factory() as session:
                add_audit(session, member_id=context.get("member_id"),
                          action="night_light.turned_off", target=light_id,
                          detail={"vacant_minutes": minutes,
                                  "own_light": True})
                await session.commit()
            results.append({"entity_id": light_id, "turned_off": True})
        return results

    async def confirm_card(self, proposal_id: int, member, **kwargs) -> dict[str, Any]:
        result = await confirm_scene_card(
            self._session_factory, proposal_id, member, scene_key=SCENE_KEY,
            adapter=self._adapter, guard=self._guard,
            proposal_service=self._proposals, **kwargs)
        if result.get("completed"):
            card = {"items": [{"entity_id": c["entity_id"],
                               "sensor_entity_id":
                                   (c.get("action") or {}).get(
                                       "sensor_entity_id")}
                              for c in result["completed"]],
                    "brightness_pct": DEFAULT_CONFIG["brightness_pct"]}
            # 亮度以动作数据为准
            for item, completed in zip(card["items"], result["completed"]):
                data = (completed.get("action") or {}).get("data") or {}
                if data.get("brightness_pct") is not None:
                    card["brightness_pct"] = data["brightness_pct"]
            await self._record_own_on(
                datetime.now(timezone.utc).replace(tzinfo=None),
                card, proposal_id, {})
        return result

    async def undo_item(self, proposal_id: int, item_id: str, member,
                        **kwargs) -> dict[str, Any]:
        return await undo_scene_item(
            self._session_factory, proposal_id, item_id, member,
            scene_key=SCENE_KEY, adapter=self._adapter, guard=self._guard,
            proposal_service=self._proposals, **kwargs)
