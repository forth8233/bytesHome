"""M1 睡前收尾场景（V2.0 6.3 场景卡 ①）。

流程：观察快照 → 判断触发 → 生成卡片（逐项）→ 影子记录 / L2b 提议
→ 逐项确认 → 执行前复核 → 逐项执行 → 回读确认 → 逐项反馈/撤销。

影子运行（shadow_mode，默认开）：只生成计划并记录「本会做什么」，
不执行、不发提案、不打扰；shadow_report 统计与用户手动操作的吻合度。
非影子：整卡 L2b（含关机类硬规则），无人回应超时跳过，不自动执行。
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, Member, Proposal, Space
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

SCENE_KEY = "bedtime_close"
CARD_FRESH_MINUTES = 30  # 卡片超过 30 分钟确认须先刷新状态（6.3 异常）


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_hhmm(value: Any, default: time = time(22, 30)) -> time:
    try:
        hour, minute = str(value).split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return default


def _in_bedtime_window(now: datetime, bedtime: time, window_minutes: int) -> bool:
    """常睡时段前后 window 分钟（跨午夜按分钟差取模处理）。"""
    now_min = now.hour * 60 + now.minute
    bed_min = bedtime.hour * 60 + bedtime.minute
    diff = min((now_min - bed_min) % 1440, (bed_min - now_min) % 1440)
    return diff <= window_minutes


# ---------- 卡片生成（纯函数，吃状态快照） ----------

def build_bedtime_card(now: datetime, context: dict[str, Any]) -> dict[str, Any]:
    """按 6.3 场景卡判定触发并生成逐项清单。

    context 快照字段：
      bedtime "22:30" / window_minutes 45
      sleep_signal_minutes: 睡前动作（主卧灯调暗/关闭、电视关闭）已持续分钟数，None=无
      visitor_mode / public_occupied(True/False/None 未知) / media_playing
      already_triggered_tonight / ignored_tonight / paused
      entities: [{entity_id, kind: light|media|curtain|climate|door|window|lock,
                  name, area: public|bedroom, state, available,
                  position(窗帘开合%), temperature, sleep_temperature,
                  learned(空调睡眠温度已学到), keep_on(夜间保留灯)}]
    返回 {triggered, reasons[], items[], reminders[], unknowns[], phrase, grade}
    items 每项：item_id/kind/entity_id/name/action{domain,service,entity_id,data,reverse}
                /default_checked/snapshot_state
    """
    entities = context.get("entities") or []
    reasons: list[str] = []

    bedtime = _parse_hhmm(context.get("bedtime", "22:30"))
    window = int(context.get("window_minutes", 45))
    if not _in_bedtime_window(now, bedtime, window):
        reasons.append("不在常睡时段窗口")
    signal_minutes = context.get("sleep_signal_minutes")
    if signal_minutes is None:
        reasons.append("无睡前动作信号（只靠时间不触发）")
    elif float(signal_minutes) < 3:
        reasons.append("睡前动作未持续满 3 分钟")
    if context.get("visitor_mode"):
        reasons.append("访客模式")
    if context.get("public_occupied") is True:
        reasons.append("公共区域有人")
    if context.get("media_playing"):
        reasons.append("影音正在播放")
    if context.get("already_triggered_tonight"):
        reasons.append("今晚已触发")
    if context.get("ignored_tonight"):
        reasons.append("今晚已忽略")
    if context.get("paused"):
        reasons.append("暂停中")
    if not any(e.get("kind") in ("light", "media") for e in entities):
        reasons.append("缺灯/影音状态信号")

    items: list[dict[str, Any]] = []
    reminders: list[dict[str, Any]] = []
    unknowns: list[str] = []
    if context.get("public_occupied") is None:
        unknowns.append("无法确认客厅是否有人")

    for ent in entities:
        kind, state = ent.get("kind"), str(ent.get("state", ""))
        name = ent.get("name") or ent.get("entity_id", "")
        eid = ent.get("entity_id", "")
        if ent.get("available") is False or state in ("unavailable", "unknown"):
            if kind in ("door", "window", "lock"):
                unknowns.append(f"{name}离线，无法确认是否关好")  # S1-5：不声称已关好
            continue
        if kind == "light" and ent.get("area") == "public" and state == "on" \
                and not ent.get("keep_on"):
            items.append(_item(eid, kind, name, "light", "turn_off", {},
                               {"domain": "light", "service": "turn_on",
                                "entity_id": eid, "data": {}}, True, state))
        elif kind == "media" and state in ("on", "paused", "idle"):
            items.append(_item(eid, kind, name, "media_player", "turn_off", {},
                               {"domain": "media_player", "service": "turn_on",
                                "entity_id": eid, "data": {}}, True, state,
                               note="仅能开机，不承诺恢复播放进度"))
        elif kind == "curtain" and ent.get("area") == "public":
            position = ent.get("position")
            if position is not None and float(position) > 0:
                items.append(_item(
                    eid, kind, name, "cover", "set_cover_position", {"position": 0},
                    {"domain": "cover", "service": "set_cover_position",
                     "entity_id": eid, "data": {"position": int(float(position))}},
                    True, state))
        elif kind == "climate" and ent.get("area") == "bedroom" and state not in ("off", ""):
            sleep_temp, current = ent.get("sleep_temperature"), ent.get("temperature")
            if sleep_temp is not None and current is not None \
                    and float(current) != float(sleep_temp):
                items.append(_item(
                    eid, kind, name, "climate", "set_temperature",
                    {"temperature": float(sleep_temp)},
                    {"domain": "climate", "service": "set_temperature",
                     "entity_id": eid, "data": {"temperature": float(current)}},
                    bool(ent.get("learned")), state))  # 未学到默认不勾
        elif kind in ("door", "window") and state == "on":  # binary_sensor on=开
            reminders.append({"entity_id": eid, "kind": kind, "name": name,
                              "text": f"{name}没关，需要手动关"})
        elif kind == "lock" and state == "unlocked":
            reminders.append({"entity_id": eid, "kind": kind, "name": name,
                              "text": f"{name}未锁"})

    if not items and not reminders:
        reasons.append("没有待收尾项，不打扰")  # S1-2

    triggered = not reasons
    return {
        "scene_key": SCENE_KEY,
        "triggered": triggered,
        "reasons": reasons,
        "items": items if triggered else [],
        "reminders": reminders if triggered else [],
        "unknowns": unknowns,
        "grade": "L2b",  # 含关机类，整卡取最严格档
        "phrase": _phrase(items, reminders, unknowns) if triggered else "",
        "buttons": ["收尾", "改一下", "今晚别管"],
    }


def _item(eid, kind, name, domain, service, data, reverse, checked, snapshot, note=""):
    return {
        "item_id": eid, "kind": kind, "entity_id": eid, "name": name,
        "default_checked": checked, "snapshot_state": snapshot, "note": note,
        "action": {"domain": domain, "service": service, "entity_id": eid,
                   "data": data, "reverse": reverse,
                   "item_id": eid, "item_kind": kind, "item_name": name,
                   "snapshot_state": snapshot},
    }


def _phrase(items, reminders, unknowns) -> str:
    parts = []
    lights = [i for i in items if i["kind"] == "light"]
    if lights:
        parts.append(f"{len(lights)} 盏灯")
    parts += [i["name"] for i in items if i["kind"] != "light"]
    parts += [r["text"].split("，")[0] for r in reminders]
    text = "准备睡了吗？"
    if parts:
        text += "还有" + "、".join(parts) + "。"
    if unknowns:
        text += "（" + "；".join(unknowns) + "）"
    return text + "要收尾吗？"


# ---------- 信号快照组装（StateCache -> context，V2.0 6.3 信号表） ----------

_BEDROOM_HINTS = ("bedroom", "master_bedroom", "主卧", "卧室")
_PUBLIC_HINTS = ("living", "kitchen", "dining", "study", "balcony", "hall",
                 "entry", "客厅", "厨房", "书房", "阳台", "玄关", "餐厅")
_OCCUPANCY_CLASSES = {"occupancy", "motion", "presence"}
# 配置实体清单键 -> (kind, area)；清单非空时该 domain 只认清单（显式控制范围）
_CONFIG_ENTITY_KEYS = {
    "public_light_entity_ids": ("light", "public"),
    "media_entity_ids": ("media", "public"),
    "curtain_entity_ids": ("curtain", "public"),
    "bedroom_light_entity_ids": ("light", "bedroom"),
    "bedroom_climate_entity_ids": ("climate", "bedroom"),
    "door_entity_ids": ("door", "public"),
    "window_entity_ids": ("window", "public"),
    "lock_entity_ids": ("lock", "public"),
}
_DOMAIN_KIND = {"light": "light", "media_player": "media", "cover": "curtain",
                "climate": "climate", "lock": "lock"}


def _parse_state_ts(value: Any) -> datetime | None:
    """HA last_changed（带时区 ISO）-> 本地 naive，与 wiring 作息判定一致。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().replace(tzinfo=None)


