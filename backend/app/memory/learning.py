"""学习闭环（V1.8）：错例回放集沉淀 + 周报自述。

错例不建新表：从 Proposal（被拒/被撤销）与 AuditLog（撤销/手动改回）查询沉淀，
改 prompt/换模型/调阈值前导出 JSON 回放对比。
周报只生成不发送；发送由调用方经通知注入接口完成。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.grading import suggest_grade_adjustment
from app.db.models import AuditLog, MemberPreference, Proposal, utcnow
from app.services.cost import aggregate_usage

# 手动改回类审计 action（隐式负反馈）；现有代码尚无写入方，预留识别
MANUAL_REVERT_ACTIONS = (
    "proposal.manual_revert",
    "adjustment.manual_revert",
    "memory.manual_revert",
)


def _loads(raw: str | None, default: Any) -> Any:
    try:
        value = json.loads(raw or "")
    except (ValueError, TypeError):
        return default
    return value if isinstance(value, type(default)) else default


def _proposal_case(proposal: Proposal, outcome: str, at: datetime | None) -> dict[str, Any]:
    return {
        "case_id": f"proposal:{proposal.id}:{outcome}",
        "source": "proposal",
        "proposal_id": proposal.id,
        "scene": proposal.dedupe_key or proposal.source or "proposal",
        "suggestion": proposal.suggestion,
        "entity_id": proposal.entity_id,
        "grade": proposal.grade,
        "actions": _loads(proposal.actions_json, []),
        "outcome": outcome,
        "reason": proposal.reject_reason or "",
        "member_id": proposal.member_id,
        "at": at.isoformat() if at else None,
    }


async def list_replay_cases(
    session: AsyncSession, limit: int = 100, *, since: datetime | None = None
) -> list[dict[str, Any]]:
    """沉淀错例：被拒提案、被撤销的自动执行、审计中的手动改回。按时间倒序。"""
    limit = max(1, min(limit, 1000))
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()

    query = select(Proposal).where(Proposal.status == "rejected")
    if since is not None:
        query = query.where(Proposal.operated_at >= since)
    rejected = (
        await session.scalars(query.order_by(Proposal.operated_at.desc()).limit(limit))
    ).all()
    for proposal in rejected:
        case = _proposal_case(proposal, "rejected", proposal.operated_at or proposal.updated_at)
        cases.append(case)
        seen.add(case["case_id"])

    executed = (
        await session.scalars(
            select(Proposal)
            .where(Proposal.status == "executed", Proposal.execution_result.like("%undone%"))
            .order_by(Proposal.operated_at.desc())
            .limit(limit)
        )
    ).all()
    for proposal in executed:
        result = _loads(proposal.execution_result, {})
        if not result.get("undone"):
            continue
        if since is not None and (proposal.operated_at or proposal.updated_at) < since:
            continue
        case = _proposal_case(proposal, "undone", proposal.operated_at or proposal.updated_at)
        if case["case_id"] not in seen:
            cases.append(case)
            seen.add(case["case_id"])

    audit_query = select(AuditLog).where(
        AuditLog.action.in_(("proposal.undone",) + MANUAL_REVERT_ACTIONS)
    )
    if since is not None:
        audit_query = audit_query.where(AuditLog.created_at >= since)
    audits = (
        await session.scalars(audit_query.order_by(AuditLog.created_at.desc()).limit(limit))
    ).all()
    for audit in audits:
        outcome = "manual_revert" if audit.action in MANUAL_REVERT_ACTIONS else "undone"
        case_id = f"audit:{audit.id}:{outcome}"
        # 已有同提案错例时不重复沉淀
        if outcome == "undone" and audit.target.startswith("proposal:"):
            if f"{audit.target}:undone" in seen:
                continue
        detail = _loads(audit.detail_json, {})
        cases.append({
            "case_id": case_id,
            "source": "audit",
            "proposal_id": None,
            "scene": detail.get("scene") or audit.action,
            "suggestion": detail.get("suggestion", ""),
            "entity_id": detail.get("entity_id", ""),
            "grade": detail.get("grade", ""),
            "actions": detail.get("actions") or detail.get("reverse_actions") or [],
            "outcome": outcome,
            "reason": detail.get("reason", ""),
            "member_id": audit.member_id,
            "at": audit.created_at.isoformat() if audit.created_at else None,
        })

    cases.sort(key=lambda c: c["at"] or "", reverse=True)
    return cases[:limit]


async def export_replay_cases_json(
    session: AsyncSession, limit: int = 500, *, since: datetime | None = None
) -> str:
    """导出回放集 JSON（改 prompt/换模型/调阈值前回放对比用）。"""
    cases = await list_replay_cases(session, limit, since=since)
    return json.dumps(
        {"exported_at": utcnow().isoformat(), "count": len(cases), "cases": cases},
        ensure_ascii=False,
        indent=2,
    )


async def weekly_digest(
    session: AsyncSession,
    now: datetime | None = None,
    *,
    notify: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """周报自述：本周新学习惯、升/降档建议、采纳率、提醒条数、token 成本。

    只生成不发送；传入 notify(text, digest) 时才经注入接口发送。
    """
    current = now or utcnow()
    start = current - timedelta(days=7)

    new_habits = int(
        await session.scalar(
            select(func.count()).select_from(MemberPreference).where(
                MemberPreference.updated_at >= start,
                MemberPreference.updated_at < current,
                (MemberPreference.category != "") | (MemberPreference.scope == "space"),
            )
        ) or 0
    )

    proposals = (
        await session.scalars(
            select(Proposal).where(
                Proposal.created_at >= start, Proposal.created_at < current
            ).order_by(Proposal.created_at)
        )
    ).all()
    adopted = sum(1 for p in proposals if p.status in ("approved", "executed"))
    rejected = sum(1 for p in proposals if p.status == "rejected")
    timed_out = sum(1 for p in proposals if p.status == "timeout")
    decided = adopted + rejected + timed_out
    adoption_rate = round(adopted / decided, 4) if decided else None

    # 升/降档建议：按现档分组本周决策序列（旧->新）喂 suggest_grade_adjustment
    decisions_by_grade: dict[str, list[str]] = {}
    for proposal in proposals:
        if proposal.status in ("approved", "executed"):
            decision = "approved"
            if _loads(proposal.execution_result, {}).get("undone"):
                decision = "undone"
        elif proposal.status == "rejected":
            decision = "rejected"
        else:
            continue
        decisions_by_grade.setdefault(proposal.grade or "L2b", []).append(decision)
    grade_suggestions = []
    for grade, decisions in sorted(decisions_by_grade.items()):
        try:
            suggestion = suggest_grade_adjustment(grade, decisions)
        except ValueError:
            continue
        if suggestion["changed"]:
            grade_suggestions.append(suggestion)

    reminders = int(
        await session.scalar(
            select(func.count()).select_from(AuditLog).where(
                AuditLog.action == "reminder.sent",
                AuditLog.created_at >= start,
                AuditLog.created_at < current,
            )
        ) or 0
    )

    usage = await aggregate_usage(
        session, start_day=start.date(), end_day=(current - timedelta(days=1)).date()
        if current.time().isoformat() == "00:00:00" else current.date(),
    )
    total = usage["total"]

    rate_text = f"{adoption_rate:.0%}" if adoption_rate is not None else "暂无"
    text = (
        f"这周我新学了 {new_habits} 条习惯，提案采纳率 {rate_text}"
        f"（采纳 {adopted}、拒绝 {rejected}、超时 {timed_out}），"
        f"主动提醒 {reminders} 条，token 成本约 {total['cost']:.2f} 元"
        + (f"，有 {len(grade_suggestions)} 条升/降档建议待确认。" if grade_suggestions else "。")
    )
    digest = {
        "period_start": start.isoformat(),
        "period_end": current.isoformat(),
        "text": text,
        "new_habits": new_habits,
        "proposals": {"total": len(proposals), "adopted": adopted,
                      "rejected": rejected, "timeout": timed_out,
                      "adoption_rate": adoption_rate},
        "grade_suggestions": grade_suggestions,
        "reminders": reminders,
        "token_cost": {"calls": total["calls"], "input_tokens": total["input_tokens"],
                       "output_tokens": total["output_tokens"], "cost": total["cost"]},
    }
    if notify is not None:
        await notify(text, digest)
    return digest
