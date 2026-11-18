"""自动策略管理 API（admin only）。

复用现有 auto_policy 表做精确 SHA1 签名匹配：新增时前端给出语义字段
（事件类型 + 服务 + 实体 + 可选参数），后端算签名存库。列表回显签名。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.deps import AdminUser, DbSession
from app.agent.auto_policy import AutoPolicyService
from app.services.audit import add_audit

router = APIRouter(prefix="/api/auto-policies", tags=["auto-policies"])


def get_auto_policy_service(request: Request) -> AutoPolicyService:
    return request.app.state.auto_policy_service


class PolicyCreate(BaseModel):
    event_type: str = Field(..., min_length=1, max_length=64)
    domain: str = Field(..., min_length=1, max_length=64)
    service: str = Field(..., min_length=1, max_length=64)
    entity_id: str | None = Field(default=None, max_length=255)
    data: dict[str, Any] | None = None
    enabled: bool = True


@router.get("")
async def list_policies(
    _: AdminUser,
    service: AutoPolicyService = Depends(get_auto_policy_service),
) -> dict[str, Any]:
    return {"items": await service.list()}


@router.post("")
async def create_policy(
    body: PolicyCreate,
    admin: AdminUser,
    session: DbSession,
    service: AutoPolicyService = Depends(get_auto_policy_service),
) -> dict[str, Any]:
    item = await service.add(
        event_type=body.event_type,
        domain=body.domain,
        service=body.service,
        entity_id=body.entity_id,
        data=body.data,
        enabled=body.enabled,
    )
    add_audit(
        session,
        member_id=admin.id,
        action="auto_policy.create",
        target=item["action_signature"],
        detail={"event_type": body.event_type, "domain": body.domain, "service": body.service},
    )
    await session.commit()
    return {"item": item}


@router.patch("/{policy_id}")
async def patch_policy(
    policy_id: int,
    body: dict[str, Any],
    admin: AdminUser,
    session: DbSession,
    service: AutoPolicyService = Depends(get_auto_policy_service),
) -> dict[str, Any]:
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(422, "enabled must be a boolean")
    item = await service.update(policy_id, enabled=enabled)
    if item is None:
        raise HTTPException(404, "policy not found")
    add_audit(
        session,
        member_id=admin.id,
        action="auto_policy.update",
        target=item["action_signature"],
        detail={"enabled": enabled},
    )
    await session.commit()
    return {"item": item}


@router.delete("/{policy_id}")
async def delete_policy(
    policy_id: int,
    admin: AdminUser,
    session: DbSession,
    service: AutoPolicyService = Depends(get_auto_policy_service),
) -> dict[str, Any]:
    ok = await service.remove(policy_id)
    if not ok:
        raise HTTPException(404, "policy not found")
    add_audit(session, member_id=admin.id, action="auto_policy.delete", target=str(policy_id))
    await session.commit()
    return {"deleted": policy_id}