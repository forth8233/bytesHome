from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from app.api.deps import AdminUser, CurrentUser, DbSession
from app.db.models import Member, MemberPreference
from app.memory.learning import export_replay_cases_json, list_replay_cases
from app.memory.service import (MemoryService, delete_habit,
                                get_space_profile, habits_overview,
                                infer_category, list_suppressions,
                                release_suppression)

router = APIRouter(prefix="/api/memories", tags=["memories"])

KEY_PATTERN = r"^[a-z_]+\.[^\s]{1,64}$"


class PreferenceIn(BaseModel):
    key: str = Field(min_length=3, max_length=128, pattern=KEY_PATTERN)
    value: str = Field(min_length=1, max_length=2000)
    value_type: str = Field(default="text", max_length=16)
    value_json: str | None = Field(default=None, max_length=4000)
    source: str = Field(default="manual", max_length=16)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    scope: str = Field(default="member", max_length=16)
    category: str = Field(default="", max_length=16)
    valid_until: datetime | None = None
    member_id: int | None = None


class PreferenceUpdate(BaseModel):
    key: str | None = Field(default=None, min_length=3, max_length=128, pattern=KEY_PATTERN)
    value: str | None = Field(default=None, min_length=1, max_length=2000)
    value_type: str | None = Field(default=None, max_length=16)
    value_json: str | None = Field(default=None, max_length=4000)
    source: str | None = Field(default=None, max_length=16)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    scope: str | None = Field(default=None, max_length=16)
    category: str | None = Field(default=None, max_length=16)
    valid_until: datetime | None = None


class PurgeIn(BaseModel):
    confirm: bool = False
    member_id: int | None = None


def _target_member_id(user: Member, member_id: int | None) -> int:
    if member_id is None or member_id == user.id:
        return user.id
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "administrator role required")
    return member_id


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else ""


@router.get("/preference")
async def list_preferences(
    user: CurrentUser,
    session: DbSession,
    member_id: int | None = Query(default=None),
) -> list[dict[str, Any]]:
    target = _target_member_id(user, member_id)
    return await MemoryService(session).list_preferences(target)


@router.post("/preference", status_code=status.HTTP_201_CREATED)
async def create_preference(
    payload: PreferenceIn, user: CurrentUser, session: DbSession
) -> dict[str, Any]:
    target = _target_member_id(user, payload.member_id)
    return await MemoryService(session).upsert_preference(
        target,
        payload.key,
        payload.value,
        value_type=payload.value_type,
        value_json=payload.value_json,
        source=payload.source,
        confidence=payload.confidence,
        scope=payload.scope,
        category=payload.category or infer_category(payload.key),
        valid_until=payload.valid_until,
    )


@router.put("/preference/{pref_id}")
async def update_preference(
    pref_id: int, payload: PreferenceUpdate, user: CurrentUser, session: DbSession
) -> dict[str, Any]:
    row = await session.get(MemberPreference, pref_id)
    if row is None or (user.role != "admin" and row.member_id != user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "preference not found")
    if payload.key is None and payload.value is None and payload.value_json is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "nothing to update")
    return await MemoryService(session).update_preference(
        row.member_id,
        pref_id,
        key=payload.key,
        value=payload.value,
        value_type=payload.value_type,
        value_json=payload.value_json,
        source=payload.source,
        confidence=payload.confidence,
        scope=payload.scope,
        category=payload.category,
        valid_until=payload.valid_until,
    )


@router.delete("/preference/{pref_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_preference(
    pref_id: int, request: Request, user: CurrentUser, session: DbSession
) -> Response:
    """单条删除与习惯删除同口径：写抑制标记防重学，并写审计日志。"""
    await delete_habit(session, user, pref_id, ip=_client_ip(request))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/feedback")
