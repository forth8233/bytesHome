from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select

from app.api.deps import AdminUser, ConfigDep, CurrentUser, DbSession
from app.db.models import AuditLog, Proposal, ReasoningTrace, utcnow
from app.services.cost import aggregate_usage, check_budget
from app.services.pricing import ensure_auto_pricing, pricing_report

router = APIRouter(prefix="/api", tags=["stats"])


@router.get("/stats")
async def stats(
    user: CurrentUser, request: Request, session: DbSession, config: ConfigDep
) -> dict[str, Any]:
    rows = (
        await session.execute(
            select(Proposal.status, func.count()).group_by(Proposal.status)
        )
    ).all()
    by_status = {status: int(count) for status, count in rows}
    decided = sum(
        by_status.get(key, 0) for key in ("executed", "failed", "rejected", "timeout", "cancelled")
    )
    approved = by_status.get("executed", 0) + by_status.get("failed", 0)

    total = await session.scalar(select(func.count()).select_from(Proposal))
    risk_rows = (
        await session.execute(
            select(Proposal.risk_level, func.count()).group_by(Proposal.risk_level)
        )
    ).all()

    today = datetime.now().strftime("%Y-%m-%d")
    usage = config.get(f"usage.llm.{today}") or {}
    reasoner = getattr(request.app.state, "reasoner", None)
    proposal_service = getattr(request.app.state, "proposal_service", None)
    return {
        "proposal": {
            "total": int(total or 0),
            "by_status": by_status,
            "by_risk": {risk: int(count) for risk, count in risk_rows},
            "approval_rate": round(approved / decided, 4) if decided else 0.0,
        },
        "llm": {
            "date": today,
            "calls": int(usage.get("calls") or 0),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "errors": int(usage.get("errors") or 0),
            "error_rate": round(
                int(usage.get("errors") or 0) / int(usage.get("calls") or 1), 4
            )
            if usage
            else 0.0,
        },
        "reasoner": reasoner.stats() if reasoner is not None else {},
        "proposal_service": proposal_service.counters if proposal_service is not None else {},
    }


@router.get("/stats/cost")
async def cost_stats(
    user: CurrentUser,
    session: DbSession,
    config: ConfigDep,
    days: int = Query(7, ge=1, le=90),
    refresh: bool = Query(False),
) -> dict[str, Any]:
    """只读成本聚合与当日预算状态；权限与现有 /api/stats 一致。

    单价按当前配置的在线厂家从官方定价页自动获取并缓存，refresh=true 强制重抓；
    抓取失败保留旧单价，成本仍按已有单价计算，不影响接口返回。
    """
    await ensure_auto_pricing(config, force=refresh)
    end_day = utcnow().date()
    start_day = end_day - timedelta(days=days - 1)
    return {
        "days": days,
        "usage": await aggregate_usage(session, start_day=start_day, end_day=end_day),
        "budget": await check_budget(session, day=end_day),
        "pricing": pricing_report(config),
    }

@router.get("/stats/reminders")
async def reminder_stats(
    user: CurrentUser,
    session: DbSession,
    days: int = Query(28, ge=1, le=90),
) -> dict[str, Any]:
    """M4 准出数据：每人每日主动提醒（不含安全）中位数与 ≤3 判定。"""
    from app.agent.suppression import reminder_median_stats

    return await reminder_median_stats(session, days=days)


@router.get("/stats/fastpath")
async def fastpath_stats(user: CurrentUser, request: Request) -> dict[str, Any]:
    engine = getattr(request.app.state, "fast_path", None)
    if engine is None:
        return {"enabled": False, "available": False}
    payload = engine.stats()
    payload["available"] = True
    return payload


