"""V2.3 第 15 章 API：空间/环境/能力/成员/策略。无绕过 ActionGuard 的代理。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app import spatial
from app.api.deps import AdminUser, CurrentUser, DbSession
from app.db.models import Capability, EnvironmentGoal, EnvironmentPolicy, Member, Space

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


class PolicyIn(BaseModel):
    name: str = ""
    space_ids: list[int] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)
    capability_types: list[str] = Field(default_factory=list)
    allowed_actions: list[str] = Field(default_factory=list)
    time_windows: list[str] = Field(default_factory=list)
    max_frequency_per_day: int = 0


@router.get("/spaces")
async def list_spaces(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    rows = (await session.execute(select(Space).order_by(Space.id))).scalars().all()
    return {"items": [spatial.serialize_space(s) for s in rows]}


@router.post("/spaces")
async def create_space(payload: SpaceIn, user: AdminUser, session: DbSession) -> dict[str, Any]:
    return await spatial.create_space(session, member_id=user.id, **payload.model_dump())


@router.patch("/spaces/{space_id}")
async def patch_space(space_id: int, payload: dict[str, Any], user: AdminUser,
                      session: DbSession) -> dict[str, Any]:
    payload.pop("id", None)
    return await spatial.update_space(session, space_id, member_id=user.id, **payload)


@router.get("/spaces/{space_id}/state")
async def space_state(space_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    space = await session.get(Space, space_id)
    if space is None:
        raise HTTPException(404, "space not found")
    return {"space": spatial.serialize_space(space), "occupancy": "unknown",
            "note": "无可信实时信号时为 unknown，不推断无人"}


@router.get("/spaces/{space_id}/environment")
async def space_environment(space_id: int, user: CurrentUser,
                            session: DbSession) -> dict[str, Any]:
    return await spatial.space_environment_summary(session, space_id)


@router.get("/spaces/{space_id}/domains")
async def space_domains(space_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    summary = await spatial.space_environment_summary(session, space_id)
    return {"space_id": space_id,
            "domains": {k: v["status"] for k, v in summary["domains"].items()}}


@router.get("/spaces/{space_id}/domains/{domain}/assessment")
async def domain_assessment(space_id: int, domain: str, user: CurrentUser,
                            session: DbSession) -> dict[str, Any]:
    return await spatial.assess_domain(session, space_id, domain, {}, shadow=True)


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


@router.post("/environment/proposals")
async def environment_proposal(payload: dict[str, Any], user: CurrentUser,
                               request: Request, session: DbSession) -> dict[str, Any]:
    service = getattr(request.app.state, "proposal_service", None)
    if service is None:
        raise HTTPException(503, "proposal service unavailable")
    observations = {}
    for metric, value in (payload.get("observations") or {}).items():
        observations[metric] = {"value": value}
    return await spatial.create_environment_proposal(
        session, service, space_id=int(payload["space_id"]),
        domain=str(payload["domain"]), observations=observations, member_id=user.id)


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


@router.post("/policies/{policy_id}/pause")
async def pause_policy(policy_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    return await spatial.set_policy_status(session, policy_id, "paused", member_id=user.id)


@router.post("/policies/{policy_id}/revoke")
async def revoke_policy(policy_id: int, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    return await spatial.set_policy_status(session, policy_id, "revoked", member_id=user.id)


@router.get("/capabilities")
async def list_capabilities(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    rows = (await session.execute(select(Capability).order_by(Capability.id))).scalars().all()
    return {"items": [spatial.serialize_capability(c) for c in rows]}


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


@router.post("/capabilities/{capability_id}/validate")
async def validate_capability(capability_id: int, payload: dict[str, Any],
                              user: CurrentUser, session: DbSession) -> dict[str, Any]:
    cap = await session.get(Capability, capability_id)
    if cap is None:
        raise HTTPException(404, "capability not found")
    errors = spatial.validate_capability_params(
        spatial.serialize_capability(cap), str(payload.get("action") or ""),
        payload.get("params") or {})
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
