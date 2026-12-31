"""V2.3 第 15 章 API：空间/环境/能力/成员/策略。无绕过 ActionGuard 的代理。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import spatial
from app.api.deps import AdminUser, CurrentUser, DbSession, HADep
from app.db.models import Capability, EnvironmentGoal, EnvironmentPolicy, Member, Space
from app.ha.adapter import HAAdapter
from app.ha.client_rest import HAClientError
from app.services.space_observations import collect_space_observations

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api", tags=["spatial-v23"])


class SpaceIn(BaseModel):
    name: str
    space_type: str = "room"
    parent_space_id: int | None = None
    aliases: list[str] = Field(default_factory=list)
    room_type: str = "normal"
    privacy_level: str = "normal"
    usage_type: str = ""
    ha_area_id: str | None = None
    ha_floor_id: str | None = None


class GoalIn(BaseModel):
    domain: str
    metric: str
    target_value: float | None = None
    target_min: float | None = None
    target_max: float | None = None
    deadband: float = 0
    priority: int = 50
    source: str = "explicit_user"
    applicable_activity: list[str] = Field(default_factory=list)
    applicable_time_windows: list[str] = Field(default_factory=list)
    member_scope: list[int] = Field(default_factory=list)
    expires_at: datetime | None = None


class PolicyIn(BaseModel):
    name: str = ""
    space_ids: list[int] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)
    capability_types: list[str] = Field(default_factory=list)
    allowed_actions: list[str] = Field(default_factory=list)
    time_windows: list[str] = Field(default_factory=list)
    max_frequency_per_day: int = 0
    expires_at: datetime | None = None


@router.get("/spaces")
async def list_spaces(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    rows = (await session.execute(select(Space).order_by(Space.id))).scalars().all()
    return {"items": [spatial.serialize_space(s) for s in rows]}


@router.post("/spaces")
async def create_space(payload: SpaceIn, user: AdminUser, session: DbSession) -> dict[str, Any]:
    return await spatial.create_space(session, member_id=user.id, **payload.model_dump())


async def _ha_areas(adapter: HAAdapter) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        return await adapter.list_areas_and_floors()
    except HAClientError as exc:
        raise HTTPException(503, f"无法从 Home Assistant 读取区域：{exc}") from exc
    except Exception as exc:  # noqa: BLE001 - HA 命令超时/失败一律按不可用处理，不返回半份数据
        raise HTTPException(503, f"无法从 Home Assistant 读取区域：{exc}") from exc


@router.get("/spaces/ha-import/preview")
async def ha_import_preview(user: AdminUser, session: DbSession,
                            adapter: HADep) -> dict[str, Any]:
    """只读预览：导入会新建哪些空间、跳过哪些。不写库。"""
    areas, floors = await _ha_areas(adapter)
    return await spatial.plan_ha_import(session, areas, floors)


@router.post("/spaces/ha-import")
async def ha_import(user: AdminUser, session: DbSession,
                    adapter: HADep) -> dict[str, Any]:
    """从 HA 区域/楼层导入空间：只新建未关联的，已有空间不改名、不移动、不删除。"""
    areas, floors = await _ha_areas(adapter)
    return await spatial.import_ha_areas(session, areas, floors, member_id=user.id)


class SpacePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    space_type: str | None = None
    parent_space_id: int | None = None
    aliases: list[str] | None = None
    room_type: str | None = None
    privacy_level: str | None = None
    usage_type: str | None = None
    ha_area_id: str | None = None
    ha_floor_id: str | None = None


@router.patch("/spaces/{space_id}")
async def patch_space(space_id: int, payload: SpacePatch, user: AdminUser,
                      session: DbSession) -> dict[str, Any]:
    data = payload.model_dump(exclude_unset=True)
    return await spatial.update_space(session, space_id, member_id=user.id, **data)


@router.get("/spaces/{space_id}/state")
async def space_state(space_id: int, user: CurrentUser, session: DbSession,
                      adapter: HADep) -> dict[str, Any]:
    space = await session.get(Space, space_id)
    if space is None:
        raise HTTPException(404, "space not found")
    states: list[dict[str, Any]] = []
    area_of = getattr(getattr(adapter, "registry", None), "area_of", None)
    try:
        rest = getattr(adapter, "rest", None)
        if rest is not None:
            states = await rest.get_states()
    except Exception as exc:  # noqa: BLE001 - 状态读取失败退化为 unknown
        logger.warning("spatial.state_unavailable", space_id=space_id, error=str(exc))
    derived = spatial.derive_space_occupancy(space, states, area_of)
    return {"space": spatial.serialize_space(space), **derived}


async def _ensure_capabilities(session: Any, adapter: HAAdapter) -> None:
    """能力目录为空时从 HA 状态/注册表同步一次（生产写入方）。"""
    count = await session.scalar(select(func.count()).select_from(Capability))
    if count:
        return
    try:
        await spatial.sync_capabilities_from_adapter(session, adapter)
    except Exception as exc:  # noqa: BLE001 - 能力同步失败不阻断环境评估
        logger.warning("spatial.capability_sync_failed", error=str(exc))


async def _space_observations(adapter: HAAdapter, space: Space | None) -> dict[str, Any]:
    """实时读 HA 状态并按区域归集当前空间的环境观测；读不到就返回空，不虚构。"""
    if space is None:
        return {}
    rest = getattr(adapter, "rest", None)
    if rest is None:
        return {}
    try:
        states = await rest.get_states()
    except Exception as exc:  # noqa: BLE001 - 观测读取失败不影响其余字段
        logger.warning("spatial.observations_unavailable", space_id=space.id, error=str(exc))
        return {}
    area_of = getattr(getattr(adapter, "registry", None), "area_of", None)
    return collect_space_observations(space, states, area_of)


@router.get("/spaces/{space_id}/environment")
async def space_environment(space_id: int, user: CurrentUser,
                            session: DbSession, adapter: HADep) -> dict[str, Any]:
    space = await session.get(Space, space_id)
    await _ensure_capabilities(session, adapter)
    observations = await _space_observations(adapter, space)
    return await spatial.space_environment_summary(session, space_id, observations)


@router.get("/spaces/{space_id}/domains")
async def space_domains(space_id: int, user: CurrentUser, session: DbSession,
                        adapter: HADep) -> dict[str, Any]:
    space = await session.get(Space, space_id)
    observations = await _space_observations(adapter, space)
    summary = await spatial.space_environment_summary(session, space_id, observations)
    return {"space_id": space_id,
            "domains": {k: v["status"] for k, v in summary["domains"].items()}}


@router.get("/spaces/{space_id}/domains/{domain}/assessment")
async def domain_assessment(space_id: int, domain: str, user: CurrentUser,
                            session: DbSession, adapter: HADep) -> dict[str, Any]:
    space = await session.get(Space, space_id)
    await _ensure_capabilities(session, adapter)
    observations = await _space_observations(adapter, space)
    return await spatial.assess_domain(
        session, space_id, domain, observations.get(domain, {}), shadow=True)


@router.get("/spaces/{space_id}/assessment")
async def space_assessment(space_id: int, user: CurrentUser,
                           session: DbSession) -> dict[str, Any]:
    return {"space_id": space_id, "shadow": await spatial.shadow_stats(session, space_id)}


@router.get("/spaces/{space_id}/goals")
async def list_goals(space_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    rows = (await session.execute(select(EnvironmentGoal).where(
        EnvironmentGoal.space_id == space_id))).scalars().all()
    return {"items": [spatial.serialize_goal(g) for g in rows]}


@router.post("/spaces/{space_id}/goals")
async def create_goal(space_id: int, payload: GoalIn, user: CurrentUser,
                      session: DbSession) -> dict[str, Any]:
    return await spatial.create_goal(session, space_id=space_id, member_id=user.id,
                                     **payload.model_dump())


@router.post("/spaces/{space_id}/goals/{goal_id}/approve")
async def approve_goal(space_id: int, goal_id: int, user: CurrentUser,
                       session: DbSession) -> dict[str, Any]:
    return await spatial.decide_goal_approval(
        session, space_id, goal_id, True, member_id=user.id)


@router.post("/spaces/{space_id}/goals/{goal_id}/reject")
async def reject_goal(space_id: int, goal_id: int, user: CurrentUser,
                      session: DbSession) -> dict[str, Any]:
    return await spatial.decide_goal_approval(
        session, space_id, goal_id, False, member_id=user.id)


@router.post("/spaces/{space_id}/goals/{goal_id}/disable")
async def disable_goal(space_id: int, goal_id: int, user: CurrentUser,
                       session: DbSession) -> dict[str, Any]:
    goal = await session.get(EnvironmentGoal, goal_id)
    if goal is None or goal.space_id != space_id:
        raise HTTPException(404, "goal not found")
    goal.approval_status = "disabled"
    goal.version += 1
    await session.commit()
    await session.refresh(goal)
    return spatial.serialize_goal(goal)


@router.get("/policies")
async def list_policies(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    rows = (await session.execute(
        select(EnvironmentPolicy).order_by(EnvironmentPolicy.id))).scalars().all()
    return {"items": [spatial.serialize_policy(p) for p in rows]}


class EnvironmentProposalIn(BaseModel):
    space_id: int
    domain: str = Field(min_length=1, max_length=64)
    observations: dict[str, float] = Field(default_factory=dict)
    activity: str | None = Field(default=None, max_length=64)


@router.post("/environment/proposals")
async def environment_proposal(payload: EnvironmentProposalIn, user: CurrentUser,
                               request: Request, session: DbSession,
                               adapter: HADep) -> dict[str, Any]:
    service = getattr(request.app.state, "proposal_service", None)
    if service is None:
        raise HTTPException(503, "proposal service unavailable")
    await _ensure_capabilities(session, adapter)
    observations = {metric: {"value": value}
                    for metric, value in payload.observations.items()}
    return await spatial.create_environment_proposal(
        session, service, space_id=payload.space_id,
        domain=payload.domain, observations=observations, member_id=user.id,
        activity=payload.activity)


@router.post("/proposals/{proposal_id}/confirm")
async def confirm_proposal(proposal_id: int, user: CurrentUser, request: Request) -> dict[str, Any]:
    service = getattr(request.app.state, "proposal_service", None)
    if service is None:
        raise HTTPException(503, "proposal service unavailable")
    return await service.approve(proposal_id, user)


@router.post("/policies")
async def create_policy(payload: PolicyIn, user: CurrentUser,
                        session: DbSession) -> dict[str, Any]:
    return await spatial.create_policy(session, member=user, **payload.model_dump())


async def _require_policy_owner(policy_id: int, user: Member, session: DbSession):
    policy = await session.get(EnvironmentPolicy, policy_id)
    if policy is None:
        raise HTTPException(404, "policy not found")
    if user.role != "admin" and policy.created_by != user.id:
        raise HTTPException(403, "只能操作自己创建的策略")
    return policy


@router.post("/policies/{policy_id}/pause")
async def pause_policy(policy_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    await _require_policy_owner(policy_id, user, session)
    return await spatial.set_policy_status(session, policy_id, "paused", member_id=user.id)


@router.post("/policies/{policy_id}/revoke")
async def revoke_policy(policy_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    await _require_policy_owner(policy_id, user, session)
    return await spatial.set_policy_status(session, policy_id, "revoked", member_id=user.id)


@router.get("/capabilities")
async def list_capabilities(user: CurrentUser, session: DbSession,
                            adapter: HADep) -> dict[str, Any]:
    await _ensure_capabilities(session, adapter)
    rows = (await session.execute(select(Capability).order_by(Capability.id))).scalars().all()
    return {"items": [spatial.serialize_capability(c) for c in rows]}


@router.post("/capabilities/sync")
async def sync_capabilities(user: AdminUser, session: DbSession,
                            adapter: HADep) -> dict[str, Any]:
    return await spatial.sync_capabilities_from_adapter(session, adapter)


@router.get("/devices/{device_id}/capabilities")
async def device_capabilities(device_id: str, user: CurrentUser,
                              session: DbSession) -> dict[str, Any]:
    rows = (await session.execute(select(Capability).where(
        Capability.device_id == device_id))).scalars().all()
    return {"items": [spatial.serialize_capability(c) for c in rows]}


@router.get("/capabilities/{capability_id}")
async def get_capability(capability_id: int, user: CurrentUser,
                         session: DbSession) -> dict[str, Any]:
    cap = await session.get(Capability, capability_id)
    if cap is None:
        raise HTTPException(404, "capability not found")
    return spatial.serialize_capability(cap)


class CapabilityValidateIn(BaseModel):
    action: str = Field(default="", max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)


@router.post("/capabilities/{capability_id}/validate")
async def validate_capability(capability_id: int, payload: CapabilityValidateIn,
                              user: CurrentUser, session: DbSession) -> dict[str, Any]:
    cap = await session.get(Capability, capability_id)
    if cap is None:
        raise HTTPException(404, "capability not found")
    errors = spatial.validate_capability_params(
        spatial.serialize_capability(cap), payload.action, payload.params)
    return {"valid": not errors, "errors": errors}


@router.get("/members/{member_id}/consents")
async def member_consents(member_id: int, user: CurrentUser,
                          session: DbSession) -> dict[str, Any]:
    if user.id != member_id and user.role != "admin":
        raise HTTPException(403, "forbidden")
    data = await spatial.export_member_data(session, member_id)
    return {"member_id": member_id, "space_memberships": data["space_memberships"],
            "room_level_location": "disabled_by_default"}


@router.post("/members/{member_id}/privacy/export")
async def privacy_export(member_id: int, user: CurrentUser,
                         session: DbSession) -> dict[str, Any]:
    if user.id != member_id and user.role != "admin":
        raise HTTPException(403, "forbidden")
    return await spatial.export_member_data(session, member_id)


@router.post("/members/{member_id}/privacy/delete")
async def privacy_delete(member_id: int, user: CurrentUser,
                         session: DbSession) -> dict[str, Any]:
    if user.id != member_id and user.role != "admin":
        raise HTTPException(403, "forbidden")
    return await spatial.delete_member_profile(session, member_id, actor_id=user.id)
