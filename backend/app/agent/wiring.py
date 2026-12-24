"""V1.8 接线层三期：真实信号 -> 触发上下文 / 看护快照 / 周期评估。

保守原则：信号缺失或映射不到成员时不触发、不编造，只审计。
在场映射走配置 global.presence_map {person实体: member_id}；
看护配置 global.care {child:{...}, elder:{...}} 透传 reminders 默认值覆盖。
执行仍经提案/ActionGuard，本模块不直接控制设备。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.reminders import dispatch_reminders, evaluate_child_reminder, evaluate_elder_reminder
from app.agent.triggers import evaluate_adjustment_triggers
from app.db.models import AuditLog, Member, Space
from app.memory.service import resolve_preference
from app.services.cost import apply_budget_guard

logger = structlog.get_logger(__name__)
MOTION_CLASSES = {"motion", "occupancy", "presence"}
REMINDER_COOLDOWN_SECONDS = 1800


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().replace(tzinfo=None)  # 本地 naive，与作息判定一致


def _global(config) -> dict[str, Any]:
    try:
        return config.global_settings() or {}
    except Exception:  # noqa: BLE001
        return {}


def presence_from_states(states: dict[str, dict], presence_map: dict[str, Any]) -> dict[int, bool]:
    """person/device_tracker 状态 -> {member_id: 是否在家}；未映射实体忽略。"""
    result: dict[int, bool] = {}
    for entity_id, raw_member in (presence_map or {}).items():
        state = states.get(entity_id)
        if not state:
            continue
        try:
            member_id = int(raw_member)
        except (TypeError, ValueError):
            continue
        result[member_id] = str(state.get("state", "")).lower() in ("home", "on")
    return result


def _space_motion(states: dict[str, dict], space: Space) -> tuple[bool, datetime | None]:
    """空间人体感应：(当前有人, 最近一次活动时间)。按 entity_prefix 匹配。"""
    prefix = (space.entity_prefix or "").strip()
    if not prefix:
        return False, None
    occupied, last = False, None
    for entity_id, state in states.items():
        if prefix not in entity_id:
            continue
        attrs = state.get("attributes") or {}
        if entity_id.split(".", 1)[0] != "binary_sensor":
            continue
        if attrs.get("device_class") not in MOTION_CLASSES and "motion" not in entity_id \
                and "occupancy" not in entity_id:
            continue
        if str(state.get("state", "")).lower() == "on":
            occupied = True
        changed = _parse_ts(state.get("last_changed") or state.get("last_updated"))
        if changed and (last is None or changed > last):
            last = changed
    return occupied, last


async def build_trigger_context(
    session: AsyncSession, states: dict[str, dict], config, *,
    now: datetime, prev_presence: dict[int, bool] | None = None,
) -> dict[str, Any]:
    """组装 evaluate_adjustment_triggers 的 context。无在场信号时 any_home 保守为 True
    （不误判离家），all_away 仅在有映射且全员离家时为真。"""
    settings = _global(config)
    presence = presence_from_states(states, settings.get("presence_map") or {})
    arrived = [mid for mid, home in presence.items()
               if home and prev_presence is not None and not prev_presence.get(mid)]
    spaces = (await session.scalars(select(Space))).all()
    space_ctx: dict[int, dict[str, Any]] = {}
    sensors: dict[int, dict[str, Any]] = {}
    for space in spaces:
        occupied, last = _space_motion(states, space)
        vacant = None
        if not occupied and last is not None:
            vacant = max(0.0, (now - last).total_seconds() / 60)
        space_ctx[space.id] = {"occupied": occupied, "vacant_minutes": vacant}
        prefix = (space.entity_prefix or "").strip()
        if prefix:
            sensors[space.id] = {
                eid: s.get("state") for eid, s in states.items()
                if prefix in eid and eid.split(".", 1)[0] == "sensor"
            }
    bedroom = next((s.id for s in spaces if s.room_type in ("bedroom", "elderly", "child")), None)
    default_space = bedroom or (spaces[0].id if spaces else None)
    # scope 三级仲裁实际调用点：作息时间 手动>个人>空间>家庭>默认
    primary_member = arrived[0] if arrived else next(
        (mid for mid, home in presence.items() if home), None)
    bedtime = await resolve_preference(
        session, member_id=primary_member, space_id=bedroom,
        key="routine.bedtime", default="22:30")
    wake = await resolve_preference(
        session, member_id=primary_member, space_id=bedroom,
        key="routine.wake_time", default="07:00")
    return {
        "presence": presence,
        "arrived_member_ids": arrived,
        "any_home": any(presence.values()) if presence else True,
        "all_away": bool(presence) and not any(presence.values()),
        "arrive_space_ids": [default_space] if default_space else [],
        "leave_space_ids": [s.id for s in spaces] or [],
        "bedroom_space_id": bedroom,
        "default_space_id": default_space,
        "bedtime": bedtime["value"], "wake_time": wake["value"],
        "member_id": primary_member,
        "spaces": space_ctx,
        "sensors": sensors,
    }


async def build_care_snapshots(
    session: AsyncSession, states: dict[str, dict], config, *, now: datetime,
) -> tuple[dict | None, dict | None, dict[str, Any]]:
    """孩子到家 / 老人活动快照 + audience->成员映射。找不到孩子/老人成员返回 None 快照。"""
    settings = _global(config)
    care = settings.get("care") or {}
    presence = presence_from_states(states, settings.get("presence_map") or {})
    members = [m for m in (await session.scalars(select(Member))).all() if m.enabled]
    spaces = {s.id: s for s in (await session.scalars(select(Space))).all()}
    child = next((m for m in members if m.age_group == "child"), None)
    elder = next((m for m in members if m.age_group == "elderly"), None)
    parents = [m for m in members if m.relation in ("father", "mother", "parent")
               and m.age_group == "adult"]
    if not parents:
        parents = [m for m in members if m.role == "admin" and m.age_group == "adult"]
    adults = [m for m in members if m.age_group == "adult" and m.is_resident]
    audiences: dict[str, Any] = {
        "parent_one": parents[:1], "parents": parents,
        "cohabiting_family": [m for m in adults if elder is None or m.id != elder.id],
        "all_family": adults,
        "elder_voice": [elder] if elder else [],
    }

    child_snap = None
    if child is not None:
        arrived = presence.get(child.id) is True
        last_signal = None
        room = spaces.get(child.home_room_id) if child.home_room_id else None
        if room is not None:
            occupied, last = _space_motion(states, room)
            if occupied:
                arrived = True
            if last:
                last_signal = {"at": last.isoformat(), "source": "space_motion"}
        for entity_id in (care.get("child_lock_entities") or []):
            state = states.get(entity_id)
            changed = _parse_ts((state or {}).get("last_changed"))
            if changed and changed.date() == now.date():
                if last_signal is None or changed.isoformat() > last_signal["at"]:
                    last_signal = {"at": changed.isoformat(), "source": "door_lock"}
        child_snap = {"arrived": arrived, "last_signal": last_signal,
                      "suppressed": (care.get("child") or {}).get("suppressed"),
                      "is_holiday": bool((care.get("child") or {}).get("is_holiday"))}

    elder_snap = None
    if elder is not None:
        elder_spaces = [s for s in spaces.values()
                        if s.id == elder.home_room_id or s.primary_member_id == elder.id
                        or s.room_type == "elderly"]
        last_activity, last_space = None, None
        for space in elder_spaces:
            _, last = _space_motion(states, space)
            if last and (last_activity is None or last > last_activity):
                last_activity, last_space = last, space.name
        elder_snap = {
            "last_activity_at": last_activity, "last_space": last_space,
            "away": presence.get(elder.id) is False,
            "suppressed": (care.get("elder") or {}).get("suppressed"),
            "voice_responded_at": None,
        }
    return child_snap, elder_snap, audiences


class _NotifierAdapter:
    """把 reminders 的 notify_alert(member, title, message) 适配到现有通知服务签名。"""

    def __init__(self, notifier) -> None:
        self._notifier = notifier

    async def notify_alert(self, member, title: str, message: str) -> bool:
        return bool(await self._notifier.notify_alert(
            member, entity_id="care.reminder", suggestion=f"{title}：{message}",
            risk_level="high"))


async def _reminder_recently_sent(session: AsyncSession, kind: str, level: int,
                                  now: datetime) -> bool:
    cutoff = now - timedelta(seconds=REMINDER_COOLDOWN_SECONDS)
    row = await session.scalar(
        select(AuditLog.id).where(
            AuditLog.action == "reminder.sent",
            AuditLog.target == f"reminder:{kind}:{level}",
            AuditLog.created_at >= cutoff,
        ).limit(1))
    return row is not None


async def run_wiring_cycle(session_factory, adapter, config, *, proposal_service=None,
                           notifier=None, prev_presence=None,
                           now: datetime | None = None) -> dict[str, Any]:
    """单周期：预算处置 + 触发评估 + 看护判定分发。任一步失败不阻塞其余。"""
    current = now or datetime.now().replace(tzinfo=None)
    states = await adapter.cache.snapshot() if adapter is not None else {}
    result: dict[str, Any] = {"budget": None, "triggers": None, "reminders_sent": 0,
                              "presence": {}}
    async with session_factory() as session:
        try:
            result["budget"] = await apply_budget_guard(session, config)
        except Exception:  # noqa: BLE001
            logger.exception("wiring.budget_failed")
        try:
            context = await build_trigger_context(
                session, states, config, now=current, prev_presence=prev_presence)
            result["presence"] = context["presence"]
            result["triggers"] = await evaluate_adjustment_triggers(
                session, now=current, context=context, proposal_service=proposal_service)
        except Exception:  # noqa: BLE001
            logger.exception("wiring.triggers_failed")
        try:
            care = _global(config).get("care") or {}
            child_snap, elder_snap, audiences = await build_care_snapshots(
                session, states, config, now=current)
            events: list[dict[str, Any]] = []
            if child_snap is not None:
                events += evaluate_child_reminder(child_snap, care.get("child"), current)
            if elder_snap is not None:
                events += evaluate_elder_reminder(elder_snap, care.get("elder"), current)
            fresh = []
            for event in events:
                if await _reminder_recently_sent(session, event["kind"], event["level"], current):
                    continue
                if not audiences.get(event["audience"]):
                    session.add(AuditLog(
                        action="reminder.unmapped",
                        target=f"reminder:{event['kind']}:{event['level']}",
                        detail_json=json.dumps({"audience": event["audience"]},
                                               ensure_ascii=False),
                        created_at=current))
                    continue
                fresh.append(event)
            await session.commit()
            if fresh and notifier is not None:
                result["reminders_sent"] = await dispatch_reminders(
                    fresh, _NotifierAdapter(notifier), audiences)
                for event in fresh:
                    session.add(AuditLog(
                        action="reminder.sent",
                        target=f"reminder:{event['kind']}:{event['level']}",
                        detail_json=json.dumps({"message": event["message"]},
                                               ensure_ascii=False),
                        created_at=current))
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.exception("wiring.care_failed")
    return result


async def run_periodic_wiring(session_factory, adapter, config, *,
                              proposal_service=None, notifier=None,
                              interval_seconds: float = 60.0,
                              initial_delay_seconds: float = 30.0) -> None:
    """周期评估（默认 60 秒）：失败只记日志；预算超限时周期拉长 5 倍降频。"""
    await asyncio.sleep(initial_delay_seconds)
    prev_presence: dict[int, bool] | None = None
    while True:
        interval = interval_seconds
        try:
            if (_global(config).get("wiring") or {}).get("enabled", True):
                result = await run_wiring_cycle(
                    session_factory, adapter, config,
                    proposal_service=proposal_service, notifier=notifier,
                    prev_presence=prev_presence)
                prev_presence = result.get("presence") or prev_presence
                if (result.get("budget") or {}).get("throttled"):
                    interval = interval_seconds * 5
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 周期任务不能终止主流程
            logger.exception("wiring.cycle_failed")
        await asyncio.sleep(interval)
