"""V2.3 以家庭空间为中心的家庭智能管理（M1–M6 服务层）。

宪法：以家庭空间为管理对象，以家庭成员为服务对象，以环境感知和设备
调节为执行手段，以具备快慢双脑的 AI 为决策中枢。
边界：本模块只做模型/评估/候选/协调，绝不直接调用 HA；执行一律经
现有 Proposal + ActionGuard。影子默认开、M0 开关默认关（配置层既有）。
目标=显式边界、画像=学习偏好，冲突时目标优先（resolve_active_goals）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AuditLog, Capability, ChatMessage, ChatSession, DevicePlacement,
    EnvironmentGoal, EnvironmentPolicy, HabitSuppression, Member,
    MemberPreference, Proposal, RagCandidate, RagKnowledge, ScheduledRun,
    ScheduledTask, ShadowAssessment, SkillRegistration, Space,
    SpaceMembership, SpaceRelation, UserFeedback, utcnow,
)
from app.services.audit import add_audit

SPACE_TYPES = {"home", "floor", "room", "zone", "virtual"}
# 物理层级 Home→Floor→Room→Zone；virtual 不参与父子树
PARENT_TYPE = {"floor": "home", "room": "floor", "zone": "room"}
RELATION_TYPES = {"contains", "adjacent", "connected", "member_of"}
DOMAINS: dict[str, dict[str, Any]] = {
    "temperature": {"metrics": ["temperature", "humidity"],
                    "capabilities": ["temperature.measure", "temperature.set_target"]},
    "air": {"metrics": ["co2", "pm25", "voc", "humidity"],
            "capabilities": ["air.ventilate", "air.purify", "air.dehumidify", "air.humidify"]},
    "light": {"metrics": ["illuminance"],
              "capabilities": ["light.toggle", "light.set_brightness",
                               "light.set_color_temperature", "cover.open", "cover.close"]},
    "sound": {"metrics": ["noise_level"], "capabilities": ["sound.set_volume", "media.play"]},
    "safety": {"metrics": ["smoke", "gas", "water_leak", "door", "window"],
               "capabilities": ["safety.read_alarm_state"]},
    "entertainment": {"metrics": ["media_state"], "capabilities": ["media.play", "media.pause"]},
}
METRIC_TTL_SECONDS = {"temperature": 900, "humidity": 900, "co2": 600, "pm25": 900,
                      "voc": 900, "illuminance": 600, "noise_level": 300}
# 场景卡（V2.0）映射到环境管理（V2.3 8.4）：场景是编排，不是替代
SCENE_DOMAIN_MAP = {
    "bedtime": ["light", "temperature", "entertainment", "safety"],
    "leave_home": ["temperature", "light", "safety"],
    "homecoming": ["light", "temperature", "air"],
    "night_light": ["light"], "wake_up": ["light", "temperature"],
    "comfort": ["temperature", "air", "light", "sound", "entertainment"],
    "care": ["safety"],
}
ENTITY_CAPABILITY = [
    ("climate.", "temperature", "temperature.set_target", ["set_temperature", "set_hvac_mode"]),
    ("light.", "light", "light.toggle", ["turn_on", "turn_off"]),
    ("cover.", "light", "cover.open", ["open_cover", "close_cover", "set_cover_position"]),
    ("fan.", "air", "air.ventilate", ["turn_on", "turn_off", "set_percentage"]),
    ("humidifier.", "air", "air.humidify", ["turn_on", "turn_off", "set_humidity"]),
    ("media_player.", "entertainment", "media.play", ["media_play", "media_pause", "media_stop", "media_next_track",
     "media_previous_track", "volume_set", "volume_up", "volume_down", "volume_mute"]),
]
SKILL_ALLOWED_PERMISSIONS = {"read_state", "read_profile", "submit_proposal", "notify"}
LEARNING_FORBIDDEN_TARGETS = {"policy", "risk_class", "allowed_actions", "authorization"}


def _j(value: Any, default: Any) -> Any:
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# ---------------- M1 静态空间模型 ----------------

def serialize_space(s: Space) -> dict[str, Any]:
    return {"id": s.id, "name": s.name, "space_type": s.space_type,
            "parent_space_id": s.parent_space_id, "floor": s.floor,
            "room_type": s.room_type, "aliases": _j(s.aliases_json, []),
            "physical": s.physical, "privacy_level": s.privacy_level,
            "usage_type": s.usage_type, "ha_area_id": s.ha_area_id,
            "ha_floor_id": s.ha_floor_id, "enabled": s.enabled,
            "primary_member_id": s.primary_member_id,
            "entity_prefix": s.entity_prefix,
            "configuration_version": s.configuration_version}


async def _validate_parent(session: AsyncSession, space_type: str,
                           parent_id: int | None, self_id: int | None = None) -> None:
    if space_type == "virtual":
        if parent_id is not None:
            raise HTTPException(422, "virtual space does not join physical tree")
        return
    expected = PARENT_TYPE.get(space_type)
    if expected is None:  # home
        if parent_id is not None:
            raise HTTPException(422, "home has no parent")
        return
    if parent_id is None:
        return  # 允许未挂载（存量房间），不强制补齐层级
    parent = await session.get(Space, parent_id)
    if parent is None:
        raise HTTPException(404, "parent space not found")
    if parent.space_type != expected:
        raise HTTPException(422, f"{space_type} parent must be {expected}")
    # 防环
    seen, cur = set(), parent
    while cur is not None and cur.parent_space_id:
        if cur.parent_space_id == self_id or cur.id in seen:
            raise HTTPException(422, "space hierarchy cycle")
        seen.add(cur.id)
        cur = await session.get(Space, cur.parent_space_id)


async def _validate_ha_area_unique(session: AsyncSession, ha_area_id: Any,
                                  self_id: int | None = None) -> None:
    """一个 HA 区域最多关联一个空间，避免同一区域映射到多个空间。"""
    value = str(ha_area_id or "").strip()
    if not value:
        return
    query = select(Space).where(Space.ha_area_id == value)
    if self_id is not None:
        query = query.where(Space.id != self_id)
    clash = (await session.execute(query)).scalars().first()
    if clash is not None:
        raise HTTPException(422, f"ha_area_id {value} already mapped to space {clash.id}")


async def create_space(session: AsyncSession, *, name: str, space_type: str = "room",
                       parent_space_id: int | None = None, member_id: int | None = None,
                       **kw: Any) -> dict[str, Any]:
    if space_type not in SPACE_TYPES:
        raise HTTPException(422, f"invalid space_type {space_type}")
    await _validate_parent(session, space_type, parent_space_id)
    await _validate_ha_area_unique(session, kw.get("ha_area_id"))
    space = Space(name=name, space_type=space_type, parent_space_id=parent_space_id,
                  physical=space_type != "virtual",
                  aliases_json=_dumps(kw.pop("aliases", [])),
                  **{k: v for k, v in kw.items() if hasattr(Space, k)})
    session.add(space)
    await session.flush()
    add_audit(session, member_id=member_id, action="space.create",
              target=f"space:{space.id}", detail={"space_type": space_type})
    await session.commit()
    await session.refresh(space)
    return serialize_space(space)


async def update_space(session: AsyncSession, space_id: int, *,
                       member_id: int | None = None, **kw: Any) -> dict[str, Any]:
    space = await session.get(Space, space_id)
    if space is None:
        raise HTTPException(404, "space not found")
    if "space_type" in kw and kw["space_type"] not in SPACE_TYPES:
        raise HTTPException(422, "invalid space_type")
    await _validate_parent(session, kw.get("space_type", space.space_type),
                           kw.get("parent_space_id", space.parent_space_id), space_id)
    if "ha_area_id" in kw:
        await _validate_ha_area_unique(session, kw.get("ha_area_id"), self_id=space_id)
    if "aliases" in kw:
        space.aliases_json = _dumps(kw.pop("aliases"))
    for k, v in kw.items():
        if hasattr(Space, k) and k != "id":
            setattr(space, k, v)
    space.configuration_version += 1
    space.updated_at = utcnow()
    add_audit(session, member_id=member_id, action="space.update", target=f"space:{space_id}")
    await session.commit()
    await session.refresh(space)
    return serialize_space(space)


async def add_relation(session: AsyncSession, from_id: int, to_id: int, relation_type: str,
                       *, source: str = "manual", confidence: float | None = None,
                       verified: bool | None = None) -> dict[str, Any]:
    if relation_type not in RELATION_TYPES:
        raise HTTPException(422, "invalid relation_type")
    for sid in (from_id, to_id):
        if await session.get(Space, sid) is None:
            raise HTTPException(404, f"space {sid} not found")
    # 自动推断只产生待确认建议（D3）
    is_verified = bool(verified) if verified is not None else source == "manual"
    rel = SpaceRelation(from_space_id=from_id, to_space_id=to_id,
                        relation_type=relation_type, source=source,
                        confidence=confidence, verified=is_verified)
    session.add(rel)
    await session.commit()
    await session.refresh(rel)
    return {"id": rel.id, "from_space_id": from_id, "to_space_id": to_id,
            "relation_type": relation_type, "source": source,
            "confidence": confidence, "verified": rel.verified,
            "usable_as_authority": rel.verified}


async def sync_ha_areas(session: AsyncSession, areas: list[dict[str, Any]],
                        *, member_id: int | None = None) -> dict[str, Any]:
    """HA area 同步：改名不破坏稳定 ID；删除/合并生成冲突，不静默迁移。"""
    spaces = (await session.execute(select(Space).where(
        Space.ha_area_id.is_not(None)))).scalars().all()
    by_area = {s.ha_area_id: s for s in spaces}
    seen, renamed, conflicts = set(), [], []
    for area in areas:
        area_id, name = str(area.get("area_id") or ""), str(area.get("name") or "")
        if not area_id:
            continue
        seen.add(area_id)
        space = by_area.get(area_id)
        if space is None:
            space = Space(name=name or area_id, space_type="room", ha_area_id=area_id,
                          ha_floor_id=area.get("floor_id"))
            session.add(space)
            await session.flush()
            by_area[area_id] = space
        elif name and space.name != name:
            renamed.append({"space_id": space.id, "ha_area_id": area_id,
                            "old_name": space.name, "new_name": name})
            # 保留 Agent 名称与记忆，仅记录 HA 改名（T16）
    for area_id, space in by_area.items():
        if area_id not in seen:
            conflicts.append({"type": "ha_area_missing", "space_id": space.id,
                              "ha_area_id": area_id,
                              "action": "pending_manual_resolution"})
    add_audit(session, member_id=member_id, action="space.ha_sync",
              detail={"areas": len(seen), "renamed": len(renamed),
                      "conflicts": len(conflicts)})
    await session.commit()
    return {"synced": len(seen), "renamed": renamed, "conflicts": conflicts}


async def plan_ha_import(session: AsyncSession, areas: list[dict[str, Any]],
                         floors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """只读：算出 HA 区域/楼层导入后会新建什么、跳过什么。不写库。

    匹配只认 ha_area_id / ha_floor_id，不按名称猜测：
    - 已关联的空间一律不动，名称也不覆盖；
    - 名称相同但未关联的空间记为 name_conflict 并跳过，不静默关联、不建重复项；
    - HA 里已不存在的关联空间只列入 missing_in_ha，不删除、不停用。
    """
    spaces = (await session.execute(select(Space))).scalars().all()
    by_area = {s.ha_area_id: s for s in spaces if s.ha_area_id}
    by_floor = {s.ha_floor_id: s for s in spaces
                if s.space_type == "floor" and s.ha_floor_id}

    def _aliases(raw: Any) -> list[str]:
        return [str(item) for item in (raw or []) if str(item)]

    def _clash(name: str, space_type: str) -> Space | None:
        # 只在同类型空间里查重名：楼层与房间同名不算冲突
        for s in spaces:
            if s.name == name and s.space_type == space_type:
                return s
        return None

    floor_rows: list[dict[str, Any]] = []
    for floor in floors or []:
        floor_id = str(floor.get("floor_id") or "")
        if not floor_id:
            continue
        name = str(floor.get("name") or floor_id)
        linked = by_floor.get(floor_id)
        row: dict[str, Any] = {
            "ha_floor_id": floor_id, "name": name,
            "level": floor.get("level") if isinstance(floor.get("level"), int) else None,
            "aliases": _aliases(floor.get("aliases")),
            "status": "existing" if linked else "new",
            "space_id": linked.id if linked else None, "conflict_space_id": None,
        }
        if linked is None:
            clash = _clash(name, "floor")
            if clash is not None:
                row["status"], row["conflict_space_id"] = "name_conflict", clash.id
        floor_rows.append(row)
    floor_status = {r["ha_floor_id"]: r for r in floor_rows}

    area_rows: list[dict[str, Any]] = []
    for area in areas:
        area_id = str(area.get("area_id") or "")
        if not area_id:
            continue
        name = str(area.get("name") or area_id)
        linked = by_area.get(area_id)
        floor_id = str(area.get("floor_id") or "") or None
        floor_row = floor_status.get(floor_id or "")
        row = {
            "ha_area_id": area_id, "name": name, "ha_floor_id": floor_id,
            "floor_name": floor_row["name"] if floor_row else None,
            "floor_status": floor_row["status"] if floor_row
            else ("unknown" if floor_id else "none"),
            "aliases": _aliases(area.get("aliases")),
            "status": "existing" if linked else "new",
            "space_id": linked.id if linked else None, "conflict_space_id": None,
        }
        if linked is None:
            clash = _clash(name, "room")
            if clash is not None:
                row["status"], row["conflict_space_id"] = "name_conflict", clash.id
        area_rows.append(row)

    seen_areas = {r["ha_area_id"] for r in area_rows}
    seen_floors = {r["ha_floor_id"] for r in floor_rows}
    missing = [
        {"kind": "area", "space_id": s.id, "name": s.name, "ha_id": s.ha_area_id}
        for s in spaces if s.ha_area_id and s.ha_area_id not in seen_areas
    ] + [
        {"kind": "floor", "space_id": s.id, "name": s.name, "ha_id": s.ha_floor_id}
        for s in spaces
        if s.space_type == "floor" and s.ha_floor_id and s.ha_floor_id not in seen_floors
    ]
    statuses = [r["status"] for r in floor_rows] + [r["status"] for r in area_rows]
    return {
        "floors": floor_rows, "areas": area_rows, "missing_in_ha": missing,
        "summary": {
            "new_floors": sum(1 for r in floor_rows if r["status"] == "new"),
            "new_areas": sum(1 for r in area_rows if r["status"] == "new"),
            "existing": statuses.count("existing"),
            "name_conflicts": statuses.count("name_conflict"),
        },
    }


async def import_ha_areas(session: AsyncSession, areas: list[dict[str, Any]],
                           floors: list[dict[str, Any]] | None = None,
                           *, member_id: int | None = None) -> dict[str, Any]:
    """按 plan_ha_import 的结果新建空间：楼层 → 房间（挂到对应楼层下）。

    只新建，不修改已有空间；重复调用不会产生重复项。
    """
    plan = await plan_ha_import(session, areas, floors)
    floor_space_ids = {r["ha_floor_id"]: r["space_id"]
                       for r in plan["floors"] if r["status"] == "existing"}
    created_floors: list[dict[str, Any]] = []
    for row in plan["floors"]:
        if row["status"] != "new":
            continue
        space = Space(name=row["name"], space_type="floor", physical=True,
                      ha_floor_id=row["ha_floor_id"], aliases_json=_dumps(row["aliases"]))
        session.add(space)
        await session.flush()
        floor_space_ids[row["ha_floor_id"]] = space.id
        created_floors.append(serialize_space(space))
    created_areas: list[dict[str, Any]] = []
    for row in plan["areas"]:
        if row["status"] != "new":
            continue
        parent_id = floor_space_ids.get(row["ha_floor_id"] or "")
        space = Space(name=row["name"], space_type="room", physical=True,
                      parent_space_id=parent_id, ha_area_id=row["ha_area_id"],
                      ha_floor_id=row["ha_floor_id"], aliases_json=_dumps(row["aliases"]))
        session.add(space)
        await session.flush()
        created_areas.append(serialize_space(space))
    if created_floors or created_areas:
        add_audit(session, member_id=member_id, action="space.ha_import",
                  detail={"floors": len(created_floors), "areas": len(created_areas),
                          "skipped_existing": plan["summary"]["existing"],
                          "skipped_name_conflict": plan["summary"]["name_conflicts"]})
    await session.commit()
    return {**plan, "created": {"floors": created_floors, "areas": created_areas}}


async def upsert_placement(session: AsyncSession, *, device_id: str, entity_id: str = "",
                           physical_space_id: int | None = None,
                           management_space_id: int | None = None,
                           control_scope: list[int] | None = None,
                           observation_scope: list[int] | None = None,
                           load_type: str = "unknown", source: str = "manual",
                           confidence: float | None = None,
                           verified_by_user: bool = False) -> dict[str, Any]:
    row = (await session.execute(select(DevicePlacement).where(
        DevicePlacement.device_id == device_id,
        DevicePlacement.entity_id == entity_id))).scalars().first()
    if row is None:
        row = DevicePlacement(device_id=device_id, entity_id=entity_id)
        session.add(row)
    row.physical_space_id = physical_space_id
    row.management_space_id = management_space_id
    row.control_scope_json = _dumps(control_scope or [])
    row.observation_scope_json = _dumps(observation_scope or [])
    row.load_type, row.placement_source = load_type, source
    row.confidence, row.verified_by_user = confidence, verified_by_user
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return {"id": row.id, "device_id": device_id, "entity_id": entity_id,
            "physical_space_id": physical_space_id,
            "management_space_id": management_space_id,
            "control_scope": control_scope or [],
            "observation_scope": observation_scope or [],
            "load_type": load_type, "verified_by_user": verified_by_user}


def occupancy_state(*, positive_evidence: bool, minutes_since_activity: float | None,
                    sensors_online: bool, conflict: bool = False,
                    empty_after_minutes: float = 60) -> str:
    """占用四态：无活动≠无人，离线/冲突=unknown，永不折算 unoccupied。"""
    if conflict or not sensors_online:
        return "unknown"
    if positive_evidence:
        return "occupied"
    if minutes_since_activity is None:
        return "unknown"
    if minutes_since_activity >= empty_after_minutes:
        return "possibly_empty"  # 多信号验证规则在部署配置，未验证不报 unoccupied
    return "possibly_empty"


# ---------------- M2 环境域与能力目录 ----------------

def infer_capability(entity_id: str, load_type: str = "unknown",
                     device_class: str | None = None) -> dict[str, Any] | None:
    dc = str(device_class or "").lower()
    if entity_id.startswith("sensor."):
        # 传感器按 device_class 区分，不能一律映射成温度测量
        if dc == "temperature":
            return {"domain": "temperature", "capability_type": "temperature.measure",
                    "supported_actions": [], "risk_class": "low",
                    "requires_confirmation": True}
        if dc == "humidity":
            return {"domain": "temperature", "capability_type": "humidity.measure",
                    "supported_actions": [], "risk_class": "low",
                    "requires_confirmation": True}
        return None
    if entity_id.startswith("binary_sensor."):
        if dc in ("smoke", "gas", "moisture", "door", "window"):
            return {"domain": "safety", "capability_type": "safety.read_alarm_state",
                    "supported_actions": [], "risk_class": "low",
                    "requires_confirmation": True}
        return None
    for prefix, domain, cap_type, actions in ENTITY_CAPABILITY:
        if entity_id.startswith(prefix):
            unknown_load = load_type == "unknown" and prefix in ("switch.",)
            return {"domain": domain, "capability_type": cap_type,
                    "supported_actions": actions,
                    "risk_class": "unknown" if unknown_load else "low",
                    "requires_confirmation": True}
    if entity_id.startswith("switch."):
        return {"domain": "", "capability_type": "switch.toggle",
                "supported_actions": ["turn_on", "turn_off"],
                "risk_class": "unknown", "requires_confirmation": True}
    return None


async def register_capability(session: AsyncSession, *, device_id: str, entity_id: str = "",
                              capability_type: str | None = None, domain: str = "",
                              supported_actions: list[str] | None = None,
                              constraints: dict[str, Any] | None = None,
                              risk_class: str | None = None, load_type: str = "unknown",
                              reversible: bool = False, availability: str = "unknown",
                              space_ids: list[int] | None = None,
                              verified: bool = False,
                              device_class: str | None = None) -> dict[str, Any]:
    inferred = infer_capability(entity_id, load_type, device_class) or {}
    cap_type = capability_type or inferred.get("capability_type")
    if not cap_type:
        raise HTTPException(422, "capability_type required")
    row = (await session.execute(select(Capability).where(
        Capability.device_id == device_id,
        Capability.capability_type == cap_type))).scalars().first()
    if row is None:
        row = Capability(device_id=device_id, capability_type=cap_type)
        session.add(row)
    row.entity_id = entity_id
    row.domain = domain or inferred.get("domain", "")
    row.supported_actions_json = _dumps(supported_actions or inferred.get("supported_actions", []))
    row.constraints_json = _dumps(constraints or {})
    row.risk_class = risk_class or inferred.get("risk_class", "unknown")
    row.load_type, row.reversible, row.availability = load_type, reversible, availability
    row.requires_confirmation = row.risk_class != "low" or not reversible
    row.space_ids_json = _dumps(space_ids or [])
    row.verified_at = utcnow() if verified else row.verified_at
    row.updated_at = utcnow()
    await session.commit()
    await session.refresh(row)
    return serialize_capability(row)


def serialize_capability(c: Capability) -> dict[str, Any]:
    return {"id": c.id, "device_id": c.device_id, "entity_id": c.entity_id,
            "capability_type": c.capability_type, "domain": c.domain,
            "supported_actions": _j(c.supported_actions_json, []),
            "constraints": _j(c.constraints_json, {}), "risk_class": c.risk_class,
            "load_type": c.load_type, "reversible": c.reversible,
            "requires_confirmation": c.requires_confirmation,
            "availability": c.availability, "space_ids": _j(c.space_ids_json, []),
            "verified": c.verified_at is not None,
            "auto_controllable": c.risk_class not in ("unknown", "high")
            and c.load_type != "unknown"}


def validate_capability_params(cap: dict[str, Any], action: str,
                               params: dict[str, Any]) -> list[str]:
    errors = []
    if action not in cap.get("supported_actions", []):
        errors.append(f"action {action} not supported")
    for key, rule in (cap.get("constraints") or {}).items():
        if key in params and isinstance(rule, dict):
            value = params[key]
            if "min" in rule and value < rule["min"]:
                errors.append(f"{key} below min {rule['min']}")
            if "max" in rule and value > rule["max"]:
                errors.append(f"{key} above max {rule['max']}")
    return errors


async def sync_capabilities_from_adapter(session: AsyncSession, adapter: Any) -> dict[str, int]:
    """从 HA 当前状态/注册表同步能力目录（生产写入方），只登记已知设备类型。

    显式设备域（light/cover/climate 等）视为已知负载；switch 保持 unknown 负载，
    未知负载仍按 T04/D13 禁止自动控制。空间归属按 HA area → Space.ha_area_id 映射。
    """
    states_map: dict[str, dict[str, Any]] = {}
    cache = getattr(adapter, "cache", None)
    snapshot = getattr(cache, "snapshot", None)
    if callable(snapshot):
        try:
            states_map = await snapshot()
        except Exception:  # noqa: BLE001 - 缓存不可用时退回 REST
            states_map = {}
    if not states_map:
        rest = getattr(adapter, "rest", None)
        if rest is not None:
            try:
                rows = await rest.get_states()
            except Exception:  # noqa: BLE001 - HA 不可用时不写能力
                rows = []
            states_map = {str(row.get("entity_id") or ""): row for row in rows}
    if not states_map:
        return {"scanned": 0, "registered": 0}
    registry = getattr(adapter, "registry", None)
    device_of = getattr(registry, "device_of", None)
    area_of = getattr(registry, "area_of", None)
    spaces = (await session.execute(
        select(Space).where(Space.ha_area_id.is_not(None)))).scalars().all()
    space_by_area = {str(s.ha_area_id): s.id for s in spaces if s.ha_area_id}
    known_domains = {"light", "climate", "cover", "fan", "humidifier", "media_player"}
    reversible_types = {
        "light.toggle", "light.set_brightness", "cover.open", "cover.close",
        "air.ventilate", "air.purify", "air.humidify", "air.dehumidify",
        "media.play", "temperature.set_target",
    }
    registered = 0
    for entity_id, state in states_map.items():
        attrs = (state or {}).get("attributes") or {}
        inferred = infer_capability(
            entity_id, device_class=attrs.get("device_class"))
        if inferred is None:
            continue
        ha_domain = entity_id.split(".", 1)[0]
        load_type = "known" if ha_domain in known_domains else "unknown"
        try:
            device_id = str(device_of(entity_id) or entity_id) if callable(device_of) else entity_id
            area_id = str(area_of(entity_id) or "") if callable(area_of) else ""
        except Exception:  # noqa: BLE001 - 注册表异常按无归属
            device_id, area_id = entity_id, ""
        availability = (
            "unavailable"
            if str((state or {}).get("state") or "").lower() in ("unavailable", "unknown")
            else "available"
        )
        await register_capability(
            session, device_id=device_id, entity_id=entity_id,
            capability_type=inferred["capability_type"],
            domain=inferred.get("domain", ""),
            supported_actions=inferred.get("supported_actions", []),
            risk_class=inferred.get("risk_class", "low"),
            load_type=load_type,
            reversible=inferred["capability_type"] in reversible_types,
            availability=availability,
            space_ids=[space_by_area[area_id]] if area_id in space_by_area else [],
            device_class=attrs.get("device_class"),
        )
        registered += 1
    return {"scanned": len(states_map), "registered": registered}


async def match_capabilities(session: AsyncSession, *, capability_type: str,
                             space_id: int | None = None,
                             allow_unknown_load: bool = False) -> list[dict[str, Any]]:
    rows = (await session.execute(select(Capability).where(
        Capability.capability_type == capability_type))).scalars().all()
    out = []
    for row in rows:
        cap = serialize_capability(row)
        if space_id is not None and cap["space_ids"] and space_id not in cap["space_ids"]:
            continue
        if cap["availability"] in ("unavailable", "offline"):
            continue
        # 未知负载默认禁止主动自动控制（T04/D13）
        cap["candidate"] = allow_unknown_load or cap["auto_controllable"]
        cap["blocked_reason"] = None if cap["candidate"] else "unknown_load_or_high_risk"
        out.append(cap)
    return out


def observation_quality(metric: str, value: Any, observed_at: datetime | None,
                        now: datetime | None = None) -> str:
    if value is None or str(value).lower() in ("unknown", "unavailable", ""):
        return "invalid"
    now = now or utcnow()
    if observed_at is not None:
        ttl = METRIC_TTL_SECONDS.get(metric, 900)
        if (now - observed_at).total_seconds() > ttl:
            return "stale"
    return "valid"


# ---------------- M3 目标管理与影子评估 ----------------

async def create_goal(session: AsyncSession, *, space_id: int, domain: str, metric: str,
                      member_id: int | None = None, **kw: Any) -> dict[str, Any]:
    if domain not in DOMAINS:
        raise HTTPException(422, f"invalid domain {domain}")
    if await session.get(Space, space_id) is None:
        raise HTTPException(404, "space not found")
    goal = EnvironmentGoal(
        space_id=space_id, domain=domain, metric=metric, created_by=member_id,
        target_value=kw.get("target_value"), target_min=kw.get("target_min"),
        target_max=kw.get("target_max"), deadband=float(kw.get("deadband") or 0),
        priority=int(kw.get("priority") or 50),
        applicable_activity_json=_dumps(kw.get("applicable_activity") or []),
        applicable_time_windows_json=_dumps(kw.get("applicable_time_windows") or []),
        member_scope_json=_dumps(kw.get("member_scope") or []),
        source=kw.get("source") or "explicit_user",
        # 推断建议不能自动生效（D7）
        approval_status="approved" if (kw.get("source") or "explicit_user") != "inferred_suggestion"
        else "pending",
        expires_at=kw.get("expires_at"))
    session.add(goal)
    await session.flush()
    add_audit(session, member_id=member_id, action="environment.goal_create",
              target=f"space:{space_id}", detail={"domain": domain, "metric": metric})
    await session.commit()
    await session.refresh(goal)
    return serialize_goal(goal)


async def decide_goal_approval(session: AsyncSession, space_id: int, goal_id: int,
                               approve: bool, *, member_id: int | None = None
                               ) -> dict[str, Any]:
    """确认或拒绝推断产生的待确认目标（显式目标不需要）。"""
    goal = await session.get(EnvironmentGoal, goal_id)
    if goal is None or goal.space_id != space_id:
        raise HTTPException(404, "goal not found")
    if goal.approval_status != "pending":
        raise HTTPException(422, "goal is not pending approval")
    goal.approval_status = "approved" if approve else "rejected"
    goal.version += 1
    goal.updated_at = utcnow()
    add_audit(session, member_id=member_id,
              action="environment.goal_approve" if approve else "environment.goal_reject",
              target=f"space:{space_id}",
              detail={"goal_id": goal_id, "domain": goal.domain})
    await session.commit()
    await session.refresh(goal)
    return serialize_goal(goal)


def serialize_goal(g: EnvironmentGoal) -> dict[str, Any]:
    return {"id": g.id, "space_id": g.space_id, "domain": g.domain, "metric": g.metric,
            "target_value": g.target_value, "target_min": g.target_min,
            "target_max": g.target_max, "deadband": g.deadband, "priority": g.priority,
            "source": g.source, "approval_status": g.approval_status,
            "member_scope": _j(g.member_scope_json, []),
            "applicable_activity": _j(g.applicable_activity_json, []),
            "applicable_time_windows": _j(g.applicable_time_windows_json, []),
            "expires_at": g.expires_at.isoformat() if g.expires_at else None,
            "version": g.version}


def calculate_gap(observed: float | None, goal: dict[str, Any]) -> dict[str, Any]:
    """纯函数差距计算：范围+死区防振荡（T26）。"""
    if observed is None:
        return {"status": "unknown", "gap": None, "direction": None}
    lo, hi, dead = goal.get("target_min"), goal.get("target_max"), goal.get("deadband") or 0
    if lo is None and hi is None and goal.get("target_value") is not None:
        lo = hi = goal["target_value"]
    if lo is not None and observed < lo - dead:
        return {"status": "below", "gap": round(lo - observed, 3), "direction": "increase"}
    if hi is not None and observed > hi + dead:
        return {"status": "above", "gap": round(observed - hi, 3), "direction": "decrease"}
    return {"status": "within", "gap": 0.0, "direction": None}


def _goal_applies(goal: dict[str, Any], *, now: datetime,
                  activity: str | None = None,
                  member_id: int | None = None) -> bool:
    """目标适用性：时段、活动、成员范围任一不匹配则不生效。"""
    windows = goal.get("applicable_time_windows") or []
    if windows and not _in_time_window(windows, now):
        return False
    activities = goal.get("applicable_activity") or []
    if activities and activity is not None and activity not in activities:
        return False
    if activities and activity is None:
        return False
    scope = goal.get("member_scope") or []
    if scope:
        if member_id is None:
            return False
        if str(member_id) not in {str(item) for item in scope}:
            return False
    return True


async def resolve_active_goals(session: AsyncSession, space_id: int, domain: str,
                               *, now: datetime | None = None,
                               profile_hint: dict[str, Any] | None = None,
                               activity: str | None = None,
                               member_id: int | None = None) -> dict[str, Any]:
    """目标=显式边界优先；画像只是学习偏好，冲突时目标赢并说明。
    目标可带时段/活动/成员范围，任一条件不满足就不生效。"""
    now = now or utcnow()
    rows = (await session.execute(select(EnvironmentGoal).where(
        EnvironmentGoal.space_id == space_id, EnvironmentGoal.domain == domain,
        EnvironmentGoal.approval_status == "approved"))).scalars().all()
    active = [serialize_goal(g) for g in rows
              if (g.expires_at is None or g.expires_at > now)
              and _goal_applies(serialize_goal(g), now=now,
                                activity=activity, member_id=member_id)]
    active.sort(key=lambda g: -g["priority"])
    return {"goals": active, "profile_hint": profile_hint,
            "precedence": "explicit_goal_over_profile" if active else "profile_hint_only",
            "profile_can_authorize": False}


async def assess_domain(session: AsyncSession, space_id: int, domain: str,
                        observations: dict[str, dict[str, Any]] | None = None,
                        *, now: datetime | None = None, shadow: bool = True,
                        profile_hint: dict[str, Any] | None = None,
                        activity: str | None = None,
                        member_id: int | None = None) -> dict[str, Any]:
    """六域统一评估；温度域完整闭环，其余五域框架+差距计算。影子只算不执行。"""
    if domain not in DOMAINS:
        raise HTTPException(422, f"invalid domain {domain}")
    now = now or utcnow()
    observations = observations or {}
    obs_rows = [
        {"metric": metric, "value": obs.get("value"),
         "quality": observation_quality(metric, obs.get("value"), obs.get("observed_at"), now),
         "observed_at": (obs["observed_at"].isoformat()
                         if isinstance(obs.get("observed_at"), datetime) else None),
         "unit": obs.get("unit"), "entity_id": obs.get("entity_id")}
        for metric, obs in observations.items() if isinstance(obs, dict)
    ]
    resolved = await resolve_active_goals(session, space_id, domain, now=now,
                                          profile_hint=profile_hint,
                                          activity=activity, member_id=member_id)
    goals = resolved["goals"]
    if not observations and not goals:
        return {"space_id": space_id, "domain": domain, "status": "not_configured",
                "shadow": shadow, "gaps": [], "candidates": [], "observations": [],
                "explanation": "未配置传感器或目标，不虚构状态"}
    gaps, candidates = [], []
    for goal in goals:
        obs = observations.get(goal["metric"]) or {}
        quality = observation_quality(goal["metric"], obs.get("value"),
                                      obs.get("observed_at"), now)
        if quality != "valid":
            gaps.append({"metric": goal["metric"], "status": quality, "gap": None,
                         "direction": None, "goal_id": goal["id"]})
            continue
        gap = calculate_gap(float(obs["value"]), goal)
        target_value = _goal_target_value(goal, gap["direction"])
        gap.update({"metric": goal["metric"], "goal_id": goal["id"],
                    "observed": obs["value"], "target_value": target_value})
        gaps.append(gap)
        if gap["status"] in ("below", "above") and domain != "safety":
            for cap_type in DOMAINS[domain]["capabilities"]:
                if not _capability_relevant(domain, goal["metric"],
                                            gap["direction"], cap_type):
                    continue
                for cap in await match_capabilities(session, capability_type=cap_type,
                                                    space_id=space_id):
                    if cap["candidate"]:
                        candidates.append({
                            "capability_id": cap["id"], "entity_id": cap["entity_id"],
                            "capability_type": cap_type, "direction": gap["direction"],
                            "metric": goal["metric"], "goal_id": goal["id"],
                            "target_value": target_value,
                            "risk_class": cap["risk_class"],
                            "requires_confirmation": True,
                            "side_effects": "affects_space_members"})
    explanation = ("影子评估：只算差距与候选，不执行" if shadow
                   else "确认式管理：候选须经 Proposal 确认")
    result = {"space_id": space_id, "domain": domain, "status": "assessed",
              "shadow": shadow, "gaps": gaps, "candidates": candidates,
              "observations": obs_rows,
              "precedence": resolved["precedence"], "explanation": explanation}
    if shadow:
        session.add(ShadowAssessment(
            space_id=space_id, domain=domain,
            metric=gaps[0]["metric"] if gaps else "",
            observed_value=(float(gaps[0]["observed"])
                            if gaps and gaps[0].get("observed") is not None else None),
            gap_json=_dumps(gaps), candidates_json=_dumps(candidates),
            explanation=explanation))
        await session.commit()
    return result


async def shadow_stats(session: AsyncSession, space_id: int | None = None) -> dict[str, Any]:
    q = select(ShadowAssessment)
    if space_id is not None:
        q = q.where(ShadowAssessment.space_id == space_id)
    rows = (await session.execute(q)).scalars().all()
    matched = [r for r in rows if r.matched_manual is not None]
    return {"assessments": len(rows),
            "with_candidates": sum(1 for r in rows if _j(r.candidates_json, [])),
            "manual_match_rate": (round(sum(1 for r in matched if r.matched_manual)
                                        / len(matched), 4) if matched else None)}


async def space_environment_summary(session: AsyncSession, space_id: int,
                                    observations: dict[str, Any] | None = None
                                    ) -> dict[str, Any]:
    if await session.get(Space, space_id) is None:
        raise HTTPException(404, "space not found")
    domains = {}
    for domain in DOMAINS:
        obs = (observations or {}).get(domain)
        domains[domain] = await assess_domain(session, space_id, domain, obs, shadow=False)
    return {"space_id": space_id, "domains": domains,
            "scene_domain_map": SCENE_DOMAIN_MAP}


# ---------------- M4 确认式主动管理 ----------------

def _goal_target_value(goal: dict[str, Any], direction: str | None) -> float | None:
    if direction == "increase":
        value = goal.get("target_min")
        return float(value) if value is not None else (
            float(goal["target_value"]) if goal.get("target_value") is not None else None)
    if direction == "decrease":
        value = goal.get("target_max")
        return float(value) if value is not None else (
            float(goal["target_value"]) if goal.get("target_value") is not None else None)
    value = goal.get("target_value")
    return float(value) if value is not None else None


def _capability_relevant(domain: str, metric: str, direction: str | None,
                         cap_type: str) -> bool:
    if cap_type == "temperature.measure":
        return False
    if domain == "temperature":
        return cap_type == "temperature.set_target"
    if domain == "air":
        if metric == "humidity":
            wanted = "air.humidify" if direction == "increase" else "air.dehumidify"
            return cap_type == wanted
        return cap_type in ("air.ventilate", "air.purify")
    if domain == "light":
        return cap_type in ("light.toggle", "light.set_brightness",
                            "cover.open", "cover.close")
    if domain == "sound":
        return cap_type in ("sound.set_volume", "media.play")
    if domain == "entertainment":
        return cap_type in ("media.play", "media.pause")
    return False


def build_environment_action(capability: dict[str, Any], *, direction: str | None,
                             target_value: float | None = None,
                             goal_id: int | None = None) -> dict[str, Any] | None:
    """把候选能力翻译成可执行的设备动作：保留方向、目标值和目标状态。

    无法确定动作方向/参数的能力返回 None，宁可不生成候选动作，也不发无效 turn_on。
    """
    entity = str(capability.get("entity_id") or "")
    ha_domain = entity.split(".", 1)[0] if "." in entity else ""
    cap_type = str(capability.get("capability_type") or "")
    service: str | None = None
    data: dict[str, Any] = {}
    target_state: str | None = None
    if cap_type == "temperature.set_target":
        if target_value is None:
            return None
        service, data = "set_temperature", {"temperature": float(target_value)}
    elif cap_type in ("light.toggle", "light.set_brightness"):
        service = "turn_on" if direction == "increase" else "turn_off"
        target_state = "on" if service == "turn_on" else "off"
    elif cap_type == "cover.open":
        service = "open_cover" if direction == "increase" else "close_cover"
        target_state = "open" if service == "open_cover" else "closed"
    elif cap_type == "cover.close":
        service = "close_cover" if direction == "decrease" else "open_cover"
        target_state = "closed" if service == "close_cover" else "open"
    elif cap_type in ("air.ventilate", "air.purify", "air.humidify", "air.dehumidify"):
        service, target_state = "turn_on", "on"
    elif cap_type in ("media.play", "media.pause"):
        # 媒体域只有播放/暂停，方向交给待确认卡片由人决定，不在这里猜
        return None
    else:
        return None
    if not ha_domain or not service:
        return None
    action: dict[str, Any] = {
        "entity_id": entity, "domain": ha_domain, "service": service, "data": data,
        "item_id": f"cap:{capability.get('capability_id')}",
        "capability_type": cap_type, "direction": direction,
    }
    if target_state:
        action["target_state"] = target_state
    if target_value is not None:
        action["target_value"] = target_value
    if goal_id is not None:
        action["goal_id"] = goal_id
    return action


async def create_environment_proposal(session: AsyncSession, proposal_service: Any, *,
                                      space_id: int, domain: str,
                                      observations: dict[str, Any],
                                      member_id: int | None,
                                      selected_candidate_ids: list[int] | None = None,
                                      activity: str | None = None
                                      ) -> dict[str, Any]:
    """差距→Proposal：逐项动作、L2b 确认、超时不执行；确认走既有审批链。"""
    assessment = await assess_domain(session, space_id, domain, observations,
                                      shadow=False, activity=activity,
                                      member_id=member_id)
    candidates = assessment["candidates"]
    if selected_candidate_ids is not None:
        candidates = [c for c in candidates if c["capability_id"] in selected_candidate_ids]
    if not candidates:
        return {"created": False, "reason": "no_candidate", "assessment": assessment}
    actions = []
    for c in candidates:
        action = build_environment_action(
            c, direction=c.get("direction"), target_value=c.get("target_value"),
            goal_id=c.get("goal_id"))
        if action is not None:
            actions.append(action)
    if not actions:
        return {"created": False, "reason": "no_actionable_candidate",
                "assessment": assessment}
    proposal, outcome = await proposal_service.create(
        entity_id=actions[0]["entity_id"] or f"space:{space_id}",
        event_type=f"environment.{domain}", actions=actions,
        thought=assessment["explanation"],
        suggestion=f"{domain} 环境差距调节（逐项确认）",
        risk_level="medium", risk_source="environment_goal",
        trace_id=f"env-{space_id}-{domain}", member_id=member_id,
        source="environment", grade="L2b", timeout_default="skip",
        context={"space_id": space_id, "domain": domain, "gaps": assessment["gaps"]})
    return {"created": outcome == "created", "outcome": outcome,
            "proposal": proposal, "assessment": assessment}


# ---------------- M5 受限策略与跨空间协调 ----------------

async def create_policy(session: AsyncSession, *, member: Member, name: str = "",
                        source: str = "user", **kw: Any) -> dict[str, Any]:
    if source != "user":
        raise HTTPException(422, "policy can only be created by user, not learning/llm")
    policy = EnvironmentPolicy(
        name=name, created_by=member.id, source="user",
        space_ids_json=_dumps(kw.get("space_ids") or []),
        domains_json=_dumps(kw.get("domains") or []),
        capability_types_json=_dumps(kw.get("capability_types") or []),
        allowed_actions_json=_dumps(kw.get("allowed_actions") or []),
        thresholds_json=_dumps(kw.get("thresholds") or {}),
        time_windows_json=_dumps(kw.get("time_windows") or []),
        max_frequency_per_day=int(kw.get("max_frequency_per_day") or 0),
        expires_at=kw.get("expires_at"))
    session.add(policy)
    await session.flush()
    add_audit(session, member_id=member.id, action="policy.create",
              target=f"policy:{policy.id}")
    await session.commit()
    await session.refresh(policy)
    return serialize_policy(policy)


def serialize_policy(p: EnvironmentPolicy) -> dict[str, Any]:
    return {"id": p.id, "name": p.name, "created_by": p.created_by, "source": p.source,
            "space_ids": _j(p.space_ids_json, []), "domains": _j(p.domains_json, []),
            "capability_types": _j(p.capability_types_json, []),
            "allowed_actions": _j(p.allowed_actions_json, []),
            "time_windows": _j(p.time_windows_json, []),
            "max_frequency_per_day": p.max_frequency_per_day, "status": p.status,
            "expires_at": p.expires_at.isoformat() if p.expires_at else None,
            "version": p.version}


async def set_policy_status(session: AsyncSession, policy_id: int, status: str,
                            *, member_id: int | None = None) -> dict[str, Any]:
    if status not in ("active", "paused", "revoked"):
        raise HTTPException(422, "invalid policy status")
    policy = await session.get(EnvironmentPolicy, policy_id)
    if policy is None:
        raise HTTPException(404, "policy not found")
    policy.status, policy.version, policy.updated_at = status, policy.version + 1, utcnow()
    add_audit(session, member_id=member_id, action=f"policy.{status}",
              target=f"policy:{policy_id}")
    await session.commit()
    await session.refresh(policy)
    return serialize_policy(policy)


def _in_time_window(windows: list[str], now: datetime) -> bool:
    if not windows:
        return True
    hhmm = now.strftime("%H:%M")
    for w in windows:
        if "-" in w:
            start, end = w.split("-", 1)
            if start <= end and start <= hhmm <= end:
                return True
            if start > end and (hhmm >= start or hhmm <= end):
                return True
    return False


def evaluate_policy(policy: dict[str, Any], *, space_id: int, domain: str,
                    capability_type: str, action: str,
                    now: datetime | None = None, used_today: int = 0,
                    risk_class: str = "low", load_type: str = "known") -> dict[str, Any]:
    """受限策略判定：白名单+时段+频率+硬规则，模型不能扩大边界。"""
    now = now or utcnow()
    reasons = []
    if policy["status"] != "active":
        reasons.append(f"policy_{policy['status']}")
    if policy.get("expires_at") and policy["expires_at"] <= now.isoformat():
        reasons.append("policy_expired")
    if policy["space_ids"] and space_id not in policy["space_ids"]:
        reasons.append("space_not_in_policy")
    if policy["domains"] and domain not in policy["domains"]:
        reasons.append("domain_not_in_policy")
    if policy["capability_types"] and capability_type not in policy["capability_types"]:
        reasons.append("capability_not_in_policy")
    if policy["allowed_actions"] and action not in policy["allowed_actions"]:
        reasons.append("action_not_in_policy")
    if not _in_time_window(policy["time_windows"], now):
        reasons.append("outside_time_window")
    if policy["max_frequency_per_day"] and used_today >= policy["max_frequency_per_day"]:
        reasons.append("frequency_limit")
    if risk_class in ("unknown", "high") or load_type == "unknown":
        reasons.append("hard_rule_unknown_or_high_risk")
    if domain == "safety":
        reasons.append("safety_domain_no_auto_control")
    return {"allowed": not reasons, "reasons": reasons}


def coordinate_members(preferences: list[dict[str, Any]]) -> dict[str, Any]:
    """多成员协调（6.4）：明确请求优先；数值折中范围；冲突明显则询问。"""
    explicit = [p for p in preferences if p.get("explicit")]
    pool = explicit or preferences
    values = [float(p["value"]) for p in pool if p.get("value") is not None]
    if not values:
        return {"decision": "ask", "reason": "no_preference"}
    spread = max(values) - min(values)
    if spread > 4:  # 明显冲突不擅自裁决
        return {"decision": "ask", "reason": "member_conflict", "values": values}
    return {"decision": "compromise", "target_min": min(values),
            "target_max": max(values),
            "target": round(sum(values) / len(values), 2),
            "basis": "explicit" if explicit else "profile"}


def coordinate_cross_space(requests: list[dict[str, Any]]) -> dict[str, Any]:
    """跨空间协调：同设备竞争按优先级互斥；评估全部影响空间，不扩大权限。"""
    by_device: dict[str, list[dict[str, Any]]] = {}
    for r in requests:
        by_device.setdefault(str(r.get("device_id")), []).append(r)
    decisions, conflicts = [], []
    for device_id, reqs in by_device.items():
        reqs_sorted = sorted(reqs, key=lambda r: -int(r.get("priority") or 0))
        winner = reqs_sorted[0]
        affected = sorted({s for r in reqs for s in (r.get("affected_space_ids") or [])})
        decisions.append({"device_id": device_id, "winner_space_id": winner.get("space_id"),
                          "affected_space_ids": affected,
                          "requires_per_action_authorization": True})
        if len(reqs) > 1:
            conflicts.append({"device_id": device_id,
                              "contenders": [r.get("space_id") for r in reqs],
                              "resolution": "priority_mutex"})
    return {"decisions": decisions, "conflicts": conflicts,
            "permission_expanded": False}


# ---------------- M6 长期学习与生态扩展 ----------------

def learning_isolation_check(target: str) -> dict[str, Any]:
    """学习与授权隔离：学习不能改策略/风险/允许动作。"""
    allowed = target not in LEARNING_FORBIDDEN_TARGETS
    return {"target": target, "learning_may_modify": allowed,
            "reason": None if allowed else "authorization_isolation"}


async def register_skill(session: AsyncSession, *, skill_key: str, name: str = "",
                         permissions: list[str] | None = None,
                         domains: list[str] | None = None,
                         member_id: int | None = None) -> dict[str, Any]:
    perms = permissions or ["read_state"]
    bad = [p for p in perms if p not in SKILL_ALLOWED_PERMISSIONS]
    if bad:
        raise HTTPException(422, f"skill permissions not allowed: {bad}")
    row = (await session.execute(select(SkillRegistration).where(
        SkillRegistration.skill_key == skill_key))).scalars().first()
    if row is None:
        row = SkillRegistration(skill_key=skill_key, created_by=member_id)
        session.add(row)
    row.name, row.permissions_json = name, _dumps(perms)
    row.domains_json, row.updated_at = _dumps(domains or []), utcnow()
    await session.commit()
    await session.refresh(row)
    return {"id": row.id, "skill_key": skill_key, "name": name,
            "permissions": perms, "domains": domains or [], "enabled": row.enabled,
            "execution_path": "proposal_action_guard_only"}


def validate_skill_request(skill: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Skill 只能提交结构化请求；注入指令/直控 HA 一律拒绝（T24）。"""
    if not skill.get("enabled"):
        return {"accepted": False, "reason": "skill_disabled"}
    if request.get("direct_ha_call") or request.get("service"):
        return {"accepted": False, "reason": "direct_execution_forbidden"}
    if "submit_proposal" not in skill.get("permissions", []):
        return {"accepted": False, "reason": "missing_submit_proposal_permission"}
    actions = request.get("candidate_actions") or []
    if not actions or not all(isinstance(a, dict) and a.get("capability_id") for a in actions):
        return {"accepted": False, "reason": "invalid_structured_plan"}
    return {"accepted": True, "route": "proposal_action_guard",
            "requires_confirmation": True}