async def list_feedback(
    user: CurrentUser,
    session: DbSession,
    member_id: int | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    target = _target_member_id(user, member_id)
    return await MemoryService(session).list_feedback(target, limit)


@router.post("/purge")
async def purge_memories(
    payload: PurgeIn, request: Request, user: AdminUser, session: DbSession
) -> dict[str, Any]:
    if not payload.confirm:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "purge requires confirm=true"
        )
    if payload.member_id is not None and payload.member_id != user.id:
        existing = await session.get(Member, payload.member_id)
        if existing is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "member not found")
    return await MemoryService(session).purge(
        user, target_member_id=payload.member_id, ip=_client_ip(request)
    )


# 习惯可视化（学习闭环轮）：/api/memory/habits
habits_router = APIRouter(prefix="/api/memory", tags=["memory-habits"])


@habits_router.get("/habits")
async def get_habits(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    """家庭记忆分类计数 + 空间画像（按空间/时段/readiness）+ 习惯清单。"""
    return await habits_overview(session, user)


@habits_router.delete("/habits/{pref_id}")
async def delete_habit_endpoint(
    pref_id: int, request: Request, user: CurrentUser, session: DbSession
) -> dict[str, Any]:
    """删除单条习惯（本人或管理员），删除写审计。"""
    return await delete_habit(session, user, pref_id, ip=_client_ip(request))


def _parse_since(since: str | None) -> datetime | None:
    if not since:
        return None
    try:
        return datetime.fromisoformat(since.replace("Z", "+00:00")) \
            .replace(tzinfo=None)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "since 须为 ISO 时间") from exc


@habits_router.get("/replay-cases")
async def get_replay_cases(user: CurrentUser, session: DbSession,
                           limit: int = Query(default=100, ge=1, le=1000),
                           since: str | None = None) -> dict[str, Any]:
    """错例回放集（V2.0 8.4；权限同 habits）。"""
    cases = await list_replay_cases(session, limit, since=_parse_since(since))
    return {"count": len(cases), "cases": cases}


@habits_router.get("/replay-cases/export")
async def export_replay_cases(user: CurrentUser, session: DbSession,
                              limit: int = Query(default=500, ge=1, le=1000),
                              since: str | None = None) -> Response:
    """导出回放集 JSON（改 prompt/换模型/调阈值前回放对比）。"""
    payload = await export_replay_cases_json(
        session, limit, since=_parse_since(since))
    return Response(
        content=payload, media_type="application/json",
        headers={"Content-Disposition":
                 'attachment; filename="replay-cases.json"'})


@habits_router.get("/space-profiles")
async def get_space_profiles(user: CurrentUser, session: DbSession,
                             time_bucket: str | None = None
                             ) -> dict[str, Any]:
    """空间画像查询（V2.0 11 待新增；按空间/时段/readiness）。"""
    overview = await habits_overview(session, user)
    spaces = overview["spaces"]
    if time_bucket is not None:
        spaces = [{**sp, "profile": [e for e in sp["profile"]
                                     if e["time_bucket"] == time_bucket]}
                  for sp in spaces]
    return {"spaces": spaces}


@habits_router.get("/space-profiles/{space_id}")
async def get_one_space_profile(space_id: int, user: CurrentUser,
                                session: DbSession,
                                time_bucket: str | None = None
                                ) -> dict[str, Any]:
    from app.db.models import Space

    space = await session.get(Space, space_id)
    if space is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "space not found")
    return {"space_id": space.id, "space_name": space.name,
            "room_type": space.room_type,
            "profile": await get_space_profile(session, space_id, time_bucket)}


@habits_router.get("/habit-suppressions")
async def get_suppressions(user: CurrentUser, session: DbSession
                           ) -> dict[str, Any]:
    """抑制标记清单（V2.0 8.3）。"""
    items = await list_suppressions(session, user)
    return {"count": len(items), "suppressions": items}


@habits_router.delete("/habit-suppressions/{suppression_id}")
async def delete_suppression(suppression_id: int, request: Request,
                             user: CurrentUser, session: DbSession
                             ) -> dict[str, Any]:
    """解除抑制标记，解除后可重新学习。"""
    return await release_suppression(
        session, user, suppression_id, ip=_client_ip(request))
