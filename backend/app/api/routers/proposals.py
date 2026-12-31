from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.agent.proposals import ProposalError
from app.api.deps import CurrentUser

router = APIRouter(prefix="/api/proposal", tags=["proposal"])


def _service(request: Request):
    service = getattr(request.app.state, "proposal_service", None)
    if service is None:
        raise HTTPException(503, "proposal service is not available")
    return service


def _translate(exc: ProposalError) -> HTTPException:
    return HTTPException(exc.status_code, exc.message)


@router.get("")
async def list_proposals(
    user: CurrentUser,
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = None,
    risk_level: str | None = None,
) -> dict[str, Any]:
    return await _service(request).list(
        page=page, page_size=page_size, status=status, risk_level=risk_level,
        member=user,
    )


@router.get("/{proposal_id}")
async def get_proposal(proposal_id: int, user: CurrentUser, request: Request) -> dict[str, Any]:
    try:
        return await _service(request).get(proposal_id, member=user)
    except ProposalError as exc:
        raise _translate(exc) from exc


@router.post("/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: int, user: CurrentUser, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).approve(proposal_id, user)
    except ProposalError as exc:
        raise _translate(exc) from exc


@router.post("/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: int,
    user: CurrentUser,
    request: Request,
    reason: str | None = None,
) -> dict[str, Any]:
    try:
        return await _service(request).reject(proposal_id, user, reason)
    except ProposalError as exc:
        raise _translate(exc) from exc


@router.post("/{proposal_id}/undo")
async def undo_proposal(
    proposal_id: int, user: CurrentUser, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).undo(proposal_id, user)
    except ProposalError as exc:
        raise _translate(exc) from exc


@router.post("/{proposal_id}/cancel")
async def cancel_proposal(
    proposal_id: int, user: CurrentUser, request: Request
) -> dict[str, Any]:
    try:
        return await _service(request).cancel(proposal_id, user)
    except ProposalError as exc:
        raise _translate(exc) from exc


_GRADE_LABELS = {
    "L1": "直接执行（高置信低代价）",
    "L2a": "确认才执行（未回应不执行）",  # 历史 L2a 已并入 L2b
    "L2b": "确认才执行（未回应不执行）",
    "L3": "只提醒不执行",
}


@router.get("/{proposal_id}/explain")
async def explain_proposal(proposal_id: int, user: CurrentUser,
                           request: Request) -> dict[str, Any]:
    """面向成员的一句话原因（V2.0 11）：为什么提议、什么档位、能否撤销。"""
    try:
        proposal = await _service(request).get(proposal_id)
    except ProposalError as exc:
        raise _translate(exc) from exc
    actions = proposal.get("actions") or []
    action_text = "、".join(
        f"{a.get('item_name') or a.get('entity_id')} "
        f"{a.get('domain')}.{a.get('service')}"
        for a in actions if isinstance(a, dict)) or "无设备动作"
    grade = proposal.get("grade") or "L2b"
    reason = (proposal.get("suggestion") or proposal.get("thought")
              or "根据当前情境与已学习惯生成").strip()
    explanation = (f"{reason} 计划动作：{action_text}。"
                   f"档位 {grade}（{_GRADE_LABELS.get(grade, grade)}），"
                   f"当前状态 {proposal.get('status')}。")
    result = proposal.get("execution_result")
    can_undo = bool(proposal.get("status") == "executed"
                    and isinstance(result, dict)
                    and result.get("reverse_actions")
                    and not result.get("undone"))
    return {"proposal_id": proposal_id, "explanation": explanation,
            "grade": grade, "grade_label": _GRADE_LABELS.get(grade, grade),
            "timeout_default": proposal.get("timeout_default"),
            "status": proposal.get("status"), "actions": actions,
            "can_undo": can_undo}