async def export_member_data(session: AsyncSession, member_id: int) -> dict[str, Any]:
    member = await session.get(Member, member_id)
    if member is None:
        raise HTTPException(404, "member not found")
    prefs = (await session.execute(select(MemberPreference).where(
        MemberPreference.member_id == member_id))).scalars().all()
    memberships = (await session.execute(select(SpaceMembership).where(
        SpaceMembership.member_id == member_id))).scalars().all()
    return {"member": {"id": member.id, "display_name": member.display_name,
                       "relation": member.relation, "age_group": member.age_group},
            "preferences": [{"key": p.key, "value": p.value, "category": p.category,
                             "evidence_count": p.evidence_count} for p in prefs],
            "space_memberships": [{"space_id": m.space_id,
                                   "relation_type": m.relation_type,
                                   "access_level": m.access_level} for m in memberships]}


async def delete_member_profile(session: AsyncSession, member_id: int,
                                *, actor_id: int | None = None) -> dict[str, Any]:
    """隐私删除：清理该成员的全部个人数据并审计（备份按到期策略）。

    覆盖：偏好、反馈、空间成员关系、抑制标记、会话与消息、RAG 私有知识/候选、
    提案记录、定时任务与执行记录；保留审计日志与账号本身。
    """
    counts: dict[str, int] = {}
    session_ids = list((await session.scalars(
        select(ChatSession.id).where(ChatSession.member_id == member_id))).all())
    if session_ids:
        result = await session.execute(
            delete(ChatMessage).where(ChatMessage.session_id.in_(session_ids)))
        counts["chat_messages"] = int(result.rowcount or 0)
    result = await session.execute(
        delete(ChatSession).where(ChatSession.member_id == member_id))
    counts["chat_sessions"] = int(result.rowcount or 0)

    task_ids = list((await session.scalars(
        select(ScheduledTask.id).where(ScheduledTask.member_id == member_id))).all())
    if task_ids:
        result = await session.execute(
            delete(ScheduledRun).where(ScheduledRun.task_id.in_(task_ids)))
        counts["scheduled_runs"] = int(result.rowcount or 0)
    result = await session.execute(
        delete(ScheduledTask).where(ScheduledTask.member_id == member_id))
    counts["scheduled_tasks"] = int(result.rowcount or 0)

    for model, name in (
        (MemberPreference, "preferences"),
        (UserFeedback, "feedback"),
        (SpaceMembership, "space_memberships"),
        (HabitSuppression, "habit_suppressions"),
        (RagCandidate, "rag_candidates"),
        (RagKnowledge, "rag_knowledge"),
        (Proposal, "proposals"),
    ):
        result = await session.execute(delete(model).where(model.member_id == member_id))
        counts[name] = int(result.rowcount or 0)

    # 技能注册是共享注册表，只解除归属，不删除技能定义
    result = await session.execute(
        SkillRegistration.__table__.update()
        .where(SkillRegistration.created_by == member_id)
        .values(created_by=None))
    counts["skills_detached"] = int(result.rowcount or 0)

    add_audit(session, member_id=actor_id, action="privacy.delete_profile",
              target=f"member:{member_id}", detail=counts)
    await session.commit()
    return {"member_id": member_id, "deleted": counts,
            "backup_policy": "expires_per_retention_schedule"}