def _space_area(entity_id: str, spaces: list[Any]) -> str | None:
    best: tuple[int, str] | None = None
    for space in spaces or []:
        prefix = str(getattr(space, "entity_prefix", None)
                     or (space.get("entity_prefix") if isinstance(space, dict)
                         else "") or "").strip()
        if not prefix or prefix not in entity_id:
            continue
        room_type = str(getattr(space, "room_type", None)
                        or (space.get("room_type") if isinstance(space, dict)
                            else "") or "")
        area = "bedroom" if room_type in ("bedroom", "elderly", "child") \
            else "public"
        if best is None or len(prefix) > best[0]:
            best = (len(prefix), area)
    return best[1] if best else None


def _hint_area(entity_id: str, name: str) -> str:
    text = f"{entity_id} {name}".lower()
    if any(h in text for h in _BEDROOM_HINTS):
        return "bedroom"
    if any(h in text for h in _PUBLIC_HINTS):
        return "public"
    return "unknown"


def build_bedtime_snapshot(states: dict[str, dict[str, Any]], now: datetime, *,
                           settings: dict[str, Any] | None = None,
                           spaces: list[Any] | None = None,
                           visitor_mode: bool = False, paused: bool = False,
                           already_triggered_tonight: bool = False,
                           ignored_tonight: bool = False) -> dict[str, Any]:
    """从 StateCache 快照组装 build_bedtime_card 的 context。

    灯/影音/窗帘/空调/门窗/锁实体清单、公共区域占用、睡前动作持续时长
    （主卧灯关/调暗或电视关，取 last_changed 距今分钟数，>12 小时的陈旧
    信号不算今晚睡前动作）。信号缺失如实留空/None，不编造：无占用传感器
    public_occupied=None（话术注明无法确认），无睡前动作 signal=None。
    """
    cfg = settings or {}
    configured: dict[str, tuple[str, str]] = {}
    configured_domains: set[str] = set()
    for key, (kind, area) in _CONFIG_ENTITY_KEYS.items():
        for entity_id in cfg.get(key) or []:
            configured[str(entity_id)] = (kind, area)
            configured_domains.add(str(entity_id).split(".", 1)[0])
    keep_on = {str(e) for e in cfg.get("keep_on_entity_ids") or []}
    occupancy_ids = {str(e) for e in cfg.get("public_occupancy_entity_ids") or []}

    entities: list[dict[str, Any]] = []
    occupancy_states: list[str] = []
    signal_candidates: list[float] = []
    media_playing = False

    for entity_id, raw in sorted((states or {}).items()):
        if not isinstance(raw, dict):
            continue
        domain = entity_id.split(".", 1)[0]
        state = str(raw.get("state", "")).lower()
        attrs = raw.get("attributes") or {}
        name = str(attrs.get("friendly_name") or entity_id)
        device_class = str(attrs.get("device_class") or "").lower()

        if entity_id in occupancy_ids or (
                domain == "binary_sensor"
                and device_class in _OCCUPANCY_CLASSES
                and _space_area(entity_id, spaces or []) != "bedroom"
                and _hint_area(entity_id, name) != "bedroom"):
            if state in ("on", "off"):
                occupancy_states.append(state)
            continue

        if entity_id in configured:
            kind, area = configured[entity_id]
        elif domain in configured_domains and domain != "binary_sensor":
            continue  # 该 domain 已显式配置清单，未列入的不纳入收尾
        elif domain in _DOMAIN_KIND:
            kind = _DOMAIN_KIND[domain]
            area = _space_area(entity_id, spaces or []) \
                or _hint_area(entity_id, name)
            if kind in ("media", "lock"):
                area = "public"
        elif domain == "binary_sensor" and device_class in ("door", "window"):
            kind, area = device_class, "public"
        else:
            continue

        entry: dict[str, Any] = {
            "entity_id": entity_id, "kind": kind, "name": name, "area": area,
            "state": state,
            "available": state not in ("unavailable", "unknown", ""),
            "keep_on": entity_id in keep_on,
        }
        if kind == "curtain":
            position = attrs.get("current_position", attrs.get("position"))
            try:
                entry["position"] = float(position) if position is not None else None
            except (TypeError, ValueError):
                entry["position"] = None
        if kind == "climate":
            entry["temperature"] = attrs.get("temperature")
            entry["sleep_temperature"] = cfg.get("sleep_temperature")
            entry["learned"] = bool(cfg.get("sleep_temperature_learned"))
        entities.append(entry)

        if kind == "media" and state == "playing":
            media_playing = True
        # 睡前动作：主卧灯关闭/调暗（亮度 <=30%）、电视关闭
        is_sleep_action = (
            (kind == "light" and area == "bedroom" and (
                state == "off"
                or (state == "on" and isinstance(attrs.get("brightness"),
                                                 (int, float))
                    and float(attrs["brightness"]) <= 76)))
            or (kind == "media" and state == "off"))
        if is_sleep_action:
            changed = _parse_state_ts(raw.get("last_changed")
                                      or raw.get("last_updated"))
            if changed is not None:
                minutes = (now - changed).total_seconds() / 60
                if 0 <= minutes <= 720:
                    signal_candidates.append(minutes)

    public_occupied: bool | None = None
    if occupancy_states:
        public_occupied = "on" in occupancy_states
    return {
        "bedtime": cfg.get("bedtime", "22:30"),
        "window_minutes": cfg.get("window_minutes", 45),
        "sleep_signal_minutes": max(signal_candidates)
        if signal_candidates else None,
        "visitor_mode": bool(visitor_mode),
        "public_occupied": public_occupied,
        "media_playing": media_playing,
        "already_triggered_tonight": bool(already_triggered_tonight),
        "ignored_tonight": bool(ignored_tonight),
        "paused": bool(paused),
        "entities": entities,
    }


