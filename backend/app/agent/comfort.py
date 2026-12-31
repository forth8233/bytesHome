"""M4 舒适类场景卡（V2.0 6.8 第 4 波 + 6.10 全局抑制仲裁）。

逐个场景卡化，复用 scene_card 共享层：影子默认开、先问后做（需确认语义
在 M0 超时执行关闭时只先问，绝不直达执行）、逐项反馈/回读/撤销。
必需信号缺失不触发、不猜；燃气/烟感告警期间应急禁动（emergency）；
不控制热水器/灶具；手动调整后让位；整卡档位取最严格动作。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.emergency import active_emergencies, emergency_block_reason
from app.core.timeutil import dedupe_cutoff_utc, local_to_utc_naive
from app.agent.grading import THRESHOLD_VERSION
from app.agent.grading import normalize_grade
from app.agent.scene_card import (
    audit_shadow_plan,
    confirm_scene_card,
    confirm_semantics,
    make_item,
    snapshot_of,
    state_of,
    undo_scene_item,
)
from app.agent.suppression import (
    DEFAULT_SUPPRESSION,
    arbitrate_candidates,
    daily_reminder_count,
)
from app.db.models import AuditLog
from app.memory.service import resolve_preference
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

SCENE_KEYS = ("air_quality", "climate_comfort", "shower", "cooking",
              "movie", "vacancy_saving", "lighting_sunlight")
# 通用 adjustment 场景 -> M4 接管场景（接管后通用触发不重复）
TAKEOVER_MAP = {
    "air_quality": "air_quality", "temp_drift": "climate_comfort",
    "humidity": "climate_comfort", "shower": "shower",
    "cooking": "cooking", "movie": "movie",
    "vacancy_saving": "vacancy_saving", "lighting": "lighting_sunlight",
    "sunlight": "lighting_sunlight",
}
# 永不控制：热水器/灶具（按 domain 或实体名识别）
FORBIDDEN_CONTROL_HINTS = ("water_heater", "stove", "cooktop", "gas_cooker")

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "shadow_mode": True,
    "suppression": dict(DEFAULT_SUPPRESSION),
    "scenes": {
        "air_quality": {
            "enabled": True, "shadow_mode": True,
            "co2_entity_id": "", "pm25_entity_id": "",
            "fresh_air_entity_id": "",
            "co2_threshold": 1000, "pm25_threshold": 35,
        },
        "climate_comfort": {
            "enabled": True, "shadow_mode": True,
            "temperature_entity_id": "", "humidity_entity_id": "",
            "presence_entity_id": "", "climate_entity_id": "",
            "dehumidifier_entity_id": "", "humidifier_entity_id": "",
            "target_temperature": None, "humidity_low": 40,
            "humidity_high": 60, "space_id": None, "room_type": "normal",
        },
        "shower": {
            "enabled": True, "shadow_mode": True,
            "humidity_entity_id": "", "exhaust_entity_id": "",
            "humidity_rise_threshold": 10,
        },
        "cooking": {
            "enabled": True, "shadow_mode": True,
            "range_hood_entity_id": "", "kitchen_power_entity_id": "",
            "power_threshold_w": 100, "exhaust_entity_id": "",
        },
        "movie": {
            "enabled": True, "shadow_mode": True,
            "media_entity_id": "", "light_entities": [],
            "curtain_entities": [],
        },
        "vacancy_saving": {
            "enabled": True, "shadow_mode": True,
            "presence_entity_id": "", "vacant_minutes_threshold": 30,
            "adjust_entities": [], "shutdown_entities": [],
            "room_type": "normal",
        },
        "lighting_sunlight": {
            "enabled": True, "shadow_mode": True,
            "illuminance_entity_id": "", "sun_entity_id": "sun.sun",
            "low_lux": 50, "high_lux": 1000,
            "light_entities": [], "curtain_entities": [],
        },
    },
}


def _states(context: dict[str, Any]) -> dict[str, Any]:
    raw = context.get("entity_states") or context.get("states") or {}
    return raw if isinstance(raw, dict) else {}


def _scene_cfg(context: dict[str, Any], scene_key: str) -> dict[str, Any]:
    comfort = context.get("comfort") or {}
    merged = {**DEFAULT_CONFIG["scenes"][scene_key],
              **((comfort.get("scenes") or {}).get(scene_key) or {}),
              **(context.get(scene_key) or {})}
    if "shadow_mode" in comfort and "shadow_mode" not in (
            (comfort.get("scenes") or {}).get(scene_key) or {}):
        merged["shadow_mode"] = comfort["shadow_mode"]
    return merged


def _num(raw: Any) -> float | None:
    if isinstance(raw, dict):
        raw = raw.get("state")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _name(entity_id: str, raw: Any, fallback: str) -> str:
    attrs = (raw or {}).get("attributes") or {} if isinstance(raw, dict) else {}
    return str(attrs.get("friendly_name") or fallback)


def _manual_minutes_ago(context: dict[str, Any], entity_id: str,
                        now: datetime) -> float | None:
    if entity_id in set(context.get("manually_operated")
                        or context.get("manual_entity_ids") or []):
        return 0.0
    stamps = context.get("manual_adjusted_at") or {}
    value = stamps.get(entity_id) if isinstance(stamps, dict) else None
    if isinstance(value, (int, float)):
        return float(value)  # 直接给分钟数
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return max(0.0, (now - value).total_seconds() / 60)
    return None


def _manual_blocked(context, entity_id, now, yield_minutes=30) -> bool:
    ago = _manual_minutes_ago(context, entity_id, now)
    return ago is not None and ago < yield_minutes


def _emergencies(context: dict[str, Any]) -> frozenset[str]:
    kinds = set(context.get("emergencies") or [])
    if context.get("gas_alarm"):
        kinds.add("gas")
    if context.get("smoke_alarm"):
        kinds.add("smoke")
    if not kinds:
        kinds = set(active_emergencies())
    return frozenset(kinds)


def _forbidden_control(entity_id: str) -> bool:
    return any(hint in entity_id for hint in FORBIDDEN_CONTROL_HINTS)


def _turn_on_item(entity_id, kind, raw, fallback, note=""):
    domain = entity_id.split(".", 1)[0]
    return make_item(
        entity_id, kind, _name(entity_id, raw, fallback), domain, "turn_on",
        {}, {"domain": domain, "service": "turn_off",
             "entity_id": entity_id, "data": {}},
        snapshot=snapshot_of(raw), target_state="on", note=note)


def _card(scene_key, now, context, *, items, reasons, unknowns,
          grade="L2b", phrase="", reminders=None, extra=None):
    timeout_default = "skip"  # 场景卡一律需确认，超时不执行
    # 应急禁动过滤：被禁动作整项剔除（如燃气禁开新风/任何电器）
    emergencies = _emergencies(context)
    kept, blocked = [], []
    for item in items:
        reason = emergency_block_reason(item["action"], emergencies) \
            if emergencies else None
        (blocked if reason else kept).append(item)
        if reason:
            reasons.append(f"应急禁动：{reason}")
    if blocked and not kept and items:
        reasons.append("应急期间禁止舒适类电器动作")
    triggered = bool(kept) and not reasons
    card = {
        "scene_key": scene_key, "triggered": triggered,
        "reasons": reasons, "unknowns": unknowns,
        "items": kept if triggered else [],
        "blocked_items": blocked, "reminders": reminders or [],
        "grade": grade, "timeout_default": timeout_default,
        "mode": "ask",
        "auto_execute": False,  # 先问后做；M0 关时绝不直达
        "phrase": phrase if triggered else "",
        "category": "energy" if scene_key == "vacancy_saving" else "environment",
        "member_id": context.get("member_id"),
        "occupied": context.get("occupied"),
    }
    if extra:
        card.update(extra)
    return card


# ---------- ① 空气质量 ----------

def build_air_quality_card(now, context):
    cfg = _scene_cfg(context, "air_quality")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    emergencies = _emergencies(context)
    if emergencies & {"gas", "smoke"}:
        reasons.append("燃气/烟感告警期间禁止开新风")
    co2 = _num(states.get(cfg["co2_entity_id"])) if cfg.get("co2_entity_id") \
        else (context.get("air_quality") or {}).get("co2")
    pm25 = _num(states.get(cfg["pm25_entity_id"])) if cfg.get("pm25_entity_id") \
        else (context.get("air_quality") or {}).get("pm25")
    co2 = float(co2) if co2 is not None else None
    pm25 = float(pm25) if pm25 is not None else None
    if co2 is None and pm25 is None:
        unknowns.append("CO2/PM2.5 必需信号缺失，无法判断空气质量")
        reasons.append("CO2/PM2.5 必需信号缺失")
    poor = (co2 is not None and co2 > float(cfg["co2_threshold"])) or \
        (pm25 is not None and pm25 > float(cfg["pm25_threshold"]))
    if co2 is not None or pm25 is not None:
        if not poor:
            reasons.append("空气质量在阈值内，不打扰")
    if context.get("occupied") is False:
        reasons.append("无人在场不发舒适类")
    fresh_id = cfg.get("fresh_air_entity_id") or ""
    if poor and not reasons:
        if not fresh_id:
            unknowns.append("未配置新风实体")
            reasons.append("未配置新风实体")
        else:
            raw = states.get(fresh_id)
            if raw is None or state_of(raw) in ("unavailable", "unknown"):
                unknowns.append("新风状态未知")
                reasons.append("新风状态未知")
            elif state_of(raw) == "on":
                reasons.append("新风已开，不打扰")
            elif _manual_blocked(context, fresh_id, now):
                reasons.append("手动调整后 30 分钟内不动")
            else:
                items.append(_turn_on_item(
                    fresh_id, "fresh_air", raw, "新风",
                    note=f"CO2={co2} PM2.5={pm25}"))
    return _card("air_quality", now, context, items=items, reasons=reasons,
                 unknowns=unknowns, phrase="空气不太好，要开新风吗？",
                 extra={"co2": co2, "pm25": pm25})


# ---------- ② 温湿度维持（多人冲突仲裁） ----------

def build_climate_comfort_card(now, context):
    cfg = _scene_cfg(context, "climate_comfort")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    temp = _num(states.get(cfg["temperature_entity_id"])) \
        if cfg.get("temperature_entity_id") else context.get("temperature")
    humidity = _num(states.get(cfg["humidity_entity_id"])) \
        if cfg.get("humidity_entity_id") else context.get("humidity")
    temp = float(temp) if temp is not None else None
    humidity = float(humidity) if humidity is not None else None
    if temp is None and humidity is None:
        unknowns.append("温湿度必需信号缺失，无法判断")
        reasons.append("温湿度必需信号缺失")
    occupied = context.get("occupied")
    if occupied is None and cfg.get("presence_entity_id"):
        raw_p = states.get(cfg["presence_entity_id"])
        occupied = state_of(raw_p) == "on" if raw_p is not None else None
    if occupied is not True:
        reasons.append("在场未确认，温湿度维持不触发" if occupied is None
                       else "无人在场不发舒适类")
    # 多人冲突仲裁结果由 service 经 resolve_preference 注入
    resolved = context.get("resolved_preference") or {}
    target = resolved.get("value", cfg.get("target_temperature"))
    try:
        target = float(target) if target is not None else None
    except (TypeError, ValueError):
        target = None
    climate_id = cfg.get("climate_entity_id") or ""
    if temp is not None and target is not None and climate_id \
            and abs(temp - target) > 0.5 and not reasons:
        raw = states.get(climate_id)
        if raw is None or state_of(raw) in ("unavailable", "unknown"):
            unknowns.append("空调状态未知")
        elif _manual_blocked(context, climate_id, now):
            reasons.append("手动调整后 30 分钟不动")
        else:
            attrs = (raw.get("attributes") or {}) if isinstance(raw, dict) else {}
            current_set = attrs.get("temperature")
            if current_set is not None and abs(float(current_set) - target) <= 0.1 \
                    and state_of(raw) != "off":
                pass  # 已是目标值不展示
            else:
                snapshot = snapshot_of(raw)
                reverse = ({"domain": "climate", "service": "set_temperature",
                            "entity_id": climate_id,
                            "data": {"temperature": float(current_set)}}
                           if current_set is not None and state_of(raw) != "off"
                           else {"domain": "climate", "service": "turn_off",
                                 "entity_id": climate_id, "data": {}})
                items.append(make_item(
                    climate_id, "climate", _name(climate_id, raw, "空调"),
                    "climate", "set_temperature", {"temperature": target},
                    reverse, snapshot=snapshot,
                    note=f"微调到 {target:g}℃（{resolved.get('source_layer', 'config')}）"))
    if humidity is not None and not reasons:
        if humidity > float(cfg["humidity_high"]) and cfg.get("dehumidifier_entity_id"):
            entity_id = cfg["dehumidifier_entity_id"]
            raw = states.get(entity_id)
            if raw is not None and state_of(raw) == "off" \
                    and not _manual_blocked(context, entity_id, now):
                items.append(_turn_on_item(entity_id, "dehumidifier", raw, "除湿机",
                                           note=f"湿度 {humidity:g}% 偏高"))
        elif humidity < float(cfg["humidity_low"]) and cfg.get("humidifier_entity_id"):
            entity_id = cfg["humidifier_entity_id"]
            raw = states.get(entity_id)
            if raw is not None and state_of(raw) == "off" \
                    and not _manual_blocked(context, entity_id, now):
                items.append(_turn_on_item(entity_id, "humidifier", raw, "加湿器",
                                           note=f"湿度 {humidity:g}% 偏低"))
    if not items and not reasons:
        reasons.append("温湿度在舒适区，不打扰")
    return _card("climate_comfort", now, context, items=items, reasons=reasons,
                 unknowns=unknowns, phrase="温湿度有点偏，要微调吗？",
                 extra={"temperature": temp, "humidity": humidity,
                        "target_temperature": target, "occupied": occupied,
                        "preference_arbitration": resolved or None})


# ---------- ③ 洗澡排风 ----------

def build_shower_card(now, context):
    cfg = _scene_cfg(context, "shower")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    current = _num(states.get(cfg["humidity_entity_id"])) \
        if cfg.get("humidity_entity_id") else context.get("bathroom_humidity")
    previous = context.get("previous_humidity", cfg.get("baseline_humidity"))
    current = float(current) if current is not None else None
    previous = float(previous) if previous is not None else None
    if current is None:
        unknowns.append("卫生间湿度信号缺失，无法判断")
        reasons.append("卫生间湿度必需信号缺失")
    elif previous is None:
        unknowns.append("无湿度基线，无法判断是否突升")
        reasons.append("无湿度基线，无法判断突升")
    elif current - previous < float(cfg["humidity_rise_threshold"]):
        reasons.append("卫生间湿度未突升")
    exhaust_id = cfg.get("exhaust_entity_id") or ""
    if exhaust_id and _forbidden_control(exhaust_id):
        reasons.append("不控制热水器")
        exhaust_id = ""
    if not reasons:
        if not exhaust_id:
            reasons.append("未配置排风实体")
        else:
            raw = states.get(exhaust_id)
            if raw is None or state_of(raw) in ("unavailable", "unknown"):
                unknowns.append("排风状态未知")
                reasons.append("排风状态未知")
            elif state_of(raw) == "on":
                reasons.append("排风已开，不打扰")
            else:
                items.append(_turn_on_item(
                    exhaust_id, "exhaust", raw, "排风",
                    note=f"湿度 {previous:g}%→{current:g}%"))
    return _card("shower", now, context, items=items, reasons=reasons,
                 unknowns=unknowns, phrase="卫生间湿度升得快，要开排风吗？",
                 extra={"humidity": current, "previous_humidity": previous})


# ---------- ④ 做饭 ----------

def build_cooking_card(now, context):
    cfg = _scene_cfg(context, "cooking")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    if "gas" in _emergencies(context):
        reasons.append("燃气告警期间禁止任何电器动作")
    hood_on = False
    if cfg.get("range_hood_entity_id"):
        raw_hood = states.get(cfg["range_hood_entity_id"])
        hood_on = state_of(raw_hood) not in ("off", "unavailable", "unknown", "")
    power = _num(states.get(cfg["kitchen_power_entity_id"])) \
        if cfg.get("kitchen_power_entity_id") else context.get("kitchen_power_w")
    power = float(power) if power is not None else None
    cooking = hood_on or (power is not None
                          and power > float(cfg["power_threshold_w"]))
    if not cfg.get("range_hood_entity_id") and power is None:
        unknowns.append("烟机/厨房功率必需信号缺失，无法判断")
        reasons.append("烟机/厨房功率必需信号缺失")
    elif not cooking:
        reasons.append("未检测到做饭")
    exhaust_id = cfg.get("exhaust_entity_id") or ""
    if exhaust_id and _forbidden_control(exhaust_id):
        reasons.append("不控制灶具")
        exhaust_id = ""
    if cooking and not reasons:
        if not exhaust_id:
            reasons.append("未配置排风实体")
        else:
            raw = states.get(exhaust_id)
            if raw is None or state_of(raw) in ("unavailable", "unknown"):
                unknowns.append("排风状态未知")
                reasons.append("排风状态未知")
            elif state_of(raw) == "on":
                reasons.append("排风已开，不打扰")
            else:
                items.append(_turn_on_item(exhaust_id, "exhaust", raw, "厨房排风",
                                           note="做饭排风"))
    return _card("cooking", now, context, items=items, reasons=reasons,
                 unknowns=unknowns, phrase="在做饭，要开排风吗？",
                 extra={"range_hood_on": hood_on, "kitchen_power_w": power})


# ---------- ⑤ 观影 ----------

def _light_dim_item(entry, states, context, now):
    if isinstance(entry, str):
        entry = {"entity_id": entry}
    entity_id = entry.get("entity_id", "")
    if not entity_id or _manual_blocked(context, entity_id, now):
        return None
    raw = states.get(entity_id)
    if raw is None or state_of(raw) in ("unavailable", "unknown"):
        return None
    brightness = int(entry.get("brightness_pct", 10))
    attrs = (raw.get("attributes") or {}) if isinstance(raw, dict) else {}
    if state_of(raw) == "on" and attrs.get("brightness") is not None and \
            abs(round(float(attrs["brightness"]) / 255 * 100) - brightness) <= 5:
        return None
    snapshot = snapshot_of(raw)
    if state_of(raw) == "off":
        reverse = {"domain": "light", "service": "turn_off",
                   "entity_id": entity_id, "data": {}}
    else:
        pct = round(float(attrs.get("brightness", 255)) / 255 * 100)
        reverse = {"domain": "light", "service": "turn_on",
                   "entity_id": entity_id, "data": {"brightness_pct": pct}}
    return make_item(entity_id, "light", _name(entity_id, raw, "灯"),
                     "light", "turn_on", {"brightness_pct": brightness},
                     reverse, snapshot=snapshot, target_state="on",
                     note=f"观影调暗到 {brightness}%")


def _curtain_item(entry, states, context, now, default_position=0):
    if isinstance(entry, str):
        entry = {"entity_id": entry}
    entity_id = entry.get("entity_id", "")
    if not entity_id or _manual_blocked(context, entity_id, now):
        return None
    raw = states.get(entity_id)
    if raw is None or state_of(raw) in ("unavailable", "unknown"):
        return None
    position = int(entry.get("position", default_position))
    attrs = (raw.get("attributes") or {}) if isinstance(raw, dict) else {}
    current_pos = attrs.get("current_position")
    if current_pos is not None and abs(float(current_pos) - position) <= 5:
        return None
    reverse = ({"domain": "cover", "service": "set_cover_position",
                "entity_id": entity_id,
                "data": {"position": int(float(current_pos))}}
               if current_pos is not None else
               {"domain": "cover", "service": "open_cover",
                "entity_id": entity_id, "data": {}})
    return make_item(entity_id, "curtain", _name(entity_id, raw, "窗帘"),
                     "cover", "set_cover_position", {"position": position},
                     reverse, snapshot=snapshot_of(raw),
                     note=f"窗帘到 {position}%")


def build_movie_card(now, context):
    cfg = _scene_cfg(context, "movie")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    media_id = cfg.get("media_entity_id") or ""
    raw_media = states.get(media_id) if media_id else None
    play_state = context.get("playback_state") or (
        state_of(raw_media) if raw_media is not None else None)
    if not media_id and not play_state:
        unknowns.append("播放状态必需信号缺失，无法判断")
        reasons.append("播放状态必需信号缺失")
    if context.get("other_activity"):
        reasons.append("房间内他人活动，不做观影调整")
    if play_state == "playing" and not reasons:
        for entry in cfg.get("light_entities") or []:
            item = _light_dim_item(entry, states, context, now)
            if item:
                items.append(item)
        for entry in cfg.get("curtain_entities") or []:
            item = _curtain_item(entry, states, context, now, 0)
            if item:
                items.append(item)
        if not items:
            reasons.append("灯光窗帘已是观影状态，不打扰")
        phrase = "开始观影，要调暗灯光、拉上窗帘吗？"
    elif play_state == "paused" and not reasons:
        # 暂停恢复：按观影前快照恢复（无快照不猜）
        snapshots = context.get("movie_snapshot") or {}
        if not snapshots:
            reasons.append("无观影前快照，暂停不自动恢复")
        for entity_id, snap in snapshots.items():
            raw = states.get(entity_id)
            if raw is None or _manual_blocked(context, entity_id, now):
                continue
            domain = entity_id.split(".", 1)[0]
            snap_state = (snap or {}).get("state")
            attrs = (snap or {}).get("attributes") or {}
            if domain == "light":
                if snap_state == "off":
                    service, data = "turn_off", {}
                else:
                    service = "turn_on"
                    data = {}
                    if attrs.get("brightness") is not None:
                        data["brightness_pct"] = round(
                            float(attrs["brightness"]) / 255 * 100)
                reverse = {"domain": "light", "service": "turn_on",
                           "entity_id": entity_id, "data": {"brightness_pct": 10}}
                items.append(make_item(
                    entity_id, "light", _name(entity_id, raw, "灯"),
                    "light", service, data, reverse,
                    snapshot=snapshot_of(raw),
                    target_state="off" if service == "turn_off" else "on",
                    note="暂停恢复灯光"))
            elif domain == "cover" and attrs.get("current_position") is not None:
                pos = int(float(attrs["current_position"]))
                items.append(make_item(
                    entity_id, "curtain", _name(entity_id, raw, "窗帘"),
                    "cover", "set_cover_position", {"position": pos},
                    {"domain": "cover", "service": "set_cover_position",
                     "entity_id": entity_id, "data": {"position": 0}},
                    snapshot=snapshot_of(raw), note="暂停恢复窗帘"))
        if snapshots and not items and not reasons:
            reasons.append("暂停恢复项已手动操作或状态未知，让位")
        phrase = "暂停了，要恢复灯光窗帘吗？"
    else:
        if play_state not in ("playing", "paused") and not reasons:
            reasons.append("未在播放")
        phrase = ""
    return _card("movie", now, context, items=items, reasons=reasons,
                 unknowns=unknowns, phrase=phrase,
                 extra={"playback_state": play_state})


# ---------- ⑥ 无人节能（调节/关机拆分） ----------

def build_vacancy_saving_card(now, context):
    cfg = _scene_cfg(context, "vacancy_saving")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    presence_id = cfg.get("presence_entity_id") or ""
    raw_presence = states.get(presence_id) if presence_id else None
    occupied = context.get("occupied")
    if occupied is None and raw_presence is not None:
        occupied = state_of(raw_presence) == "on" \
            if state_of(raw_presence) not in ("unavailable", "unknown") else None
    vacant = context.get("vacant_minutes")
    if vacant is None and raw_presence is not None and occupied is False:
        changed = raw_presence.get("last_changed") \
            if isinstance(raw_presence, dict) else None
        if isinstance(changed, str):
            try:
                parsed = datetime.fromisoformat(changed.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
                vacant = (now - parsed).total_seconds() / 60
            except ValueError:
                vacant = None
    if not presence_id and occupied is None:
        unknowns.append("房间级存在必需信号缺失，无法判断")
        reasons.append("房间级存在必需信号缺失")
    elif occupied is None:
        unknowns.append("存在传感器离线，无法判断是否无人")
        reasons.append("存在状态未知")
    elif occupied:
        reasons.append("房间有人，不节能")
    elif vacant is None or float(vacant) < float(cfg["vacant_minutes_threshold"]):
        reasons.append("无人时长未达阈值")
    adjust_ids, shutdown_ids = [], []
    if not reasons:
        for entry in cfg.get("adjust_entities") or []:
            if isinstance(entry, str):
                entry = {"entity_id": entry}
            entity_id = entry.get("entity_id", "")
            raw = states.get(entity_id)
            if not entity_id or raw is None or state_of(raw) in (
                    "unavailable", "unknown", "off"):
                continue
            if _manual_blocked(context, entity_id, now):
                continue
            domain = entity_id.split(".", 1)[0]
            if domain == "climate" and entry.get("temperature") is not None:
                attrs = (raw.get("attributes") or {}) if isinstance(raw, dict) else {}
                current_set = attrs.get("temperature")
                reverse = ({"domain": "climate", "service": "set_temperature",
                            "entity_id": entity_id,
                            "data": {"temperature": float(current_set)}}
                           if current_set is not None else None)
                item = make_item(
                    entity_id, "climate_adjust", _name(entity_id, raw, "空调"),
                    "climate", "set_temperature",
                    {"temperature": float(entry["temperature"])}, reverse,
                    snapshot=snapshot_of(raw), note="无人调节（可自动语义）")
            elif domain == "light" and entry.get("brightness_pct") is not None:
                item = _light_dim_item(
                    {"entity_id": entity_id,
                     "brightness_pct": entry["brightness_pct"]},
                    states, context, now)
                if item is None:
                    continue
                item["kind"] = "light_adjust"
                item["action"]["item_kind"] = "light_adjust"
            else:
                continue
            item["grade"] = "L2b"  # 调节需确认
            item["action"]["grade"] = "L2b"
            items.append(item)
            adjust_ids.append(entity_id)
        for entry in cfg.get("shutdown_entities") or []:
            entity_id = entry.get("entity_id", "") if isinstance(entry, dict) else entry
            if not entity_id or _forbidden_control(entity_id):
                continue  # 热水器/冰箱类禁止自动断电类关机项不进卡
            raw = states.get(entity_id)
            if raw is None or state_of(raw) in ("unavailable", "unknown", "off"):
                continue
            domain = entity_id.split(".", 1)[0]
            from app.agent.scene_card import reverse_for_turn_off
            snapshot = snapshot_of(raw)
            item = make_item(
                entity_id, "shutdown", _name(entity_id, raw, entity_id),
                domain, "turn_off", {},
                reverse_for_turn_off(entity_id, snapshot),
                snapshot=snapshot, target_state="off",
                default_checked=False,  # 关机须确认：默认不勾，逐项明确勾选才关
                note="关机须确认")
            item["grade"] = "L2b"
            item["action"]["grade"] = "L2b"
            items.append(item)
            shutdown_ids.append(entity_id)
        if not items:
            reasons.append("没有可节能项，不打扰")
    grade = "L2b"  # 调节与关机统一需确认
    return _card("vacancy_saving", now, context, items=items, reasons=reasons,
                 unknowns=unknowns, grade=grade,
                 phrase="房间没人了，要节能调节吗？关机项需逐项确认。",
                 extra={"occupied": occupied, "vacant_minutes": vacant,
                        "adjust_item_ids": adjust_ids,
                        "shutdown_item_ids": shutdown_ids})


# ---------- ⑦ 光照与日照 ----------

def build_lighting_sunlight_card(now, context):
    cfg = _scene_cfg(context, "lighting_sunlight")
    states = _states(context)
    reasons, unknowns, items = [], [], []
    lux = _num(states.get(cfg["illuminance_entity_id"])) \
        if cfg.get("illuminance_entity_id") else context.get("illuminance_lux")
    lux = float(lux) if lux is not None else None
    sun_raw = states.get(cfg.get("sun_entity_id") or "sun.sun")
    sun_state = context.get("sun_state") or (
        state_of(sun_raw) if sun_raw is not None else None)
    if lux is None and sun_state not in ("above_horizon", "below_horizon"):
        unknowns.append("照度/日出日落必需信号缺失，无法判断")
        reasons.append("照度/日出日落必需信号缺失")
    if context.get("occupied") is False:
        reasons.append("无人在场不发舒适类")
    dark = (lux is not None and lux < float(cfg["low_lux"])) or \
        (lux is None and sun_state == "below_horizon")
    glare = lux is not None and lux > float(cfg["high_lux"]) \
        and sun_state == "above_horizon"
    if not reasons:
        if dark:
            for entry in cfg.get("light_entities") or []:
                if isinstance(entry, str):
                    entry = {"entity_id": entry, "brightness_pct": 60}
                item = _light_dim_item(entry, states, context, now)
                if item:
                    item["note"] = "照度不足补光"
                    items.append(item)
            for entry in cfg.get("curtain_entities") or []:
                # 天黑拉窗帘（手动后让位在 _curtain_item 内）
                item = _curtain_item(entry, states, context, now, 0)
                if item:
                    items.append(item)
        elif glare:
            for entry in cfg.get("curtain_entities") or []:
                entry = {"entity_id": entry, "position": 30} \
                    if isinstance(entry, str) else {
                        **entry, "position": entry.get("glare_position", 30)}
                item = _curtain_item(entry, states, context, now, 30)
                if item:
                    item["note"] = "日照过强调窗帘"
                    items.append(item)
        if not items:
            reasons.append("光照合适或已手动操作让位，不打扰")
    return _card("lighting_sunlight", now, context, items=items,
                 reasons=reasons, unknowns=unknowns,
                 phrase="光线不太合适，要补光/调窗帘吗？",
                 extra={"illuminance_lux": lux, "sun_state": sun_state})


BUILDERS = {
    "air_quality": build_air_quality_card,
    "climate_comfort": build_climate_comfort_card,
    "shower": build_shower_card,
    "cooking": build_cooking_card,
    "movie": build_movie_card,
    "vacancy_saving": build_vacancy_saving_card,
    "lighting_sunlight": build_lighting_sunlight_card,
}


def build_comfort_card(scene_key: str, now: datetime,
                       context: dict[str, Any]) -> dict[str, Any]:
    if scene_key not in BUILDERS:
        raise ValueError(f"未知 M4 场景: {scene_key}")
    return BUILDERS[scene_key](now, context)


def comfort_configured(comfort_cfg: dict[str, Any] | None) -> set[str]:
    """已配置实体的 M4 场景（接管通用场景的判定）。"""
    scenes = (comfort_cfg or {}).get("scenes") or {}
    configured = set()
    entity_keys = ("fresh_air_entity_id", "climate_entity_id",
                   "exhaust_entity_id", "media_entity_id",
                   "presence_entity_id", "illuminance_entity_id",
                   "light_entities", "curtain_entities",
                   "adjust_entities", "shutdown_entities")
    for key in SCENE_KEYS:
        cfg = scenes.get(key) or {}
        if cfg.get("enabled", True) and any(cfg.get(k) for k in entity_keys):
            configured.add(key)
    return configured


class ComfortService:
    """M4 服务层：影子记录 / 抑制仲裁 / 先问提案 / 逐项确认撤销。"""

    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession],
                 config=None, proposal_service=None, adapter=None,
                 guard=None) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._adapter = adapter or getattr(proposal_service, "_adapter", None)
        self._guard = guard or getattr(proposal_service, "_guard", None)

    def _settings(self, context: dict[str, Any]) -> dict[str, Any]:
        comfort: dict[str, Any] = {}
        if self._config is not None:
            try:
                settings = self._config.global_settings() or {}
            except Exception:  # noqa: BLE001
                settings = {}
            comfort.update(settings.get("comfort") or {})
            context.setdefault("m0", settings.get("m0") or {})
            context.setdefault("guest_mode", bool(settings.get("visitor_mode")))
        # context 覆盖：scenes 深合并一层
        override = context.get("comfort") or {}
        scenes = {**(comfort.get("scenes") or {}),
                  **(override.get("scenes") or {})}
        comfort = {**comfort, **override, "scenes": scenes}
        return comfort

    async def _resolve_climate_preference(self, context, cfg):
        """多人冲突仲裁：个人 > 空间 > 家庭（resolve_preference）。

        在场成员逐个解析，首个个人层胜出；无个人层时空间层、再家庭层。
        冲突值全部记录在 arbitration 明细里可审计。
        """
        if context.get("resolved_preference"):
            return context["resolved_preference"]
        present = context.get("present_member_ids") or (
            [context["member_id"]] if context.get("member_id") else [])
        space_id = cfg.get("space_id") or context.get("space_id")
        key = "comfort.target_temperature"
        attempts = []
        async with self._session_factory() as session:
            for member_id in present:
                resolved = await resolve_preference(
                    session, member_id=member_id, space_id=space_id,
                    key=key, default=None)
                attempts.append({"member_id": member_id, **resolved})
                if resolved["source_layer"] in ("manual", "member"):
                    return {**resolved, "attempts": attempts,
                            "rule": "个人>空间>家庭"}
            resolved = await resolve_preference(
                session, member_id=None, space_id=space_id, key=key,
                default=cfg.get("target_temperature"))
        return {**resolved, "attempts": attempts, "rule": "个人>空间>家庭"}

    async def _reject_stats(self, scene_keys, member_id):
        """逐场景连续拒绝数/最近拒绝时间（提案表，source 含场景键）。"""
        from app.db.models import Proposal

        stats = {}
        try:
            async with self._session_factory() as session:
                for key in scene_keys:
                    rows = (await session.scalars(
                        select(Proposal)
                        .where(Proposal.dedupe_key.like(f"%{key}%"))
                        .order_by(Proposal.id.desc()).limit(10))).all()
                    consecutive = 0
                    last_rejected = None
                    for row in rows:
                        if row.status == "rejected":
                            consecutive += 1
                            if last_rejected is None:
                                last_rejected = row.updated_at
                        else:
                            break
                    stats[key] = {"consecutive_rejects": consecutive,
                                  "last_rejected_at": last_rejected}
        except Exception:  # noqa: BLE001 - 统计失败按无拒绝处理并记录
            logger.exception("comfort.reject_stats_failed")
        return stats

    async def evaluate(self, scene_key: str, now: datetime | None = None,
                       context: dict[str, Any] | None = None) -> dict[str, Any]:
        results = await self.evaluate_all(now, context, scene_keys=[scene_key])
        return results[scene_key]

    async def evaluate_all(
        self, now: datetime | None = None,
        context: dict[str, Any] | None = None,
        scene_keys: list[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        context = dict(context or {})
        comfort = self._settings(context)
        context["comfort"] = comfort
        keys = scene_keys or [k for k in SCENE_KEYS
                              if k in comfort_configured(comfort)]
        cards: dict[str, dict[str, Any]] = {}
        for key in keys:
            cfg = _scene_cfg(context, key)
            scene_ctx = dict(context)
            if key == "climate_comfort":
                scene_ctx["resolved_preference"] = \
                    await self._resolve_climate_preference(context, cfg)
            card = build_comfort_card(key, now, scene_ctx)
            card["shadow_mode"] = bool(cfg.get("shadow_mode", True)) \
                and bool(comfort.get("shadow_mode", True))
            card["enabled"] = bool(cfg.get("enabled", True)) \
                and bool(comfort.get("enabled", True))
            cards[key] = card

        # 6.10 全局抑制仲裁（非影子才消费配额；影子只记录仲裁结果）
        suppression_cfg = {**DEFAULT_SUPPRESSION,
                           **(comfort.get("suppression") or {})}
        member_id = context.get("member_id")
        async with self._session_factory() as session:
            today_count = await daily_reminder_count(
                session, member_id, now=now)
        # 仲裁输入真实组装：拒绝历史查提案表，在场查 presence，过期取卡片
        reject_stats = await self._reject_stats(list(cards), member_id)
        presence = context.get("presence") or {}
        occupied = context.get("occupied")
        if occupied is None and presence:
            occupied = any(
                str(v).lower() in ("home", "on", "true")
                for v in (presence.values() if isinstance(presence, dict)
                          else []))
        candidates = [{
            "id": key, "scene_key": key, "kind": key,
            "category": card["category"], "member_id": member_id,
            "grade": card["grade"],
            "comfort": card["category"] == "environment",
            "occupied": occupied,
            "consecutive_rejects": reject_stats.get(key, {}).get(
                "consecutive_rejects", 0),
            "last_rejected_at": reject_stats.get(key, {}).get(
                "last_rejected_at"),
            "expires_at": card.get("expires_at") or context.get("expires_at"),
        } for key, card in cards.items()
            if card["triggered"] and card["enabled"]]
        arbitration = arbitrate_candidates(
            candidates, now=now, config=suppression_cfg,
            daily_counts={member_id: today_count},
            guest_mode=bool(context.get("guest_mode")
                            or context.get("visitor_mode")))
        decisions = {}
        for bucket in ("allowed", "deferred", "suppressed"):
            for entry in arbitration[bucket]:
                decisions[entry["scene_key"]] = entry

        for key, card in cards.items():
            decision = decisions.get(key)
            card["arbitration"] = decision
            if decision and decision.get("adjusted_grade"):
                card["grade"] = decision["adjusted_grade"]
                card["grade"] = normalize_grade(card["grade"])
                card["timeout_default"] = "skip"
                card["mode"] = "ask"
            card["executed"] = False
            card["proposal_id"] = None
            if not card["enabled"]:
                card["mode"] = "disabled"
                continue
            if not card["triggered"]:
                card["mode"] = "shadow" if card["shadow_mode"] else "waiting"
                continue
            target = f"{key}:{now.date().isoformat()}:" + ",".join(
                sorted(i["item_id"] for i in card["items"]))
            if card["shadow_mode"]:
                card["mode"] = "shadow"
                async with self._session_factory() as session:
                    recent = await session.scalar(
                        select(AuditLog.id).where(
                            AuditLog.action == f"{key}.shadow_plan",
                            AuditLog.target == target,
                            AuditLog.created_at >= dedupe_cutoff_utc(now, timedelta(minutes=30)),
                        ).limit(1))
                    if recent is not None:
                        card["already_recorded"] = True
                    else:
                        await audit_shadow_plan(
                            session, scene_key=key, target=target, card=card,
                            member_id=member_id)
                continue
            if decision is None or decision["decision"] != "allowed":
                card["mode"] = decision["decision"] if decision else "suppressed"
                async with self._session_factory() as session:
                    add_audit(session, member_id=member_id,
                              action=f"{key}.suppressed", target=target,
                              detail={"decision": decision})
                    await session.commit()
                continue
            if self._proposals is None:
                card["mode"] = "ask"
                card["reasons"] = ["提案服务未接线，只生成卡片"]
                continue
            async with self._session_factory() as session:
                recent = await session.scalar(
                    select(AuditLog.id).where(
                        AuditLog.action == f"{key}.triggered",
                        AuditLog.target == target,
                        AuditLog.created_at >= dedupe_cutoff_utc(now, timedelta(minutes=30)),
                    ).limit(1))
            if recent is not None:
                card["mode"] = "ask"
                card["already_recorded"] = True
                continue
            actions = [i["action"] for i in card["items"]]
            created, status = await self._proposals.create(
                entity_id=actions[0]["entity_id"], event_type=f"scene:{key}",
                actions=actions, thought=f"M4 舒适场景 {key}（确定性规则）",
                suggestion=card["phrase"], risk_level="low",
                risk_source="code",
                trace_id=f"{key}:{now:%Y%m%d%H%M}",
                member_id=member_id, source=key,
                grade=card["grade"],
                timeout_default=card["timeout_default"],
                auto_execute=False,  # 先问后做；超时不执行
                expire_seconds=180 if key == "movie" else 900,
                context={"trigger": {"scene": key,
                                     "arbitration": decision},
                         "device_states": {
                             i["entity_id"]: {"state": i["snapshot_state"]}
                             for i in card["items"]},
                         "presence": {"occupied": context.get("occupied")},
                         "model": "rule", "prompt_version": "",
                         "threshold_version": THRESHOLD_VERSION})
            card["proposal_id"] = created["id"] if created else None
            card["proposal_status"] = status
            card["mode"] = "ask" if card["mode"] == "ask" else card["mode"]
            async with self._session_factory() as session:
                add_audit(session, member_id=member_id,
                          action=f"{key}.triggered", target=target,
                          detail={"proposal_id": card["proposal_id"],
                                  "grade": card["grade"],
                                  "items": [i["item_id"]
                                            for i in card["items"]]})
                if member_id is not None and card["proposal_id"]:
                    # 主动提醒计数（不含安全）：中位数与每日上限的数据源
                    add_audit(session, member_id=member_id,
                              action="proactive.reminder_sent", target=target,
                              detail={"kind": key, "category": card["category"],
                                      "safety": False,
                                      "proposal_id": card["proposal_id"]})
                await session.commit()
        return cards

    async def confirm_card(self, proposal_id: int, member, *,
                           scene_key: str | None = None, **kwargs):
        if scene_key is None:
            from app.db.models import Proposal
            async with self._session_factory() as session:
                proposal = await session.get(Proposal, proposal_id)
            scene_key = proposal.source if proposal else "comfort"
        return await confirm_scene_card(
            self._session_factory, proposal_id, member, scene_key=scene_key,
            adapter=self._adapter, guard=self._guard,
            proposal_service=self._proposals, **kwargs)

    async def undo_item(self, proposal_id: int, item_id: str, member, *,
                        scene_key: str | None = None, **kwargs):
        if scene_key is None:
            from app.db.models import Proposal
            async with self._session_factory() as session:
                proposal = await session.get(Proposal, proposal_id)
            scene_key = proposal.source if proposal else "comfort"
        return await undo_scene_item(
            self._session_factory, proposal_id, item_id, member,
            scene_key=scene_key, adapter=self._adapter, guard=self._guard,
            proposal_service=self._proposals, **kwargs)
