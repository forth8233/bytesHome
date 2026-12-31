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

from app.agent.bedtime import BedtimeService
from app.agent.care import CareService, ChannelNotifierAdapter
from app.agent.comfort import ComfortService, comfort_configured
from app.agent.homecoming import HomecomingService
from app.agent.leave_home import evaluate_leave_home
from app.agent.night_light import NightLightService
from app.agent.wake_up import WakeUpService
from app.agent.reminders import dispatch_reminders, evaluate_child_reminder, evaluate_elder_reminder
from app.agent.triggers import evaluate_adjustment_triggers
from app.db.models import AuditLog, Member, Space
from app.memory.learning import run_weekly_digest_if_due
from app.memory.service import resolve_preference
from app.services.control import is_paused, paused_scopes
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
    """person/device_tracker 状态 -> {member_id: 是否在家}；未映射忽略。

    unknown/unavailable/缺失不算离家（M2 状态未知排除），不进结果。
    """
    result: dict[int, bool] = {}
    for entity_id, raw_member in (presence_map or {}).items():
        state = states.get(entity_id)
        if not state:
            continue
        value = str(state.get("state", "")).lower()
        if value in ("unknown", "unavailable", ""):
            continue
        try:
            member_id = int(raw_member)
        except (TypeError, ValueError):
            continue
        result[member_id] = value in ("home", "on")
    return result


