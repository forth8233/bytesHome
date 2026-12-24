"""离家收尾场景卡（V2.0 6.4 场景卡 ② / F9 + M2）。

阶段一（全员离家持续 >=5 分钟）：空调回退——制冷回退到 28℃、制热回退到
17℃（均可配置），只朝节能方向调，不反向耗能。L1 资格达标且 M0 L1 开关
打开时才自动，否则 L2b 先问后做（超时跳过）。
阶段二（离家超 30 分钟）：关灯、影音、空调，恒为 L2b 先问后做。
影子模式（默认开）：只审计记录「本会做什么」，不建提案、不执行。
有人回家：未决的离家提案立即作废；阶段一回退仅在期间无人改过（当前设定
仍等于回退温度且无手动操作记录）时才恢复原设定。

M2 场景卡：逐项清单（阶段一空调回退 / 阶段二关灯影音空调 / 门窗未关
仅提醒）、逐项反馈、回读、撤销快照（执行前状态保存，期间手动改过不
覆盖），与 F9 两阶段整合为同一提案，不重复建。访客 / 老人儿童宠物在
家 / 成员状态未知时排除。状态以审计为据（episode = 本次离家起始时刻），
周期评估重复调用不重复建提案。执行仍经提案/ActionGuard 链路。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.grading import THRESHOLD_VERSION
from app.agent.scene_card import (
    confirm_scene_card,
    make_item,
    reverse_for_turn_off,
    snapshot_of,
    undo_scene_item,
)
from app.db.models import AuditLog, ProcessedEventLog, Proposal
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "shadow_mode": True,
    "cool_fallback_temperature": 28.0,
    "heat_fallback_temperature": 17.0,
    "stage1_after_minutes": 5,
    "stage2_after_minutes": 30,
    "exclude_entity_ids": [],
    "pet_home": False,
    "reminder_entity_ids": [],
}

_MEDIA_ON_STATES = {"on", "playing", "paused", "idle", "buffering"}
_UNAVAILABLE = {"off", "unavailable", "unknown", ""}


def _config(context: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(context.get("leave_home") or context.get("config") or {})
    if "shadow_mode" in context:
        cfg["shadow_mode"] = context["shadow_mode"]
    return cfg


def _states(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = (
        context.get("entity_states") or context.get("states")
        or context.get("device_states") or {}
    )
    return raw if isinstance(raw, dict) else {}


def _setpoint(state: dict[str, Any]) -> float | None:
    attrs = state.get("attributes") or {}
    for key in ("temperature", "target_temperature"):
        value = attrs.get(key, state.get(key))
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return None


def _climate_mode(state: dict[str, Any]) -> str:
    mode = str(state.get("state", "")).lower()
    if mode in ("cool", "heat"):
        return mode
    if mode in ("heat_cool", "auto"):
        action = str((state.get("attributes") or {}).get("hvac_action", "")).lower()
        if action == "cooling":
            return "cool"
        if action == "heating":
            return "heat"
    return mode


def build_stage1_actions(
    states: dict[str, dict[str, Any]], config: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """阶段一空调回退动作 + 回退前设定（pre_state，供回家恢复）。"""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    excluded = set(cfg.get("exclude_entity_ids") or [])
    actions: list[dict[str, Any]] = []
    pre_state: dict[str, Any] = {}
    for entity_id in sorted(states):
        if not entity_id.startswith("climate.") or entity_id in excluded:
            continue
        state = states[entity_id] or {}
        mode = _climate_mode(state)
        if mode not in ("cool", "heat"):
            continue
        setpoint = _setpoint(state)
        if setpoint is None:
            continue
        fallback = float(
            cfg["cool_fallback_temperature"] if mode == "cool"
            else cfg["heat_fallback_temperature"]
        )
        # 只朝节能方向回退：制冷升设定、制热降设定，已达标不动作
        if mode == "cool" and setpoint >= fallback:
            continue
        if mode == "heat" and setpoint <= fallback:
            continue
        snapshot = snapshot_of(state)
        actions.append({
            "domain": "climate", "service": "set_temperature",
            "entity_id": entity_id, "data": {"temperature": fallback},
            "item_id": entity_id, "item_kind": "climate",
            "item_name": _entity_name(entity_id, state),
            "snapshot_state": snapshot["state"], "snapshot": snapshot,
            "target_state": mode, "default_checked": True, "phase": "stage1",
            "reverse": {"domain": "climate", "service": "set_temperature",
                        "entity_id": entity_id,
                        "data": {"temperature": setpoint}},
        })
        pre_state[entity_id] = {
            "temperature": setpoint, "hvac_mode": mode,
            "fallback_temperature": fallback,
        }
    return actions, pre_state


def build_stage2_actions(
    states: dict[str, dict[str, Any]], config: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """阶段二关灯/影音/空调动作（只关开着的）。"""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    excluded = set(cfg.get("exclude_entity_ids") or [])
    actions: list[dict[str, Any]] = []
    for entity_id in sorted(states):
        if entity_id in excluded:
            continue
        domain = entity_id.split(".", 1)[0]
        state_value = str((states[entity_id] or {}).get("state", "")).lower()
        if domain == "light" and state_value == "on":
            service_domain = "light"
        elif domain == "media_player" and state_value in _MEDIA_ON_STATES:
            service_domain = "media_player"
        elif domain == "climate" and state_value not in _UNAVAILABLE:
            service_domain = "climate"
        else:
            continue
        snapshot = snapshot_of(states[entity_id] or {})
        kind = {"light": "light", "media_player": "media",
                "climate": "climate"}[service_domain]
        actions.append({
            "domain": service_domain, "service": "turn_off",
            "entity_id": entity_id, "data": {},
            "item_id": entity_id, "item_kind": kind,
            "item_name": _entity_name(entity_id, states[entity_id] or {}),
            "snapshot_state": snapshot["state"], "snapshot": snapshot,
            "target_state": "off", "default_checked": True, "phase": "stage2",
            "reverse": reverse_for_turn_off(entity_id, snapshot),
        })
    return actions


def build_restore_actions(
    pre_state: dict[str, Any],
    states: dict[str, dict[str, Any]],
    manual_changed_entity_ids: Any = None,
) -> list[dict[str, Any]]:
    """回家恢复阶段一回退：仅当期间无人改过（设定仍为回退温度）时恢复。"""
    manual = set(manual_changed_entity_ids or [])
    actions: list[dict[str, Any]] = []
    for entity_id in sorted(pre_state):
        if entity_id in manual:
            continue
        saved = pre_state[entity_id] or {}
        state = states.get(entity_id)
        if not state or str(state.get("state", "")).lower() in _UNAVAILABLE:
            continue
        current = _setpoint(state)
        fallback = saved.get("fallback_temperature")
        original = saved.get("temperature")
        if current is None or fallback is None or original is None:
            continue
        if abs(current - float(fallback)) > 0.01:
            continue  # 有人改过设定，不覆盖手动调整
        if abs(float(original) - current) <= 0.01:
            continue
        snapshot = snapshot_of(state)
        actions.append({
            "domain": "climate", "service": "set_temperature",
            "entity_id": entity_id, "data": {"temperature": float(original)},
            "item_id": entity_id, "item_kind": "climate",
            "item_name": _entity_name(entity_id, state),
            "snapshot_state": snapshot["state"], "snapshot": snapshot,
            "default_checked": True, "phase": "restore",
            "reverse": {"domain": "climate", "service": "set_temperature",
                        "entity_id": entity_id,
                        "data": {"temperature": float(fallback)}},
        })
    return actions

SCENE_KEY = "leave_home"


def _entity_name(entity_id: str, state: dict[str, Any]) -> str:
    attrs = state.get("attributes") or {}
    return str(attrs.get("friendly_name") or entity_id)


def exclusion_reasons(
    context: dict[str, Any], cfg: dict[str, Any] | None = None
) -> list[str]:
    """M2 排除：访客 / 老人儿童宠物在家 / 任一成员状态未知 / 暂停。"""
    cfg = {**DEFAULT_CONFIG, **(cfg or {})}
    reasons: list[str] = []
    if context.get("visitor_mode"):
        reasons.append("访客模式")
    if context.get("paused"):
        reasons.append("暂停中")
    if context.get("presence_unknown") or context.get("unknown_member_ids"):
        reasons.append("成员在场状态未知")
    member_states = context.get("member_states") or {}
    if isinstance(member_states, dict) and any(
            v is None or str(v).lower() in ("unknown", "unavailable")
            for v in member_states.values()):
        if "成员在场状态未知" not in reasons:
            reasons.append("成员在场状态未知")
    protected = bool(
        context.get("protected_home") or context.get("elder_home")
        or context.get("child_home") or context.get("elderly_home"))
    pet = bool(context.get("pet_home", cfg.get("pet_home")))
    for member in context.get("members") or []:
        if not isinstance(member, dict):
            continue
        home = member.get("home")
        if home is None:
            home = str(member.get("state", "")).lower() in ("home", "on")
        if str(member.get("state", "")).lower() in ("unknown", "unavailable") \
                or member.get("home") is None and "state" not in member:
            if "成员在场状态未知" not in reasons:
                reasons.append("成员在场状态未知")
        if not home:
            continue
        if member.get("age_group") in ("elderly", "child") \
                or member.get("kind") in ("elderly", "child", "elder"):
            protected = True
        if member.get("kind") == "pet" or member.get("age_group") == "pet":
            pet = True
    if protected:
        reasons.append("老人/儿童在家")
    if pet:
        reasons.append("宠物在家")
    return reasons


def _reminders(
    states: dict[str, dict[str, Any]], cfg: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """门窗未关 / 门未锁仅提醒，永不生成安防动作。"""
    reminders: list[dict[str, Any]] = []
    unknowns: list[str] = []
    only = set(cfg.get("reminder_entity_ids") or [])
    for entity_id in sorted(states):
        if only and entity_id not in only:
            continue
        state = states[entity_id] or {}
        value = str(state.get("state", "")).lower()
        attrs = state.get("attributes") or {}
        name = _entity_name(entity_id, state)
        domain = entity_id.split(".", 1)[0]
        device_class = str(attrs.get("device_class", "")).lower()
        if domain == "lock":
            if value in ("unavailable", "unknown"):
                unknowns.append(f"{name}离线，无法确认是否锁好")
            elif value == "unlocked":
                reminders.append({"entity_id": entity_id, "kind": "lock",
                                  "name": name, "text": f"{name}未锁"})
        elif domain == "binary_sensor" and device_class in (
                "door", "window", "opening", "garage_door"):
            if value in ("unavailable", "unknown"):
                unknowns.append(f"{name}离线，无法确认是否关好")
            elif value == "on":
                kind = "window" if device_class == "window" else "door"
                reminders.append({"entity_id": entity_id, "kind": kind,
                                  "name": name, "text": f"{name}没关"})
    return reminders, unknowns


def build_leave_home_card(
    context: dict[str, Any], *, stage: int,
    away_minutes: float | None = None,
) -> dict[str, Any]:
    """M2 离家收尾场景卡（纯函数）：逐项清单 + 提醒 + 档位 + 话术。"""
    cfg = _config(context)
    states = _states(context)
    reasons = exclusion_reasons(context, cfg)
    if not context.get("all_away"):
        reasons.insert(0, "未确认全员离家")
    stage_after = float(cfg["stage1_after_minutes"] if stage == 1
                        else cfg["stage2_after_minutes"])
    if away_minutes is not None and away_minutes < stage_after:
        reasons.append(f"全员离家未持续满 {stage_after:g} 分钟")

    if stage == 1:
        actions, pre_state = build_stage1_actions(states, cfg)
    else:
        actions, pre_state = build_stage2_actions(states, cfg), {}
    items = []
    for action in actions:
        item = make_item(
            action["entity_id"], action["item_kind"], action["item_name"],
            action["domain"], action["service"], action["data"],
            action.get("reverse"), snapshot=action["snapshot"],
            default_checked=True, phase=action.get("phase"),
            target_state=action.get("target_state"))
        item["stage"] = stage
        items.append(item)
    reminders, unknowns = _reminders(states, cfg)
    if not items and not reminders:
        reasons.append("没有待收尾项，不打扰")

    l1 = bool(stage == 1 and context.get("l1_enabled")
              and context.get("stage1_eligible", context.get("l1_eligible")))
    grade = "L1" if l1 else "L2b"  # 默认先问后做；阶段二恒 L2b（关机类）
    triggered = not reasons
    names = [i["name"] for i in items]
    phrase = ""
    if triggered:
        parts = names + [r["text"] for r in reminders]
        phrase = "家里没人了" + ("，还有" + "、".join(parts) + "。" if parts else "。")
        phrase += "要收尾吗？" if items else "请留意。"
        if unknowns:
            phrase += "（" + "；".join(unknowns) + "）"
    return {
        "scene_key": SCENE_KEY, "stage": stage, "triggered": triggered,
        "reasons": reasons, "items": items if triggered else [],
        "reminders": reminders if triggered else [], "unknowns": unknowns,
        "grade": grade, "phrase": phrase, "pre_state": pre_state,
        "buttons": ["收尾", "改一下", "这次别管"],
    }


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _loads(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


async def _latest_audit(
    session: AsyncSession, actions: tuple[str, ...], target: str | None = None
) -> AuditLog | None:
    query = select(AuditLog).where(AuditLog.action.in_(actions))
    if target is not None:
        query = query.where(AuditLog.target == target)
    return await session.scalar(query.order_by(AuditLog.id.desc()).limit(1))


async def _episode_start(
    session: AsyncSession, now: datetime, context: dict[str, Any]
) -> tuple[str, float]:
    """解析本次离家 episode 与已离家分钟数；无信号时以审计首次观察为起点。"""
    away_since = _parse_dt(context.get("away_since"))
    if away_since is not None:
        return away_since.isoformat(), max(
            0.0, (now - away_since).total_seconds() / 60
        )
    if context.get("away_minutes") is not None:
        minutes = max(0.0, float(context["away_minutes"]))
        start = now - timedelta(minutes=minutes)
        return start.replace(second=0, microsecond=0).isoformat(), minutes
    started = await _latest_audit(session, ("leave_home.episode_started",))
    closed = await _latest_audit(session, ("leave_home.episode_closed",))
    if started is not None and (closed is None or started.id > closed.id):
        detail = _loads(started.detail_json)
        start = _parse_dt(detail.get("away_since")) or started.created_at
        return started.target.removeprefix("leave_home:"), max(
            0.0, (now - start).total_seconds() / 60
        )
    episode = now.isoformat()
    add_audit(
        session, member_id=context.get("member_id"),
        action="leave_home.episode_started", target=f"leave_home:{episode}",
        detail={"away_since": episode},
    )
    await session.commit()
    return episode, 0.0


async def _cancel_pending(session: AsyncSession, now: datetime) -> list[int]:
    rows = (
        await session.scalars(
            select(Proposal).where(
                Proposal.status.in_(("pending", "approved")),
                (Proposal.source == "leave_home")
                | Proposal.trace_id.like("adjustment:leave_home:%"),
            )
        )
    ).all()
    cancelled: list[int] = []
    for row in rows:
        result = await session.execute(
            update(Proposal)
            .where(Proposal.id == row.id, Proposal.status == row.status)
            .values(status="cancelled", operated_at=now, updated_at=now,
                    decision_source="rule")
        )
        if result.rowcount:
            cancelled.append(row.id)
    return cancelled


async def _handle_arrival(
    session: AsyncSession, now: datetime, context: dict[str, Any],
    cfg: dict[str, Any], proposal_service: Any,
) -> dict[str, Any]:
    """有人回家：作废未决离家提案；阶段一已执行且无人改过时恢复设定。"""
    cancelled = await _cancel_pending(session, now)
    stage1 = await _latest_audit(session, ("leave_home.stage1",))
    restore_actions: list[dict[str, Any]] = []
    restore_proposal_id = None
    episode = None
    if stage1 is not None:
        detail = _loads(stage1.detail_json)
        episode = detail.get("episode")
        already = await _latest_audit(
            session, ("leave_home.restored", "leave_home.episode_closed"),
            target=stage1.target,
        )
        proposal_id = detail.get("proposal_id")
        executed = False
        if proposal_id:
            proposal = await session.get(Proposal, int(proposal_id))
            executed = proposal is not None and proposal.status == "executed"
        if executed and already is None:
            manual = set(context.get("manual_changed_entity_ids") or [])
            if detail.get("pre_state"):
                entities = list(detail["pre_state"].keys())
                manual_rows = (
                    await session.scalars(
                        select(ProcessedEventLog.entity_id).where(
                            ProcessedEventLog.entity_id.in_(entities),
                            ProcessedEventLog.origin.in_(
                                ("human_ui", "human_physical")),
                            ProcessedEventLog.occurred_at >= stage1.created_at,
                        )
                    )
                ).all()
                manual |= set(manual_rows)
            restore_actions = build_restore_actions(
                detail.get("pre_state") or {}, _states(context), manual
            )
    shadow = bool(cfg.get("shadow_mode", True))
    if restore_actions and not shadow and proposal_service is not None:
        l1 = bool(context.get("l1_enabled")) and bool(
            context.get("stage1_eligible", context.get("l1_eligible")))
        grade = "L1" if l1 else "L2b"
        created, _ = await proposal_service.create(
            entity_id=restore_actions[0]["entity_id"],
            event_type="leave_home_restore",
            actions=restore_actions,
            thought="有人回家，恢复离家回退前的空调设定",
            suggestion="家里有人了，把空调调回离家前的温度吗？",
            risk_level="low", risk_source="code",
            trace_id=f"leave_home:{episode}:restore",
            member_id=context.get("member_id"), source="leave_home",
            grade=grade, timeout_default="skip", auto_execute=(grade == "L1"),
            context=_snapshot(context, stage="restore", away_minutes=None,
                              actions=restore_actions),
        )
        restore_proposal_id = created["id"] if created else None
    # 关闭未关闭的 episode（否则下次离家会沿用旧起点）；已关闭不重复审计，
    # 周期评估每分钟调用回家处理时不刷审计
    started = await _latest_audit(session, ("leave_home.episode_started",))
    closed = await _latest_audit(
        session, ("leave_home.episode_closed", "leave_home.restored"))
    open_episode = started is not None and (
        closed is None or started.id > closed.id)
    stage1_open = stage1 is not None and (
        closed is None or stage1.id > closed.id)
    if cancelled or restore_actions or open_episode or stage1_open:
        add_audit(
            session, member_id=context.get("member_id"),
            action="leave_home.restored" if restore_actions
            else "leave_home.episode_closed",
            target=(f"leave_home:{episode}" if episode
                    else started.target if open_episode else "leave_home:arrival"),
            detail={"cancelled_proposal_ids": cancelled,
                    "restore_actions": restore_actions,
                    "restore_proposal_id": restore_proposal_id,
                    "shadow": shadow},
        )
        await session.commit()
    return {
        "stage": None, "mode": "home", "actions": [],
        "cancelled_proposal_ids": cancelled,
        "restore_actions": restore_actions,
        "restore_proposal_id": restore_proposal_id,
        "proposal_id": None, "reasons": ["有人在家"],
        "away_minutes": None, "episode": episode,
    }


def _snapshot(
    context: dict[str, Any], *, stage: Any, away_minutes: float | None,
    actions: list[dict[str, Any]],
) -> dict[str, Any]:
    states = _states(context)
    relevant = {
        a["entity_id"]: states[a["entity_id"]]
        for a in actions if a.get("entity_id") in states
    }
    return {
        "trigger": {"scene": "leave_home", "stage": stage,
                    "away_minutes": away_minutes, "all_away": context.get("all_away")},
        "device_states": relevant,
        "recalled_preferences": {},
        "presence": context.get("presence") or {},
        "model": "rule",
        "prompt_version": "",
        "threshold_version": THRESHOLD_VERSION,
    }


async def evaluate_leave_home(
    session: AsyncSession,
    now: datetime | None = None,
    context: dict[str, Any] | None = None,
    *,
    proposal_service: Any = None,
) -> dict[str, Any]:
    """离家两阶段评估入口（与 triggers 离家触发衔接，见 wiring）。"""
    context = context or {}
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    cfg = _config(context)
    if not cfg.get("enabled", True):
        return {"stage": None, "mode": "disabled", "actions": [],
                "proposal_id": None, "cancelled_proposal_ids": [],
                "restore_actions": [], "reasons": ["离家节能未启用"],
                "away_minutes": None, "episode": None}

    presence = context.get("presence") or {}
    # 在场未知时 any_home 的保守 True 不算「有人回家」，不作废提案
    someone_home = bool(
        context.get("arrived_member_ids") or any(presence.values())
        or (context.get("any_home") and not context.get("presence_unknown"))
    )
    if someone_home:
        return await _handle_arrival(session, current, context, cfg, proposal_service)

    # M2 排除：访客 / 老人儿童宠物在家 / 状态未知（有人在家已在上方处理，
    # 此处 protected_home 等标记在 all_away 误判时仍拦住收尾）
    reasons = exclusion_reasons(context, cfg)
    if not context.get("all_away"):
        reasons.insert(0, "未确认全员离家")
    if reasons:
        return {"stage": None, "mode": "waiting", "actions": [],
                "proposal_id": None, "cancelled_proposal_ids": [],
                "restore_actions": [], "reasons": reasons,
                "away_minutes": None, "episode": None}

    episode, away_minutes = await _episode_start(session, current, context)
    stage1_after = float(cfg["stage1_after_minutes"])
    stage2_after = float(cfg["stage2_after_minutes"])
    if away_minutes < stage1_after:
        return {"stage": None, "mode": "waiting", "actions": [],
                "proposal_id": None, "cancelled_proposal_ids": [],
                "restore_actions": [],
                "reasons": [f"全员离家未持续满 {stage1_after:g} 分钟"],
                "away_minutes": away_minutes, "episode": episode}

    stage = 2 if away_minutes >= stage2_after else 1
    shadow = bool(cfg.get("shadow_mode", True))
    target = f"leave_home:{episode}"
    done_action = f"leave_home.stage{stage}" + ("_shadow" if shadow else "")
    if await _latest_audit(session, (done_action,), target=target) is not None:
        return {"stage": stage, "mode": "shadow" if shadow else "ask",
                "actions": [], "proposal_id": None,
                "cancelled_proposal_ids": [], "restore_actions": [],
                "reasons": ["本阶段已记录，不重复触发"],
                "away_minutes": away_minutes, "episode": episode,
                "already_recorded": True}

    # M2 场景卡与 F9 两阶段同一提案：逐项清单即提案动作，不重复建
    card = build_leave_home_card(context, stage=stage, away_minutes=away_minutes)
    actions = [item["action"] for item in card["items"]]
    pre_state = card["pre_state"]
    grade = card["grade"]
    proposal_id = None
    if shadow:
        mode = "shadow"
    elif not actions:
        mode = "ask"
    elif proposal_service is None:
        return {"stage": stage, "mode": "ask", "actions": actions,
                "proposal_id": None, "cancelled_proposal_ids": [],
                "restore_actions": [], "grade": grade, "card": card,
                "items": card["items"], "reminders": card["reminders"],
                "reasons": ["提案服务未接线，只生成计划"],
                "away_minutes": away_minutes, "episode": episode}
    else:
        mode = "auto" if grade == "L1" else "ask"
        suggestion = card["phrase"] or (
            "家里没人了，把空调回退到节能温度吗？" if stage == 1
            else "家里没人了，还有灯、影音或空调开着。要关掉吗？")
        created, _ = await proposal_service.create(
            entity_id=actions[0]["entity_id"],
            event_type=f"leave_home_stage{stage}",
            actions=actions,
            thought=f"离家节能阶段{stage}（离家 {away_minutes:.0f} 分钟）",
            suggestion=suggestion,
            risk_level="low" if stage == 1 else "medium",
            risk_source="code",
            trace_id=f"leave_home:{episode}:stage{stage}",
            member_id=context.get("member_id"), source="leave_home",
            grade=grade, timeout_default="skip",
            auto_execute=(grade == "L1"),
            context=_snapshot(context, stage=stage, away_minutes=away_minutes,
                              actions=actions),
        )
        proposal_id = created["id"] if created else None
    add_audit(
        session, member_id=context.get("member_id"), action=done_action,
        target=target,
        detail={"episode": episode, "stage": stage, "shadow": shadow,
                "away_minutes": away_minutes, "actions": actions,
                "items": card["items"], "reminders": card["reminders"],
                "unknowns": card["unknowns"], "phrase": card["phrase"],
                "pre_state": pre_state, "grade": grade,
                "proposal_id": proposal_id},
    )
    await session.commit()
    return {"stage": stage, "mode": mode, "actions": actions,
            "proposal_id": proposal_id, "cancelled_proposal_ids": [],
            "restore_actions": [], "grade": grade, "card": card,
            "items": card["items"], "reminders": card["reminders"],
            "unknowns": card["unknowns"], "phrase": card["phrase"],
            "reasons": [] if (actions or card["reminders"])
            else ["无需要动作的设备"],
            "away_minutes": away_minutes, "episode": episode}


# ---------- M2 逐项确认 / 撤销快照（场景卡模式，同 bedtime） ----------

class LeaveHomeService:
    """离家收尾服务层：evaluate 走 F9 两阶段提案，confirm/undo 逐项。"""

    def __init__(self, *, session_factory, config=None, proposal_service=None,
                 adapter=None, guard=None) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._adapter = adapter
        self._guard = guard

    async def evaluate(self, now=None, context=None) -> dict[str, Any]:
        async with self._session_factory() as session:
            return await evaluate_leave_home(
                session, now=now, context=context,
                proposal_service=self._proposals)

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