async def assemble_bedtime_context(session: AsyncSession,
                                   states: dict[str, dict[str, Any]],
                                   config: Any, now: datetime) -> dict[str, Any]:
    """DB 侧补齐：空间映射、今晚已触发/已忽略、访客/暂停、管理员成员。"""
    from app.services.control import is_paused

    settings: dict[str, Any] = {}
    global_settings: dict[str, Any] = {}
    try:
        global_settings = config.global_settings() or {}
        settings = global_settings.get("bedtime") or {}
    except Exception:  # noqa: BLE001 配置异常按默认影子处理，不编造信号
        logger.exception("bedtime.config_failed")
    spaces = list((await session.scalars(select(Space))).all())
    today_target = f"bedtime:{now.date()}"
    already = await session.scalar(
        select(AuditLog.id).where(
            AuditLog.action.in_(("bedtime.shadow_plan", "bedtime.triggered")),
            AuditLog.target == today_target).limit(1))
    ignored = await session.scalar(
        select(Proposal.id).where(
            Proposal.trace_id == today_target,
            Proposal.status.in_(("rejected", "timeout", "cancelled")),
        ).limit(1))
    admin_id = await session.scalar(
        select(Member.id).where(Member.role == "admin",
                                Member.enabled.is_(True))
        .order_by(Member.id).limit(1))
    context = build_bedtime_snapshot(
        states, now, settings=settings, spaces=spaces,
        visitor_mode=bool(global_settings.get("visitor_mode")),
        paused=is_paused(global_settings, scope="scene",
                         target="bedtime_close", now=now),
        already_triggered_tonight=already is not None,
        ignored_tonight=ignored is not None)
    context["member_id"] = int(admin_id) if admin_id is not None else None
    return context


