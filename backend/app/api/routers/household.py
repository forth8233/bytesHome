"""V2.0 11 待新增 API：家庭事件 CRUD、全屋/房间/场景暂停、安全事件认领。

权限：家庭事件读=登录成员、写=管理员；暂停/恢复=登录成员（1.2 非管理员
也要有「别动」入口，写审计）；安全认领=登录成员（接 care ack）。
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import AdminUser, ConfigDep, CurrentUser, DbSession
from app.db.models import FamilyEvent, Member
from app.services.audit import add_audit
from app.services.control import apply_pause, apply_resume, public_control_state

router = APIRouter(tags=["household"])

VALID_RECURRENCE = {"yearly", "monthly", "once", "none"}


# ---------- 家庭事件（生日/纪念日，只提醒不自动执行） ----------

class FamilyEventIn(BaseModel):
    title: str = Field(min_length=1, max_length=128)
    event_date: date
    recurrence: str = Field(default="yearly", max_length=16)
    remind_days_before: int = Field(default=1, ge=0, le=365)
    member_ids: list[int] = Field(default_factory=list)
    note: str = Field(default="", max_length=2000)


def _serialize_event(row: FamilyEvent) -> dict[str, Any]:
    try:
        member_ids = json.loads(row.member_ids_json or "[]")
    except (ValueError, TypeError):
        member_ids = []
    return {
        "id": row.id, "title": row.title,
        "event_date": row.event_date.isoformat() if row.event_date else None,
        "recurrence": row.recurrence,
        "remind_days_before": row.remind_days_before,
        "member_ids": member_ids if isinstance(member_ids, list) else [],
        "note": row.note,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def _validate_event(session, payload: FamilyEventIn) -> None:
    if payload.recurrence not in VALID_RECURRENCE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"recurrence 须为 {sorted(VALID_RECURRENCE)}")
    for member_id in payload.member_ids:
        if await session.get(Member, member_id) is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                f"member {member_id} not found")


@router.get("/api/family-events")
async def list_family_events(user: CurrentUser, session: DbSession
                             ) -> dict[str, Any]:
    rows = (await session.scalars(
        select(FamilyEvent).order_by(FamilyEvent.event_date,
                                     FamilyEvent.id))).all()
    return {"count": len(rows), "events": [_serialize_event(r) for r in rows]}


@router.post("/api/family-events", status_code=status.HTTP_201_CREATED)
async def create_family_event(payload: FamilyEventIn, user: AdminUser,
                              session: DbSession) -> dict[str, Any]:
    await _validate_event(session, payload)
    row = FamilyEvent(
        title=payload.title, event_date=payload.event_date,
        recurrence=payload.recurrence,
        remind_days_before=payload.remind_days_before,
        member_ids_json=json.dumps(payload.member_ids), note=payload.note)
    session.add(row)
    await session.flush()
    add_audit(session, member_id=user.id, action="family_event.created",
              target=f"family_event:{row.id}",
              detail={"title": payload.title})
    await session.commit()
    await session.refresh(row)
    return _serialize_event(row)


@router.put("/api/family-events/{event_id}")
async def update_family_event(event_id: int, payload: FamilyEventIn,
                              user: AdminUser, session: DbSession
                              ) -> dict[str, Any]:
    row = await session.get(FamilyEvent, event_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "family event not found")
    await _validate_event(session, payload)
    row.title = payload.title
    row.event_date = payload.event_date
    row.recurrence = payload.recurrence
    row.remind_days_before = payload.remind_days_before
    row.member_ids_json = json.dumps(payload.member_ids)
    row.note = payload.note
    add_audit(session, member_id=user.id, action="family_event.updated",
              target=f"family_event:{event_id}", detail={"title": payload.title})
    await session.commit()
    await session.refresh(row)
    return _serialize_event(row)


@router.delete("/api/family-events/{event_id}")
async def delete_family_event(event_id: int, user: AdminUser,
                              session: DbSession) -> dict[str, Any]:
    row = await session.get(FamilyEvent, event_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "family event not found")
    await session.delete(row)
    add_audit(session, member_id=user.id, action="family_event.deleted",
              target=f"family_event:{event_id}", detail={})
    await session.commit()
    return {"deleted": True, "id": event_id}


# ---------- 暂停 / 恢复（别动） ----------

class ControlIn(BaseModel):
    scope: str = Field(default="global", max_length=16)  # global|room|scene
    target: str | None = Field(default=None, max_length=128)
    duration_minutes: int | None = Field(default=120, ge=1, le=10080)


def _validate_control(payload: ControlIn) -> None:
    if payload.scope not in ("global", "room", "scene"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "scope 须为 global/room/scene")
    if payload.scope in ("room", "scene") and not payload.target:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "room/scene 暂停须提供 target")


async def _set_control(user, session, config, payload: ControlIn,
                       *, pause: bool) -> dict[str, Any]:
    _validate_control(payload)
    settings = config.global_settings()
    control = settings.get("control") or {}
    updated = (apply_pause(control, scope=payload.scope,
                           target=payload.target,
                           duration_minutes=payload.duration_minutes,
                           member_id=user.id)
               if pause else
               apply_resume(control, scope=payload.scope,
                            target=payload.target))
    settings["control"] = updated
    await config.set("global", settings)
    add_audit(session, member_id=user.id,
              action="control.paused" if pause else "control.resumed",
              target=f"{payload.scope}:{payload.target or 'all'}",
              detail={"duration_minutes": payload.duration_minutes
                      if pause else None})
    await session.commit()
    return {"control": public_control_state(config.global_settings())}


@router.post("/api/control/pause")
async def pause_control(payload: ControlIn, user: CurrentUser,
                        session: DbSession, config: ConfigDep
                        ) -> dict[str, Any]:
    """暂停主动功能（全屋/房间/场景）；安全提醒不受影响。"""
    return await _set_control(user, session, config, payload, pause=True)


@router.post("/api/control/resume")
async def resume_control(payload: ControlIn, user: CurrentUser,
                         session: DbSession, config: ConfigDep
                         ) -> dict[str, Any]:
    return await _set_control(user, session, config, payload, pause=False)


@router.get("/api/control")
async def get_control(user: CurrentUser, config: ConfigDep) -> dict[str, Any]:
    return {"control": public_control_state(config.global_settings())}


# ---------- 安全事件认领（接 care ack） ----------

@router.post("/api/safety/{event_id}/ack")
async def ack_safety_event(event_id: str, user: CurrentUser,
                           request: Request, config: ConfigDep
                           ) -> dict[str, Any]:
    """认领安全/看护事件：停升级链，记录认领人（care ack）。"""
    from app.agent.care import CareService

    session_factory = getattr(request.app.state, "session_factory", None)
    if session_factory is None:
        from app.db.session import SessionFactory

        session_factory = SessionFactory
    service = CareService(session_factory=session_factory, config=config)
    try:
        state = await service.ack(event_id, user.id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return {"event_id": event_id, "status": state.get("status"),
            "ack_by": state.get("ack_by"), "ack_at": state.get("ack_at")}