def derive_space_occupancy(space: Space, states: list[dict[str, Any]],
                           area_of: Any = None, *,
                           now: datetime | None = None) -> dict[str, Any]:
    """从 HA 状态推断空间占用状态（只读，无可信信号时 unknown，不虚构无人）。

    以区域内 motion/occupancy/presence 二进制传感器为活动证据：
    最近 5 分钟内为 occupied；超过 empty_after_minutes 无活动为 possibly_empty；
    超过 stale 时间无任何传感器更新视为离线 -> unknown。
    """
    current = now or utcnow()
    area_id = str(getattr(space, "ha_area_id", "") or "")
    prefix = str(getattr(space, "entity_prefix", "") or "")
    motion_states: list[dict[str, Any]] = []
    sensors_seen = 0
    for state in states or []:
        entity_id = str(state.get("entity_id") or "")
        if not entity_id.startswith("binary_sensor."):
            continue
        attrs = state.get("attributes") or {}
        device_class = str(attrs.get("device_class") or "").lower()
        if device_class not in ("motion", "occupancy", "presence", "moving"):
            continue
        matched = False
        if area_id and callable(area_of):
            try:
                matched = str(area_of(entity_id) or "") == area_id
            except Exception:  # noqa: BLE001 - 区域解析失败按未匹配
                matched = False
        if not matched and prefix and entity_id.startswith(prefix):
            matched = True
        if not matched:
            continue
        sensors_seen += 1
        motion_states.append(state)
    if not motion_states:
        return {"occupancy": "unknown", "sensors_seen": 0,
                "note": "无可信占用传感器，不推断无人"}
    last_activity: datetime | None = None
    positive = False
    for state in motion_states:
        if str(state.get("state") or "").lower() == "on":
            positive = True
        raw_ts = state.get("last_changed") or state.get("last_updated")
        if isinstance(raw_ts, str) and raw_ts:
            try:
                parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
                if last_activity is None or parsed > last_activity:
                    last_activity = parsed
            except ValueError:
                continue
    minutes_since = None
    if last_activity is not None:
        minutes_since = max(0.0, (current - last_activity).total_seconds() / 60.0)
    if positive and minutes_since is not None and minutes_since > 60:
        positive = False
    sensors_online = any(
        str(state.get("state") or "").lower() not in ("unavailable", "unknown")
        for state in motion_states)
    occupancy = occupancy_state(
        positive_evidence=positive, minutes_since_activity=minutes_since,
        sensors_online=sensors_online)
    return {"occupancy": occupancy, "sensors_seen": sensors_seen,
            "minutes_since_activity": round(minutes_since, 1)
            if minutes_since is not None else None,
            "note": "基于区域内占用传感器的保守推断"}


