"""V1.8 二期：主动调节触发评估与计划分流。

输入是上下文快照（在场/离家/时段/传感器信号由调用方传入，不直接读 HA），
判定哪些场景触发，生成计划后按 grade 分流：
L1 进待自动执行、L2b 生成提案、L3 只提醒记录（审计）。
同场景同空间冷却期内不重复触发（以审计记录为据）。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adjustment import SCENES, build_adjustment_plan
from app.agent.grading import THRESHOLD_VERSION
from app.core.timeutil import dedupe_cutoff_utc, local_to_utc_naive
from app.db.models import AuditLog, Space

logger = structlog.get_logger(__name__)

DEFAULT_COOLDOWN_SECONDS = 1800
# 维度 -> (domain, service 模板)；entity 由空间 entity_prefix 推导，可被 context.entity_map 覆盖
_DIMENSION_ACTION = {
    "light": ("light", "turn_on", "{prefix}"),
    "climate_temp": ("climate", "set_temperature", "{prefix}_ac"),
    "climate_mode": ("climate", "set_hvac_mode", "{prefix}_ac"),
    "curtain": ("cover", "set_cover_position", "{prefix}_curtain"),
    "fresh_air": ("fan", "turn_on", "{prefix}_fresh_air"),
    "humidity": ("humidifier", "turn_on", "{prefix}_humidifier"),
    "media": ("media_player", "turn_on", "{prefix}_tv"),
}


def _parse_hhmm(value: str, default: time) -> time:
    try:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return default


def _in_window(now: datetime, start: time, minutes: int) -> bool:
    begin = now.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    return begin <= now < begin + timedelta(minutes=minutes)


def detect_triggered_scenes(now: datetime, context: dict[str, Any]) -> list[tuple[str, int | None]]:
    """纯判定：返回 [(scene_key, space_id|None)]。space_id=None 表示全屋/默认空间。"""
    triggered: list[tuple[str, int | None]] = []
    spaces: dict[Any, dict[str, Any]] = context.get("spaces") or {}
    # M2 回家迎接接管（已配置实体）时，通用 arrive_home 不重复触发
    if context.get("arrived_member_ids") and not context.get("homecoming_takeover"):
        for space_id in context.get("arrive_space_ids") or [None]:
            triggered.append(("arrive_home", space_id))
    # F9：两阶段离家节能接管时，通用 leave_home 场景不再重复触发
    if context.get("all_away") and not context.get("leave_home_two_stage"):
        for space_id in context.get("leave_space_ids") or [None]:
            triggered.append(("leave_home", space_id))
    bedtime = _parse_hhmm(str(context.get("bedtime", "22:30")), time(22, 30))
    wake = _parse_hhmm(str(context.get("wake_time", "07:00")), time(7, 0))
    if context.get("any_home", True):
        if _in_window(now, bedtime, 15):
            triggered.append(("bedtime", context.get("bedroom_space_id")))
        # M3 起床预备接管（已配置实体）时，通用 wake_up 不重复触发
        if _in_window(now, wake, 15) and not context.get("wake_up_takeover"):
            triggered.append(("wake_up", context.get("bedroom_space_id")))
    for raw_id, info in spaces.items():
        vacant = info.get("vacant_minutes")
        if vacant is not None and vacant >= 30 and not info.get("occupied", False) \
                and "vacancy_saving" not in (context.get("comfort_takeover") or set()):
            triggered.append(("vacancy_saving", int(raw_id)))
    # 其余场景留接口：调用方以 scene_signals 传入已判定的信号
    for scene_key, signal in (context.get("scene_signals") or {}).items():
        # M3 起夜微光接管时，通用 night_path 不重复触发
        if scene_key == "night_path" and context.get("night_light_takeover"):
            continue
        # M4 舒适场景接管（已配置实体）时，通用同名场景不重复触发
        from app.agent.comfort import TAKEOVER_MAP
        takeover = context.get("comfort_takeover") or set()
        if TAKEOVER_MAP.get(scene_key) in takeover:
            continue
        if scene_key in SCENES and signal:
            space_id = signal.get("space_id") if isinstance(signal, dict) else None
            triggered.append((scene_key, space_id))
    # 去重保序
    seen: set[tuple[str, int | None]] = set()
    unique = []
    for item in triggered:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def plan_action_to_ha(
    action: dict[str, Any], space: Space | None, context: dict[str, Any]
) -> dict[str, Any] | None:
    """计划条目转 HA 动作；实体解析不出返回 None（降为只记录，不编造实体）。"""
    dimension = action["dimension"]
    spec = _DIMENSION_ACTION.get(dimension)
    if spec is None:
        return None
    domain, service, template = spec
    entity_map = context.get("entity_map") or {}
    entity_id = entity_map.get(f"{space.id if space else ''}:{dimension}") or entity_map.get(dimension)
    if not entity_id:
        prefix = (space.entity_prefix if space else "") or ""
        if not prefix:
            return None
        entity_id = f"{domain}.{template.format(prefix=prefix)}"
    value = action.get("target_value")
    data: dict[str, Any] = {}
    if dimension == "climate_temp":
        try:
            data["temperature"] = float(value)
        except (TypeError, ValueError):
            return None
    elif dimension == "climate_mode":
        data["hvac_mode"] = str(value)
    elif dimension == "curtain":
        try:
            data["position"] = int(float(value))
        except (TypeError, ValueError):
            return None
    elif str(value).lower() in ("off", "0", "false"):
        service = "turn_off"
    return {"domain": domain, "service": service, "entity_id": entity_id, "data": data}


async def _in_cooldown(
    session: AsyncSession, scene_key: str, space_id: int | None,
    now: datetime, cooldown_seconds: int,
) -> bool:
    target = f"adjustment:{scene_key}:{space_id}"
    cutoff = dedupe_cutoff_utc(now, timedelta(seconds=cooldown_seconds))
    row = await session.scalar(
        select(AuditLog.id).where(
            AuditLog.action == "adjustment.triggered",
            AuditLog.target == target,
            AuditLog.created_at >= cutoff,
        ).limit(1)
    )
    return row is not None


async def evaluate_adjustment_triggers(
    session: AsyncSession,
    now: datetime | None = None,
    context: dict[str, Any] | None = None,
    *,
    proposal_service=None,
) -> dict[str, Any]:
    """触发评估 + 计划分流。proposal_service 为空时只返回分流结果不落提案。"""
    context = context or {}
    # now 为本地 naive（作息墙钟）；审计 created_at 写 UTC naive
    current = now or datetime.now().replace(tzinfo=None)
    if current.tzinfo is not None:
        current = current.astimezone().replace(tzinfo=None)
    cooldown = int(context.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))
    member_id = context.get("member_id")
    result: dict[str, Any] = {
        "triggered": [], "cooldown_skipped": [],
        "auto_execute": [], "proposals": [], "reminders": [],
    }
    for scene_key, space_id in detect_triggered_scenes(current, context):
        if space_id is None:
            space_id = context.get("default_space_id")
        if space_id is None:
            result["reminders"].append(
                {"scene_key": scene_key, "space_id": None, "reason": "未配置空间，只记录"})
            continue
        if await _in_cooldown(session, scene_key, space_id, current, cooldown):
            result["cooldown_skipped"].append({"scene_key": scene_key, "space_id": space_id})
            continue
        plan = await build_adjustment_plan(session, scene_key, space_id, context)
        space = await session.get(Space, space_id)
        session.add(AuditLog(member_id=member_id, action="adjustment.triggered",
                             target=f"adjustment:{scene_key}:{space_id}",
                             detail_json='{"scene_name": "%s"}' % plan["scene_name"],
                             created_at=local_to_utc_naive(current)))
        await session.commit()
        result["triggered"].append({"scene_key": scene_key, "space_id": space_id})
        for action in plan["actions"]:
            grade = action["grade"]
            ha_action = plan_action_to_ha(action, space, context) if action["executable"] else None
            if grade == "L3" or ha_action is None:
                result["reminders"].append({
                    "scene_key": scene_key, "space_id": space_id,
                    "dimension": action["dimension"], "grade": grade,
                    "reason": "只提醒" if grade == "L3" else "实体未解析，只记录",
                })
                continue
            entry = {"scene_key": scene_key, "space_id": space_id,
                     "dimension": action["dimension"], "grade": grade, "action": ha_action}
            if proposal_service is not None:
                created, _ = await proposal_service.create(
                    entity_id=ha_action["entity_id"],
                    event_type=f"adjustment:{scene_key}",
                    actions=[ha_action],
                    thought=f"主动调节场景 {plan['scene_name']}",
                    suggestion=f"{plan['scene_name']}：{action['dimension']} -> {action['target_value']}",
                    risk_level="low", risk_source="code",
                    trace_id=f"adjustment:{scene_key}:{space_id}",
                    member_id=member_id, source="adjustment",
                    grade=grade, timeout_default=action["timeout_default"],
                    auto_execute=(grade == "L1"),
                    # F7 决策快照：触发场景/召回画像/在场/阈值版本
                    context={
                        "trigger": {"scene": scene_key, "space_id": space_id,
                                    "dimension": action["dimension"]},
                        "device_states": {
                            ha_action["entity_id"]:
                            (context.get("entity_states") or {}).get(
                                ha_action["entity_id"], {})
                        },
                        "recalled_preferences": {
                            action["dimension"]: action.get("target_value")
                        },
                        "presence": context.get("presence") or {},
                        "model": "rule",
                        "prompt_version": "",
                        "threshold_version": THRESHOLD_VERSION,
                    },
                )
                entry["proposal_id"] = created["id"] if created else None
            (result["auto_execute"] if grade == "L1" else result["proposals"]).append(entry)
    return result
