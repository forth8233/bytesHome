"""M2 回家迎接场景卡（V2.0 6.5 场景卡 ③）。

触发：离家 >30 分钟后归来，且门锁/玄关有事件（必需信号，缺一不触发）。
动作：天暗开玄关灯、空调恢复常用值、新风按空气质量，均为 L2a 语义；
M0 超时执行关闭时先问（提案 pending，过期取消不执行）。
不做：不自动开锁（安防动作永不进卡）、不播报成员姓名与行踪。
异常：家里已有人时只处理玄关灯。影子模式默认开，只记录不打扰。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.grading import THRESHOLD_VERSION
from app.agent.scene_card import (
    audit_shadow_plan,
    confirm_scene_card,
    l2a_semantics,
    make_item,
    shadow_already_recorded,
    snapshot_of,
    state_of,
    undo_scene_item,
)
from app.db.models import AuditLog
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

SCENE_KEY = "homecoming"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "shadow_mode": True,
    "min_away_minutes": 30,
    "entry_light_entity_id": "",
    "entry_entities": [],  # 门锁/玄关事件实体（只读信号，永不控制）
    "climate_entities": [],  # [{entity_id, temperature, hvac_mode}] 常用值
    "fresh_air_entity_id": "",
    "co2_threshold": 1000,
    "pm25_threshold": 35,
    "cooldown_minutes": 30,
}


def _config(context: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(context.get("homecoming") or context.get("config") or {})
    if "shadow_mode" in context:
        cfg["shadow_mode"] = context["shadow_mode"]
    return cfg


def _states(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = context.get("entity_states") or context.get("states") or {}
    return raw if isinstance(raw, dict) else {}


def _name(entity_id: str, state: dict[str, Any] | None, fallback: str) -> str:
    attrs = (state or {}).get("attributes") or {}
    return str(attrs.get("friendly_name") or fallback)


def build_homecoming_card(
    now: datetime, context: dict[str, Any]
) -> dict[str, Any]:
    """纯判定 + 逐项清单。context 见模块 docstring / wiring 组装。"""
    cfg = _config(context)
    states = _states(context)
    reasons: list[str] = []
    unknowns: list[str] = []

    away = context.get("away_minutes")
    if away is None:
        reasons.append("离家时长未知")
    elif float(away) <= float(cfg["min_away_minutes"]):
        reasons.append(f"离家未超过 {float(cfg['min_away_minutes']):g} 分钟")
    if not context.get("entry_event"):
        reasons.append("无门锁/玄关事件")
    if context.get("paused"):
        reasons.append("暂停中")
    if context.get("already_triggered"):
        reasons.append("本次归来已触发")

    already_home = bool(
        context.get("someone_home_before") or context.get("already_home")
        or context.get("others_home"))
    items: list[dict[str, Any]] = []

    # 玄关灯：天暗才开；天暗未知不猜
    light_id = cfg.get("entry_light_entity_id") or ""
    if light_id:
        raw = states.get(light_id)
        if raw is None or state_of(raw) in ("unavailable", "unknown"):
            unknowns.append("玄关灯状态未知")
        elif context.get("is_dark") is None:
            unknowns.append("无法确认天色，不开玄关灯")
        elif context.get("is_dark") and state_of(raw) == "off":
            snapshot = snapshot_of(raw)
            items.append(make_item(
                light_id, "light", _name(light_id, raw, "玄关灯"),
                "light", "turn_on", {},
                {"domain": "light", "service": "turn_off",
                 "entity_id": light_id, "data": {}},
                snapshot=snapshot, target_state="on"))

    if not already_home:
        # 空调恢复常用值（配置的常用温度/模式；已是常用值不展示）
        for entry in cfg.get("climate_entities") or []:
            if isinstance(entry, str):
                entry = {"entity_id": entry}
            entity_id = entry.get("entity_id", "")
            if not entity_id or entity_id.startswith("lock."):
                continue
            raw = states.get(entity_id)
            if raw is None or state_of(raw) in ("unavailable", "unknown"):
                unknowns.append(f"{entity_id} 状态未知")
                continue
            temperature = entry.get("temperature",
                                    context.get("usual_temperature"))
            hvac_mode = entry.get("hvac_mode")
            attrs = raw.get("attributes") or {}
            current_temp = attrs.get("temperature")
            if state_of(raw) != "off" and temperature is not None \
                    and current_temp is not None \
                    and abs(float(current_temp) - float(temperature)) <= 0.1 \
                    and (not hvac_mode or state_of(raw) == hvac_mode):
                continue
            snapshot = snapshot_of(raw)
            if temperature is not None:
                data: dict[str, Any] = {"temperature": float(temperature)}
                if hvac_mode:
                    data["hvac_mode"] = hvac_mode
                service = "set_temperature"
                reverse_data = {}
                if current_temp is not None:
                    reverse_data["temperature"] = float(current_temp)
                reverse = (
                    {"domain": "climate", "service": "set_temperature",
                     "entity_id": entity_id, "data": reverse_data}
                    if reverse_data and state_of(raw) != "off"
                    else {"domain": "climate", "service": "turn_off",
                          "entity_id": entity_id, "data": {}})
            elif hvac_mode:
                service, data = "set_hvac_mode", {"hvac_mode": hvac_mode}
                reverse = {"domain": "climate", "service": "turn_off",
                           "entity_id": entity_id, "data": {}}
            else:
                continue  # 无常用值不编造
            items.append(make_item(
                entity_id, "climate", _name(entity_id, raw, "空调"),
                "climate", service, data, reverse, snapshot=snapshot,
                target_state=hvac_mode or None))

        # 新风按空气质量：超阈值才开，信号缺失不猜
        fresh_id = cfg.get("fresh_air_entity_id") or ""
        if fresh_id:
            air = context.get("air_quality") or {}
            co2, pm25 = air.get("co2"), air.get("pm25")
            if co2 is None and pm25 is None:
                unknowns.append("空气质量未知，不开新风")
            else:
                poor = (co2 is not None
                        and float(co2) > float(cfg["co2_threshold"])) or \
                       (pm25 is not None
                        and float(pm25) > float(cfg["pm25_threshold"]))
                raw = states.get(fresh_id)
                if poor and raw is not None and state_of(raw) == "off":
                    domain = fresh_id.split(".", 1)[0]
                    if domain in ("fan", "switch"):
                        items.append(make_item(
                            fresh_id, "fresh_air",
                            _name(fresh_id, raw, "新风"), domain, "turn_on", {},
                            {"domain": domain, "service": "turn_off",
                             "entity_id": fresh_id, "data": {}},
                            snapshot=snapshot_of(raw), target_state="on"))

    if not items:
        reasons.append("没有可迎接项，不打扰")
    triggered = not reasons
    semantics = l2a_semantics(context.get("m0"))
    phrase = ""
    if triggered:
        # 不播报姓名/行踪；只说要做什么
        phrase = "欢迎回家。" + "、".join(i["name"] for i in items) + "要打开吗？"
    return {
        "scene_key": SCENE_KEY, "triggered": triggered, "reasons": reasons,
        "items": items if triggered else [], "reminders": [],
        "unknowns": unknowns, "grade": semantics["grade"],
        "timeout_default": semantics["timeout_default"],
        "timeout_execute_enabled": semantics["timeout_execute_enabled"],
        "phrase": phrase, "already_home": already_home,
        "buttons": ["打开", "改一下", "不用"],
    }


class HomecomingService:
    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession],
                 config=None, proposal_service=None, adapter=None,
                 guard=None) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._adapter = adapter
        self._guard = guard

    def _settings(self, context: dict[str, Any]) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        if self._config is not None:
            try:
                settings = self._config.global_settings() or {}
            except Exception:  # noqa: BLE001
                settings = {}
            merged.update(settings.get("homecoming") or {})
            context.setdefault("m0", settings.get("m0") or {})
        merged.update(context.get("homecoming") or {})
        return merged

    async def evaluate(self, now: datetime | None = None,
                       context: dict[str, Any] | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        context = dict(context or {})
        cfg = {**DEFAULT_CONFIG, **self._settings(context)}
        context["homecoming"] = cfg
        if not cfg.get("enabled", True):
            return {"triggered": False, "mode": "disabled",
                    "reasons": ["回家迎接未启用"], "items": []}
        card = build_homecoming_card(now, context)
        shadow = bool(cfg.get("shadow_mode", True))
        mode = "shadow" if shadow else card_mode(card)
        if not card["triggered"]:
            return {**card, "mode": mode, "executed": False, "proposal_id": None}

        episode = str(context.get("episode_id") or context.get("entry_event_id")
                      or now.date().isoformat())
        target = f"homecoming:{episode}"
        async with self._session_factory() as session:
            if shadow and await shadow_already_recorded(
                    session, scene_key=SCENE_KEY, target=target):
                return {**card, "mode": "shadow", "executed": False,
                        "proposal_id": None, "already_recorded": True}
            if not shadow:
                # 冷却期内不重复建提案（周期评估重复调用）
                cutoff = now - timedelta(minutes=float(cfg["cooldown_minutes"]))
                recent = await session.scalar(
                    select(AuditLog.id).where(
                        AuditLog.action == "homecoming.triggered",
                        AuditLog.target == target,
                        AuditLog.created_at >= cutoff).limit(1))
                if recent is not None:
                    return {**card, "mode": mode, "executed": False,
                            "proposal_id": None, "already_recorded": True}
            if shadow:
                await audit_shadow_plan(
                    session, scene_key=SCENE_KEY, target=target, card=card,
                    member_id=context.get("member_id"))
                return {**card, "mode": "shadow", "executed": False,
                        "proposal_id": None}

        if self._proposals is None:
            return {**card, "mode": mode, "executed": False,
                    "proposal_id": None, "reasons": ["提案服务未接线，只生成卡片"]}
        actions = [i["action"] for i in card["items"]]
        created, status = await self._proposals.create(
            entity_id=actions[0]["entity_id"],
            event_type="scene:homecoming", actions=actions,
            thought="回家迎接场景卡（V2.0 6.5）", suggestion=card["phrase"],
            risk_level="low", risk_source="code",
            trace_id=f"homecoming:{episode}",
            member_id=context.get("member_id"), source=SCENE_KEY,
            grade=card["grade"], timeout_default=card["timeout_default"],
            auto_execute=False,  # L2a 语义；M0 超时关时先问，绝不直达执行
            context={"trigger": {"scene": SCENE_KEY,
                                 "away_minutes": context.get("away_minutes"),
                                 "already_home": card["already_home"]},
                     "device_states": {
                         i["entity_id"]: {"state": i["snapshot_state"]}
                         for i in card["items"]},
                     "presence": {}, "model": "rule", "prompt_version": "",
                     "threshold_version": THRESHOLD_VERSION})
        async with self._session_factory() as session:
            add_audit(session, member_id=context.get("member_id"),
                      action="homecoming.triggered", target=target,
                      detail={"proposal_id": created["id"] if created else None,
                              "items": [i["item_id"] for i in card["items"]],
                              "grade": card["grade"],
                              "timeout_execute_enabled":
                                  card["timeout_execute_enabled"]})
            await session.commit()
        return {**card, "mode": mode, "executed": False,
                "proposal_id": created["id"] if created else None,
                "proposal_status": status}

    async def confirm_card(self, proposal_id: int, member, **kwargs) -> dict[str, Any]:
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


def card_mode(card: dict[str, Any]) -> str:
    return "l2a" if card.get("timeout_execute_enabled") else "ask"