def presence_unknown_from_states(
        states: dict[str, dict], presence_map: dict[str, Any]) -> bool:
    """任一映射成员状态缺失/未知 -> True（离家收尾排除，不误判全员离家）。"""
    if not presence_map:
        return True
    for entity_id in presence_map:
        state = states.get(entity_id)
        if not state or str(state.get("state", "")).lower() in (
                "unknown", "unavailable", ""):
            return True
    return False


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
    leave_home_cfg = settings.get("leave_home") or {}
    homecoming_cfg = settings.get("homecoming") or {}
    night_cfg = settings.get("night_light") or {}
    wake_cfg = settings.get("wake_up") or {}
    presence_unknown = presence_unknown_from_states(
        states, settings.get("presence_map") or {})
    # M2 保护成员：老人/儿童在家排除离家收尾；宠物按配置标记
    members = (await session.scalars(select(Member))).all()
    mapped_ids = set()
    for raw in (settings.get("presence_map") or {}).values():
        try:
            mapped_ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    member_ctx = [
        {"id": m.id, "age_group": m.age_group,
         "home": presence.get(m.id)} for m in members
        if m.enabled and m.id in mapped_ids]
    elder_home = any(m["age_group"] == "elderly" and m["home"]
                     for m in member_ctx)
    child_home = any(m["age_group"] == "child" and m["home"]
                     for m in member_ctx)
    # 离家时长：以 leave_home episode 审计为据（回家迎接 >30 分钟判定）
    away_minutes = None
    started = await session.scalar(
        select(AuditLog).where(
            AuditLog.action == "leave_home.episode_started")
        .order_by(AuditLog.id.desc()).limit(1))
    closed = await session.scalar(
        select(AuditLog).where(AuditLog.action.in_(
            ("leave_home.episode_closed", "leave_home.restored")))
        .order_by(AuditLog.id.desc()).limit(1))
    if started is not None and (closed is None or started.id > closed.id):
        try:
            detail = json.loads(started.detail_json or "{}")
            start_raw = detail.get("away_since")
            start_at = datetime.fromisoformat(start_raw) if start_raw \
                else started.created_at
        except (ValueError, TypeError):
            start_at = started.created_at
        away_minutes = max(0.0, (now - start_at).total_seconds() / 60)
    # 玄关事件：配置的门锁/玄关实体 5 分钟内有变化（只读信号）
    entry_event = False
    entry_event_id = None
    for entity_id in homecoming_cfg.get("entry_entities") or []:
        raw = states.get(entity_id) or {}
        changed = _parse_ts(raw.get("last_changed") or raw.get("last_updated"))
        if changed and 0 <= (now - changed).total_seconds() <= 300:
            entry_event = True
            entry_event_id = f"{entity_id}:{changed.isoformat()}"
            break
    # 天暗：sun 实体优先，其次照度传感器；未知为 None 不猜
    is_dark = None
    sun_state = str((states.get("sun.sun") or {}).get("state", "")).lower()
    if sun_state == "below_horizon":
        is_dark = True
    elif sun_state == "above_horizon":
        is_dark = False
    illuminance_id = homecoming_cfg.get("illuminance_entity_id")
    if is_dark is None and illuminance_id:
        try:
            is_dark = float((states.get(illuminance_id) or {}).get("state")) \
                < float(homecoming_cfg.get("dark_illuminance_threshold", 50))
        except (TypeError, ValueError):
            is_dark = None
    # 空气质量：配置实体优先，其次按 device_class 扫描
    air_quality: dict[str, Any] = {}
    for key, cfg_key, device_class in (
            ("co2", "co2_entity_id", "carbon_dioxide"),
            ("pm25", "pm25_entity_id", "pm25")):
        entity_id = homecoming_cfg.get(cfg_key)
        raw = states.get(entity_id) if entity_id else next(
            (s for s in states.values()
             if (s.get("attributes") or {}).get("device_class") == device_class),
            None)
        try:
            air_quality[key] = float((raw or {}).get("state"))
        except (TypeError, ValueError):
            air_quality[key] = None
    someone_home_before = bool(
        prev_presence and any(prev_presence.values()))
    # 接管判定：场景已启用且配置了实体才接管通用场景，未配置不改变旧行为
    homecoming_takeover = bool(
        homecoming_cfg.get("enabled", True)
        and (homecoming_cfg.get("entry_light_entity_id")
             or homecoming_cfg.get("climate_entities")
             or homecoming_cfg.get("fresh_air_entity_id")))
    night_takeover = bool(
        night_cfg.get("enabled", True) and night_cfg.get("sensors"))
    wake_takeover = bool(
        wake_cfg.get("enabled", True)
        and (wake_cfg.get("climate_entities")
             or wake_cfg.get("curtain_entities")
             or wake_cfg.get("light_entities")
             or wake_cfg.get("ventilation_entity_id")))
    return {
        "presence": presence,
        "presence_unknown": presence_unknown,
        "arrived_member_ids": arrived,
        "any_home": any(presence.values()) if presence else True,
        "all_away": bool(presence) and not presence_unknown
        and not any(presence.values()),
        # F9/M2 离家收尾：影子默认开，M0 L1 开关默认关（stage1 资格未达标只先问）
        "leave_home_two_stage": bool(leave_home_cfg.get("enabled", True)),
        "leave_home": leave_home_cfg,
        "members": member_ctx,
        "elder_home": elder_home, "child_home": child_home,
        "pet_home": bool(leave_home_cfg.get("pet_home")),
        "away_minutes": away_minutes,
        # M2 回家迎接 / M3 起夜起床信号与配置
        "homecoming": homecoming_cfg, "homecoming_takeover": homecoming_takeover,
        "entry_event": entry_event, "entry_event_id": entry_event_id,
        "is_dark": is_dark,
        "air_quality": air_quality,
        "someone_home_before": someone_home_before,
        "night_light": night_cfg, "night_light_takeover": night_takeover,
        "wake_up": wake_cfg, "wake_up_takeover": wake_takeover,
        # M4 舒适类：已配置实体才接管通用场景（影子默认开）
        "comfort": settings.get("comfort") or {},
        "comfort_takeover": comfort_configured(settings.get("comfort") or {}),
        "care": settings.get("care") or {},
        "occupied": any(presence.values()) if presence else None,
        "present_member_ids": [mid for mid, home in presence.items() if home],
        "guest_mode": bool(settings.get("visitor_mode")),
        "m0": settings.get("m0") or {},
        "l1_enabled": bool((settings.get("m0") or {}).get("l1_enabled", False)),
        "visitor_mode": bool(settings.get("visitor_mode")),
        "paused": is_paused(settings, now=now),
        "paused_scopes": paused_scopes(settings, now=now),
        "entity_states": states,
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
        # 信号缺失明说：孩子在场信号未知/缺失且无到家证据 -> 无法判断
        child_presence_known = child.id in presence
        child_snap = {"arrived": arrived, "last_signal": last_signal,
                      "suppressed": (care.get("child") or {}).get("suppressed"),
                      "is_holiday": bool((care.get("child") or {}).get("is_holiday")),
                      "presence_unknown": not child_presence_known and not arrived,
                      "signal_missing": bool(
                          (care.get("child") or {}).get("signal_missing"))
                      or (not child_presence_known and not arrived
                          and not last_signal)}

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
        # 活动传感器全部不可用/不存在 -> 信号缺失，无法判断（不明说正常）
        motion_states = []
        for space in elder_spaces:
            prefix = (space.entity_prefix or "").strip()
            if not prefix:
                continue
            for entity_id, state in states.items():
                if prefix in entity_id and entity_id.split(".", 1)[0] \
                        == "binary_sensor":
                    motion_states.append(
                        str(state.get("state", "")).lower())
        elder_signal_missing = bool(
            (care.get("elder") or {}).get("signal_missing")) or (
            not motion_states
            or all(s in ("unavailable", "unknown", "") for s in motion_states))
        elder_snap = {
            "last_activity_at": last_activity, "last_space": last_space,
            "away": presence.get(elder.id) is False,
            "suppressed": (care.get("elder") or {}).get("suppressed"),
            "voice_responded_at": None,
            "signal_missing": elder_signal_missing,
            "signal_status": "sensor_offline" if elder_signal_missing else None,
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
    from app.core.timeutil import dedupe_cutoff_utc
    cutoff = dedupe_cutoff_utc(now, timedelta(seconds=REMINDER_COOLDOWN_SECONDS))
    row = await session.scalar(
        select(AuditLog.id).where(
            AuditLog.action == "reminder.sent",
            AuditLog.target == f"reminder:{kind}:{level}",
            AuditLog.created_at >= cutoff,
        ).limit(1))
    return row is not None


async def run_wiring_cycle(session_factory, adapter, config, *, proposal_service=None,
                           notifier=None, guard=None, prev_presence=None,
                           independent_channel=None,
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
            # 每场景独立 try：单场景失败不拖垮其余场景
            async def _scene(name, coro_factory):
                try:
                    result[name] = await coro_factory()
                except Exception:  # noqa: BLE001
                    logger.exception("wiring.scene_failed", scene=name)
                    result[name] = {"error": f"{name}_failed"}

            await _scene("triggers", lambda: evaluate_adjustment_triggers(
                session, now=current, context=context,
                proposal_service=proposal_service))
            await _scene("leave_home", lambda: evaluate_leave_home(
                session, now=current, context=context,
                proposal_service=proposal_service))
            if context.get("homecoming_takeover"):
                await _scene("homecoming", lambda: HomecomingService(
                    session_factory=session_factory, config=config,
                    proposal_service=proposal_service,
                    adapter=adapter).evaluate(current, context))
            if context.get("night_light_takeover"):
                await _scene("night_light", lambda: NightLightService(
                    session_factory=session_factory, config=config,
                    proposal_service=proposal_service,
                    adapter=adapter).evaluate(current, context))
            if context.get("wake_up_takeover"):
                await _scene("wake_up", lambda: WakeUpService(
                    session_factory=session_factory, config=config,
                    proposal_service=proposal_service,
                    adapter=adapter).evaluate(current, context))
            if context.get("comfort_takeover"):
                await _scene("comfort", lambda: ComfortService(
                    session_factory=session_factory, config=config,
                    proposal_service=proposal_service,
                    adapter=adapter).evaluate_all(current, context))
        except Exception:  # noqa: BLE001
            logger.exception("wiring.triggers_failed")
        # M1 睡前收尾周期评估（信号快照组装；影子默认开，失败隔离）
        try:
            result["bedtime"] = await BedtimeService(
                session_factory=session_factory, config=config,
                proposal_service=proposal_service, adapter=adapter,
                guard=guard).evaluate_from_states(current, states)
        except Exception:  # noqa: BLE001
            logger.exception("wiring.bedtime_failed")
            result["bedtime"] = {"triggered": False, "error": "bedtime_failed"}
        # 周报定时发送（默认关/影子；经通知注入发管理员，失败不阻塞）
        try:
            async def _digest_notify(text, digest):
                if notifier is None:
                    return False
                async with session_factory() as _s:
                    admin = await _s.scalar(
                        select(Member).where(Member.role == "admin",
                                             Member.enabled.is_(True))
                        .order_by(Member.id).limit(1))
                if admin is None:
                    return False
                return bool(await notifier.notify_alert(
                    admin, entity_id="weekly_digest", suggestion=text,
                    risk_level="low"))

            result["weekly_digest"] = await run_weekly_digest_if_due(
                session_factory, config, now=current, notify=_digest_notify)
        except Exception:  # noqa: BLE001
            logger.exception("wiring.weekly_digest_failed")
            result["weekly_digest"] = {"status": "error"}
        try:
            care = _global(config).get("care") or {}
            child_snap, elder_snap, audiences = await build_care_snapshots(
                session, states, config, now=current)
            events: list[dict[str, Any]] = []
            if child_snap is not None:
                events += evaluate_child_reminder(child_snap, care.get("child"), current)
            if elder_snap is not None:
                events += evaluate_elder_reminder(elder_snap, care.get("elder"), current)
            # M5：独立通道（不经 HA）注入；notify_alert 型通道自动适配。
            # 未注入/未配置时明示不可用。D3 默认影子，只记录不发升级。
            channel = independent_channel
            if channel is not None and not hasattr(channel, "send"):
                channel = ChannelNotifierAdapter(
                    channel,
                    configured=bool(care.get("independent_channel_configured")))
            care_service = CareService(
                session_factory=session_factory, channel=channel, config=config)

            def _contacts_for(event):
                # 升级顺序：老人先本人语音、再同住家人、再全部成员；
                # 孩子先一位家长、再父母、再全部成年成员。配置 contacts 优先。
                configured_ids = care.get("contacts") or []
                by_id = {}
                for group in audiences.values():
                    for m in group or []:
                        by_id[m.id] = m
                if configured_ids:
                    ordered = [by_id[i] for i in configured_ids if i in by_id]
                elif event["kind"].startswith("elder"):
                    ordered = (list(audiences.get("elder_voice") or [])
                               + list(audiences.get("cohabiting_family") or [])
                               + list(audiences.get("all_family") or []))
                else:
                    ordered = (list(audiences.get("parent_one") or [])
                               + list(audiences.get("parents") or [])
                               + list(audiences.get("all_family") or []))
                seen, contacts = set(), []
                for m in ordered:
                    if m.id not in seen:
                        seen.add(m.id)
                        contacts.append({"id": m.id, "member_id": m.id,
                                         "member": m})
                return contacts

            all_contacts: dict[Any, dict[str, Any]] = {}
            for group in audiences.values():
                for m in group or []:
                    all_contacts[m.id] = {"id": m.id, "member_id": m.id,
                                          "member": m}
            # 恢复解除：孩子已到家/老人已有活动且存在活跃事件 -> 解除通知
            recovered = []
            if child_snap is not None and child_snap.get("arrived"):
                recovered.append(f"child_not_home:{current.date().isoformat()}")
            if elder_snap is not None and elder_snap.get("last_activity_at") \
                    and not elder_snap.get("signal_missing") \
                    and (current - elder_snap["last_activity_at"]) \
                    < timedelta(hours=1):
                recovered.append(f"elder_inactive:{current.date().isoformat()}")
            resolved = []
            for event_id in recovered:
                existing = await care_service.get_event(event_id)
                if existing and existing.get("status") != "resolved":
                    resolved.append(await care_service.resolve(
                        event_id, now=current,
                        contacts=list(all_contacts.values())))
            # 升级计时推进（重启后同样可续；影子时 tick 内部直接返回）
            escalations = await care_service.tick(
                now=current, contacts_by_id=all_contacts)
            care_results = []
            delivered = 0
            for event in events:
                outcome = await care_service.evaluate_and_dispatch(
                    [event], _contacts_for(event), now=current)
                care_results.append(outcome)
                delivered += int(outcome.get("sent") or outcome.get("delivered") or 0)
            result["care"] = {
                "mode": care_results[0]["mode"] if care_results else "idle",
                "events": events, "results": care_results,
                "escalations": escalations, "resolved": resolved,
                "channel": care_service.channel_status(
                    {**care}) if care else care_service.channel_status({}),
            }
            result["reminders_sent"] = delivered
        except Exception:  # noqa: BLE001
            logger.exception("wiring.care_failed")
    return result


async def run_periodic_wiring(session_factory, adapter, config, *,
                              proposal_service=None, notifier=None, guard=None,
                              independent_channel=None,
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
                    guard=guard, independent_channel=independent_channel,
                    prev_presence=prev_presence)
                prev_presence = result.get("presence") or prev_presence
                if (result.get("budget") or {}).get("throttled"):
                    interval = interval_seconds * 5
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 周期任务不能终止主流程
            logger.exception("wiring.cycle_failed")
        await asyncio.sleep(interval)
