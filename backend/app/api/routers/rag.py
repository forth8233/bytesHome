"""RAG 常识库管理 API（admin only）。

薄 service 风格：直接从 request.app.state 取 RagService（仿 auto_policy.py）。
写操作统一 add_audit（action 命名空间 rag.*）+ session.commit()。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import status as http_status
from pydantic import BaseModel, Field

from app.api.deps import AdminUser, DbSession
from app.rag.service import RagService
from app.services.audit import add_audit

router = APIRouter(prefix="/api/rag", tags=["rag"])


def get_rag_service(request: Request) -> RagService:
    return request.app.state.rag_service


class RagEntryIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=128)
    content: str = Field(..., min_length=1, max_length=4000)
    tags: str = Field("", max_length=128)
    member_id: int | None = Field(default=None, ge=1)
    enabled: bool = True


class RagTestIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=200)


def _require_service(service: RagService | None) -> RagService:
    if service is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "rag service is not available")
    return service


@router.get("/entries")
async def list_entries(
    _: AdminUser,
    service: RagService = Depends(get_rag_service),
    keyword: str = "",
    enabled: bool | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    _require_service(service)
    return await service.list(
        keyword=keyword,
        enabled=enabled,
        page=page,
        page_size=min(max(page_size, 1), 100),
    )


@router.post("/entries")
async def create_entry(
    body: RagEntryIn,
    admin: AdminUser,
    session: DbSession,
    service: RagService = Depends(get_rag_service),
) -> dict[str, Any]:
    _require_service(service)
    item = await service.upsert(
        title=body.title,
        content=body.content,
        tags=body.tags,
        member_id=body.member_id,
        enabled=body.enabled,
    )
    add_audit(
        session,
        member_id=admin.id,
        action="rag.entry_created" if item["created"] else "rag.entry_updated",
        target=f"{item['id']}",
        detail={"title": body.title, "scope": "member" if body.member_id is not None else "global"},
    )
    await session.commit()
    return {"item": item}


@router.put("/entries/{entry_id}")
async def update_entry(
    entry_id: int,
    body: RagEntryIn,
    admin: AdminUser,
    session: DbSession,
    service: RagService = Depends(get_rag_service),
) -> dict[str, Any]:
    _require_service(service)
    item = await service.update(
        entry_id,
        content=body.content,
        tags=body.tags,
        enabled=body.enabled,
    )
    if item is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "rag entry not found")
    add_audit(
        session,
        member_id=admin.id,
        action="rag.entry_updated",
        target=str(entry_id),
        detail={"title": body.title},
    )
    await session.commit()
    return {"item": item}


@router.patch("/entries/{entry_id}")
async def patch_entry(
    entry_id: int,
    body: dict[str, Any],
    admin: AdminUser,
    session: DbSession,
    service: RagService = Depends(get_rag_service),
) -> dict[str, Any]:
    _require_service(service)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(http_status.HTTP_422_UNPROCESSABLE_ENTITY, "enabled must be a boolean")
    ok = await service.set_enabled(entry_id, enabled)
    if not ok:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "rag entry not found")
    add_audit(
        session,
        member_id=admin.id,
        action="rag.entry_enabled" if enabled else "rag.entry_disabled",
        target=str(entry_id),
    )
    await session.commit()
    return {"ok": True, "id": entry_id, "enabled": enabled}


@router.delete("/entries/{entry_id}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_entry(
    entry_id: int,
    admin: AdminUser,
    session: DbSession,
    service: RagService = Depends(get_rag_service),
) -> None:
    _require_service(service)
    ok = await service.delete(entry_id)
    if not ok:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "rag entry not found")
    add_audit(session, member_id=admin.id, action="rag.entry_deleted", target=str(entry_id))
    await session.commit()


@router.post("/test")
async def test_search(
    body: RagTestIn,
    admin: AdminUser,
    session: DbSession,
    service: RagService = Depends(get_rag_service),
) -> dict[str, Any]:
    _require_service(service)
    settings = service.embedding_settings()
    if not settings.get("enabled"):
        raise HTTPException(
            http_status.HTTP_409_CONFLICT,
            "请先在「配置」中启用 embedding 再试跑召回",
        )
    items = await service.search(body.text)
    add_audit(
        session,
        member_id=admin.id,
        action="rag.test",
        detail={"text": body.text[:200], "hits": len(items)},
    )
    await session.commit()
    return {
        "items": items,
        "top_k": int(settings.get("top_k") or 3),
        "min_score": float(settings.get("min_score") or 0.35),
        "provider": settings.get("provider"),
        "model": settings.get("model"),
    }


@router.get("/status")
async def status(_: AdminUser, service: RagService = Depends(get_rag_service)) -> dict[str, Any]:
    _require_service(service)
    return await service.stats()