# ---------- 影子报告 ----------

async def shadow_report(
    session: AsyncSession,
    *,
    since: datetime | None = None,
    manual_actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """影子运行统计：触发次数、计划条目、与用户手动操作的吻合度。

    manual_actions: [{entity_id, service}] 用户在影子期实际手动做的收尾动作；
    吻合 = 计划条目（entity+service）被手动动作覆盖的比例。
    """
    query = select(AuditLog).where(AuditLog.action == "bedtime.shadow_plan")
    if since is not None:
        query = query.where(AuditLog.created_at >= since)
    rows = (await session.execute(query.order_by(AuditLog.created_at))).scalars().all()
    planned: list[tuple[str, str]] = []
    by_kind: dict[str, int] = {}
    reminder_count = 0
    for row in rows:
        try:
            detail = json.loads(row.detail_json or "{}")
        except json.JSONDecodeError:
            continue
        for item in detail.get("items") or []:
            action = item.get("action") or {}
            planned.append((item.get("entity_id", ""), action.get("service", "")))
            by_kind[item.get("kind", "")] = by_kind.get(item.get("kind", ""), 0) + 1
        reminder_count += len(detail.get("reminders") or [])
    report: dict[str, Any] = {
        "trigger_count": len(rows),
        "planned_items": len(planned),
        "items_by_kind": by_kind,
        "reminders": reminder_count,
        "match_rate": None,
        "matched_items": None,
    }
    if manual_actions is not None and planned:
        manual = {(a.get("entity_id", ""), a.get("service", "")) for a in manual_actions}
        matched = sum(1 for p in planned if p in manual)
        report["matched_items"] = matched
        report["match_rate"] = round(matched / len(planned), 3)
    return report


# ---------- 服务：影子 / 先问后做 / 逐项确认与撤销 ----------

class BedtimeService:
    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession], config,
                 proposal_service=None, adapter=None, guard=None) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._adapter = adapter
        self._guard = guard

    def _settings(self) -> dict[str, Any]:
        return (self._config.global_settings().get("bedtime") or {})

    async def run_check(self, now: datetime, context: dict[str, Any],
                        member_id: int | None = None) -> dict[str, Any]:
        """一次睡前检查。影子：只记录不执行不打扰；非影子：L2b 提案逐项确认。"""
        settings = self._settings()
        if not settings.get("enabled", True):
            return {"triggered": False, "reasons": ["睡前收尾未启用"], "mode": "disabled"}
        merged = {"bedtime": settings.get("bedtime", "22:30"),
                  "window_minutes": settings.get("window_minutes", 45), **context}
        card = build_bedtime_card(now, merged)
        if not card["triggered"]:
            return {**card, "mode": "shadow" if settings.get("shadow_mode", True) else "ask"}
        if settings.get("shadow_mode", True):
            async with self._session_factory() as session:
                add_audit(session, member_id=member_id, action="bedtime.shadow_plan",
                          target=f"bedtime:{now.date()}",
                          detail={"items": card["items"], "reminders": card["reminders"],
                                  "unknowns": card["unknowns"], "phrase": card["phrase"],
                                  "would_do": [i["action"] for i in card["items"]]})
                await session.commit()
            return {**card, "mode": "shadow", "executed": False}
        if self._proposals is None:
            return {**card, "mode": "ask", "executed": False,
                    "reasons": ["提案服务未接线，只生成卡片"]}
        actions = [i["action"] for i in card["items"]]
        created, status = await self._proposals.create(
            entity_id=actions[0]["entity_id"] if actions else "bedtime_close",
            event_type="scene:bedtime_close", actions=actions,
            thought="睡前收尾场景卡（V2.0 6.3）", suggestion=card["phrase"],
            risk_level="medium", risk_source="code",
            trace_id=f"bedtime:{now.date()}", member_id=member_id,
            source="scene", grade="L2b", timeout_default="skip", auto_execute=False,
            context={"trigger": {"scene": "bedtime_close"},
                     "device_states": {
                         i["entity_id"]: {"state": i.get("snapshot_state")}
                         for i in card["items"]},
                     "presence": {}, "model": "rule", "prompt_version": "",
                     "threshold_version": "bedtime-v2.0-6.3"})
        async with self._session_factory() as session:
            add_audit(session, member_id=member_id, action="bedtime.triggered",
                      target=f"bedtime:{now.date()}",
                      detail={"proposal_id": created["id"] if created else None,
                              "items": [i["item_id"] for i in card["items"]],
                              "reminders": card["reminders"], "unknowns": card["unknowns"]})
            await session.commit()
        return {**card, "mode": "ask", "executed": False,
                "proposal_id": created["id"] if created else None,
                "proposal_status": status}

    async def evaluate_from_states(self, now: datetime,
                                   states: dict[str, dict[str, Any]]
                                   ) -> dict[str, Any]:
        """周期评估入口：组装信号快照后 run_check（影子默认开不变）。"""
        async with self._session_factory() as session:
            context = await assemble_bedtime_context(
                session, states, self._config, now)
        member_id = context.pop("member_id", None)
        return await self.run_check(now, context, member_id=member_id)

    async def confirm_card(self, proposal_id: int, member, *,
                           selected_item_ids: list[str] | None = None,
                           current_states: dict[str, str] | None = None,
                           manually_operated: set[str] | None = None,
                           refreshed: bool = False,
                           now: datetime | None = None) -> dict[str, Any]:
        """逐项确认执行：未勾选项单独记拒绝反馈；执行前复核；回读确认。

        current_states: 执行前刷新到的最新状态 {entity_id: state}；
        manually_operated: 卡片生成后被家人手动操作过的实体（跳过，S1-4）。
        返回 {completed[], failed[], skipped[], reminders[]}，部分失败如实报告。
        """
        now = now or _utcnow()
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ValueError("proposal not found")
            if proposal.status != "pending":
                raise ValueError(f"提案状态 {proposal.status}，不可确认")
            created_at, actions = proposal.created_at, json.loads(proposal.actions_json or "[]")
        if (now - created_at) > timedelta(minutes=CARD_FRESH_MINUTES) and not refreshed:
            return {"needs_refresh": True, "completed": [], "failed": [], "skipped": [],
                    "reason": "卡片已超过 30 分钟，请刷新状态后再确认"}

        selected = set(selected_item_ids) if selected_item_ids is not None else None
        manually_operated = manually_operated or set()
        current_states = current_states or {}
        completed, failed, skipped = [], [], []
        feedback: list[tuple[str, str]] = []  # (entity_id, approved/rejected/failed)

        for action in actions:
            item_id = action.get("item_id") or action.get("entity_id")
            entry = {"item_id": item_id, "entity_id": action.get("entity_id"),
                     "name": action.get("item_name", "")}
            if selected is not None and item_id not in selected:
                skipped.append({**entry, "reason": "用户取消勾选"})
                feedback.append((action["entity_id"], "rejected"))
                continue
            if action["entity_id"] in manually_operated:
                skipped.append({**entry, "reason": "确认前有人手动操作，跳过该项"})
                continue
            current = current_states.get(action["entity_id"])
            if current is not None and action.get("snapshot_state") is not None \
                    and current != action["snapshot_state"]:
                skipped.append({**entry, "reason": f"状态已变化（{current}），跳过该项"})
                continue
            if self._guard is not None:
                guard = await self._guard.check([action], member=member, source="scene")
                if not guard.passed:
                    failed.append({**entry, "reason": "; ".join(guard.reasons)[:300]})
                    feedback.append((action["entity_id"], "failed"))
                    continue
            if self._adapter is None:
                failed.append({**entry, "reason": "执行通道不可用"})
                feedback.append((action["entity_id"], "failed"))
                continue
            try:
                payload = dict(action.get("data") or {})
                payload["entity_id"] = action["entity_id"]
                await self._adapter.call_service(action["domain"], action["service"], payload)
            except Exception as exc:  # noqa: BLE001 设备离线列未完成，不重试
                failed.append({**entry, "reason": str(exc)[:300]})
                feedback.append((action["entity_id"], "failed"))
                continue
            readback = await self._readback(action)
            if readback is not None and not readback["ok"]:
                failed.append({**entry, "reason": f"回读未达目标状态（{readback['state']}）"})
                feedback.append((action["entity_id"], "failed"))
                continue
            completed.append({**entry, "action": action,
                              "readback_state": readback["state"] if readback else None})
            feedback.append((action["entity_id"], "approved"))

        result = {
            "completed": completed, "failed": failed, "skipped": skipped,
            "partial": bool(completed and (failed or skipped)),
            "reverse_actions": [c["action"]["reverse"] | {"item_id": c["item_id"]}
                                for c in completed if c["action"].get("reverse")],
            "auto_executed": False, "scene_key": SCENE_KEY,
        }
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            proposal.status = "executed" if completed and not failed else "failed"
            proposal.decision_source = "human"
            proposal.approved_at = now
            proposal.executed_at = now if completed else None
            proposal.execution_result = json.dumps(result, ensure_ascii=False)[:8000]
            add_audit(session, member_id=getattr(member, "id", None),
                      action="bedtime.confirmed", target=f"proposal:{proposal_id}",
                      detail={"completed": [c["item_id"] for c in completed],
                              "failed": [f["item_id"] for f in failed],
                              "skipped": [s["item_id"] for s in skipped]})
            for entity_id, outcome in feedback:  # 逐项反馈，取消勾选单独学习
                add_audit(session, member_id=getattr(member, "id", None),
                          action="bedtime.item_feedback", target=entity_id,
                          detail={"outcome": outcome, "proposal_id": proposal_id})
            await session.commit()
        if self._proposals is not None and member is not None:
            for entity_id, outcome in feedback:
                await self._proposals.record_feedback(
                    member.id, [f"bedtime:{entity_id}"], "scene:bedtime_close", outcome)
        return result

    async def undo_item(self, proposal_id: int, item_id: str, member) -> dict[str, Any]:
        """逐项撤销已完成项（恢复原状态/原开合度/原设定）。"""
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ValueError("proposal not found")
            result = json.loads(proposal.execution_result or "{}")
        reverse = next((r for r in result.get("reverse_actions") or []
                        if r.get("item_id") == item_id), None)
        if reverse is None:
            raise ValueError("该项无反向动作信息，无法自动撤销")
        if item_id in (result.get("undone_items") or []):
            raise ValueError("该项已撤销")
        if self._guard is not None:
            guard = await self._guard.check([reverse], member=member, source="scene_undo")
            if not guard.passed:
                raise ValueError(f"action guard rejected: {'; '.join(guard.reasons)[:300]}")
        if self._adapter is None:
            raise ValueError("执行通道不可用")
        payload = dict(reverse.get("data") or {})
        payload["entity_id"] = reverse["entity_id"]
        await self._adapter.call_service(reverse["domain"], reverse["service"], payload)
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            result = json.loads(proposal.execution_result or "{}")
            result.setdefault("undone_items", []).append(item_id)
            proposal.execution_result = json.dumps(result, ensure_ascii=False)[:8000]
            add_audit(session, member_id=getattr(member, "id", None),
                      action="bedtime.item_undone", target=item_id,
                      detail={"proposal_id": proposal_id})
            await session.commit()
        if self._proposals is not None and member is not None:
            await self._proposals.record_feedback(
                member.id, [f"bedtime:{reverse['entity_id']}"], "scene:bedtime_close", "undone")
        return {"item_id": item_id, "undone": True}

    async def _readback(self, action: dict[str, Any]) -> dict[str, Any] | None:
        """执行后回读；无读通道返回 None（不假装确认）。"""
        getter = getattr(self._adapter, "get_state", None)
        if getter is None:
            return None
        try:
            state = await getter(action["entity_id"])
        except Exception:  # noqa: BLE001 回读失败按未达目标报告
            return {"ok": False, "state": "unavailable"}
        if isinstance(state, dict):
            state = state.get("state")
        if state is None:
            return {"ok": False, "state": "unknown"}
        service = action.get("service")
        if service == "turn_off":
            ok = state == "off"
        elif service == "set_cover_position":
            ok = state in ("closed", "closing")
        elif service == "set_temperature":
            ok = state not in ("off", "unavailable", "unknown")
        else:
            ok = True
        return {"ok": ok, "state": state}