@router.get("/trace/reasoning")
async def list_traces(
    _: AdminUser,
    session: DbSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    trace_id: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    conditions = []
    if trace_id:
        conditions.append(ReasoningTrace.trace_id == trace_id)
    if kind:
        conditions.append(ReasoningTrace.kind == kind)
    total = await session.scalar(
        select(func.count()).select_from(ReasoningTrace).where(*conditions)
    )
    rows = (
        (
            await session.execute(
                select(ReasoningTrace)
                .where(*conditions)
                .order_by(ReasoningTrace.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": row.id,
                "trace_id": row.trace_id,
                "kind": row.kind,
                "provider": row.provider,
                "model": row.model,
                "input_summary": row.input_summary,
                "input_tokens": row.input_tokens,
                "output_tokens": row.output_tokens,
                "raw_output": row.raw_output,
                "parsed_ok": row.parsed_ok,
                "duration_ms": row.duration_ms,
                "error": row.error,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
        "total": int(total or 0),
        "page": page,
        "page_size": page_size,
    }


def _group_stats(proposals: list[Proposal],
                 manual_reverted_by_proposal: dict[int, int]) -> dict[str, Any]:
    """采纳率（人工采纳/(人工采纳+人工拒绝)，超时不算采纳 F2）与
    无响应率（超时/已送达，9.2）等分组指标。"""
    import json as _json

    total = len(proposals)
    adopted = sum(1 for p in proposals
                  if p.status in ("approved", "executed")
                  and (p.decision_source or "") in ("human", ""))
    rejected = sum(1 for p in proposals if p.status == "rejected")
    timed_out = sum(1 for p in proposals
                    if p.status == "timeout"
                    or (p.decision_source or "") == "timeout")
    delivered = sum(1 for p in proposals if p.notify_delivered)
    undone = 0
    for p in proposals:
        try:
            result = _json.loads(p.execution_result or "{}")
        except (ValueError, TypeError):
            result = {}
        if isinstance(result, dict) and result.get("undone"):
            undone += 1
    manual = sum(manual_reverted_by_proposal.get(p.id, 0) for p in proposals)
    decided = adopted + rejected
    return {
        "total": total, "adopted": adopted, "rejected": rejected,
        "timeout": timed_out, "delivered": delivered,
        "adoption_rate": round(adopted / decided, 4) if decided else None,
        "no_response_rate": round(timed_out / delivered, 4)
        if delivered else None,
        "undone": undone, "manual_reverted": manual,
    }


@router.get("/stats/grouped")
async def grouped_stats(user: CurrentUser, session: DbSession,
                        days: int = Query(28, ge=1, le=180)) -> dict[str, Any]:
    """统计页分组数据（V2.0 11 分级统计查询；权限同 /api/stats）：
    提案按 grade/场景的采纳率、无响应率，及安全通知送达率。"""
    import json as _json

    from app.events.manual_revert import proposal_scene_key

    since = utcnow() - timedelta(days=days)
    proposals = list((await session.scalars(
        select(Proposal).where(Proposal.created_at >= since)
        .order_by(Proposal.created_at))).all())

    manual_by_proposal: dict[int, int] = {}
    audits = (await session.scalars(
        select(AuditLog).where(
            AuditLog.action.like("%.manual_reverted"),
            AuditLog.created_at >= since))).all()
    for audit in audits:
        try:
            detail = _json.loads(audit.detail_json or "{}")
        except (ValueError, TypeError):
            detail = {}
        pid = detail.get("proposal_id") if isinstance(detail, dict) else None
        if isinstance(pid, int):
            manual_by_proposal[pid] = manual_by_proposal.get(pid, 0) + 1

    by_grade: dict[str, list[Proposal]] = {}
    by_scene: dict[str, list[Proposal]] = {}
    for proposal in proposals:
        by_grade.setdefault(proposal.grade or "L2b", []).append(proposal)
        by_scene.setdefault(proposal_scene_key(proposal), []).append(proposal)

    # 安全送达率：care.lifecycle 最新状态中 attempts 有 delivered 的事件占比
    care_rows = (await session.scalars(
        select(AuditLog).where(AuditLog.action == "care.lifecycle",
                               AuditLog.created_at >= since)
        .order_by(AuditLog.id))).all()
    latest: dict[str, dict[str, Any]] = {}
    for row in care_rows:
        try:
            state = _json.loads(row.detail_json or "{}").get("state")
        except (ValueError, TypeError):
            state = None
        if isinstance(state, dict):
            latest[row.target] = state
    safety_total = len(latest)
    safety_delivered = sum(
        1 for state in latest.values()
        if any(a.get("delivered") for a in state.get("attempts") or []
               if isinstance(a, dict)))
    return {
        "days": days,
        "overall": _group_stats(proposals, manual_by_proposal),
        "by_grade": {k: _group_stats(v, manual_by_proposal)
                     for k, v in sorted(by_grade.items())},
        "by_scene": {k: _group_stats(v, manual_by_proposal)
                     for k, v in sorted(by_scene.items())},
        "safety": {
            "events": safety_total, "delivered": safety_delivered,
            "delivery_rate": round(safety_delivered / safety_total, 4)
            if safety_total else None,
            "definition": "成功送达/已被系统接收的安全事件（care 生命周期）",
        },
    }


@router.get("/stats/weekly")
async def weekly_stats(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    """周报摘要（只生成不发送）。"""
    from app.memory.learning import weekly_digest

    return await weekly_digest(session)


@router.get("/stats/shadow")
async def shadow_stats_endpoint(user: CurrentUser, session: DbSession) -> dict[str, Any]:
    """影子评估吻合度（全屋）。"""
    from app import spatial

    return await spatial.shadow_stats(session)