async def lifecycle_cleanup(session: AsyncSession, *, now: datetime | None = None,
                            shadow_retention_days: int = 180) -> dict[str, Any]:
    now = now or utcnow()
    cutoff = now - timedelta(days=shadow_retention_days)
    result = await session.execute(delete(ShadowAssessment).where(
        ShadowAssessment.created_at < cutoff))
    expired_policies = (await session.execute(select(EnvironmentPolicy).where(
        EnvironmentPolicy.status == "active",
        EnvironmentPolicy.expires_at.is_not(None),
        EnvironmentPolicy.expires_at <= now))).scalars().all()
    for p in expired_policies:
        p.status = "expired"
    await session.commit()
    return {"shadow_deleted": int(result.rowcount or 0),
            "policies_expired": len(expired_policies)}


async def environment_report(session: AsyncSession, *, days: int = 30) -> dict[str, Any]:
    since = utcnow() - timedelta(days=days)
    rows = (await session.execute(select(ShadowAssessment).where(
        ShadowAssessment.created_at >= since))).scalars().all()
    by_domain: dict[str, int] = {}
    for r in rows:
        by_domain[r.domain] = by_domain.get(r.domain, 0) + 1
    return {"days": days, "shadow_assessments": len(rows), "by_domain": by_domain,
            "note": "趋势报告基于影子评估，不含未验证真机结论"}
