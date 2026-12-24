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
from app.db.models import AuditLog, Member, MemberPreference, Proposal, utcnow
from app.services.audit import add_audit
from app.services.cost import aggregate_usage

# 手动改回类审计 action（隐式负反馈）：事件层写入 {scene}.manual_reverted
# （见 app/events/manual_revert.py），旧式 *.manual_revert 一并识别。
MANUAL_REVERT_ACTIONS = (
    "proposal.manual_revert",
    "adjustment.manual_revert",
    "memory.manual_revert",
)


def _is_manual_revert_action(action: str) -> bool:
    return action in MANUAL_REVERT_ACTIONS or action.endswith(".manual_reverted")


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
        # F7 脱敏决策快照随错例带出，供回放对比（存量提案为 {}）
        "context": _loads(getattr(proposal, "context_json", None), {}),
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
        | AuditLog.action.like("%.manual_reverted")
    )
    if since is not None:
        audit_query = audit_query.where(AuditLog.created_at >= since)
    audits = (
        await session.scalars(audit_query.order_by(AuditLog.created_at.desc()).limit(limit))
    ).all()
    for audit in audits:
        outcome = "manual_revert" if _is_manual_revert_action(audit.action) else "undone"
        case_id = f"audit:{audit.id}:{outcome}"
        # 已有同提案错例时不重复沉淀
        if outcome == "undone" and audit.target.startswith("proposal:"):
            if f"{audit.target}:undone" in seen:
                continue
        detail = _loads(audit.detail_json, {})
        cases.append({
            "case_id": case_id,
            "source": "audit",
            "proposal_id": detail.get("proposal_id"),
            "scene": detail.get("scene") or audit.action,
            "suggestion": detail.get("suggestion", ""),
            "entity_id": detail.get("entity_id") or audit.target,
            "grade": detail.get("grade", ""),
            "actions": detail.get("actions") or detail.get("reverse_actions") or [],
            "context": detail.get("context") if isinstance(detail.get("context"), dict) else {},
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


def _decision_signature(decision: Any) -> dict[str, Any]:
    """规范化一次决策结果用于回放对比：是否提案 + 档位 + 动作集合（与顺序无关）。"""
    if isinstance(decision, bool):
        return {"should_propose": decision, "grade": "", "actions": []}
    if not isinstance(decision, dict):
        return {"should_propose": bool(decision), "grade": "", "actions": []}
    actions = decision.get("actions") or []
    normalized = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        normalized.append({
            "domain": action.get("domain", ""),
            "service": action.get("service", ""),
            "entity_id": action.get("entity_id", ""),
            "data": action.get("data") or {},
        })
    normalized.sort(key=lambda a: json.dumps(a, sort_keys=True, ensure_ascii=False))
    should = decision.get("should_propose")
    if should is None:
        should = bool(normalized)
    return {
        "should_propose": bool(should),
        "grade": decision.get("grade") or "",
        "actions": normalized,
    }


def compare_replay(
    cases: list[dict[str, Any]],
    replay_fn: Callable[[dict[str, Any]], Any],
) -> dict[str, Any]:
    """错例回放对比（F7）：用新模型/提示词/阈值的决策函数重跑快照，只比较决策结果。

    replay_fn(case) 收到含 context 快照的错例，返回决策 dict
    （{should_propose, grade, actions}）或 bool。本函数不连接、不执行任何
    真实设备；replay_fn 抛错只记入 errors，不中断整批对比。
    原始决策以错例的 actions/grade 为准（当时确实提出了该提案）。
    """
    details: list[dict[str, Any]] = []
    changed = errors = 0
    for case in cases:
        original = _decision_signature(
            {"should_propose": True, "grade": case.get("grade"),
             "actions": case.get("actions") or []}
        )
        try:
            replayed = _decision_signature(replay_fn(case))
        except Exception as exc:  # noqa: BLE001 - 单例失败不中断回放
            errors += 1
            details.append({
                "case_id": case.get("case_id"), "outcome": case.get("outcome"),
                "original": original, "replayed": None, "changed": None,
                "diff_fields": [], "error": str(exc)[:200],
            })
            continue
        diff_fields = [
            field for field in ("should_propose", "grade", "actions")
            if original[field] != replayed[field]
        ]
        is_changed = bool(diff_fields)
        changed += int(is_changed)
        details.append({
            "case_id": case.get("case_id"), "outcome": case.get("outcome"),
            "original": original, "replayed": replayed,
            "changed": is_changed, "diff_fields": diff_fields, "error": None,
        })
    total = len(cases)
    return {
        "total": total,
        "changed": changed,
        "unchanged": total - changed - errors,
        "errors": errors,
        "details": details,
    }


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
    # M0/F2：采纳率=人工采纳/(人工采纳+人工拒绝)，超时/规则执行不算采纳
    adopted = sum(1 for p in proposals
                  if p.status in ("approved", "executed")
                  and getattr(p, "decision_source", "") in ("human", ""))
    rejected = sum(1 for p in proposals if p.status == "rejected")
    timed_out = sum(1 for p in proposals
                    if p.status == "timeout" or getattr(p, "decision_source", "") == "timeout")
    decided = adopted + rejected
    adoption_rate = round(adopted / decided, 4) if decided else None

    # 升/降档建议：按现档分组本周决策序列（旧->新）喂 suggest_grade_adjustment
    decisions_by_grade: dict[str, list[str]] = {}
    for proposal in proposals:
        if getattr(proposal, "decision_source", "") == "timeout":
            decision = "timeout"  # 沉默不喂升档（suggest 内剔除）；撤销仍负反馈
            if _loads(proposal.execution_result, {}).get("undone"):
                decision = "undone"
        elif proposal.status in ("approved", "executed"):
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


# ---------- 周报定时发送（V2.0 8.3：默认关/影子，失败不阻塞） ----------

def weekly_digest_due(cfg: dict[str, Any], now: datetime) -> bool:
    """是否到发送时刻：配置 weekday（0=周一）当天 hour:minute 之后。"""
    try:
        weekday = int(cfg.get("weekday", 0)) % 7
        hour = min(23, max(0, int(cfg.get("hour", 9))))
        minute = min(59, max(0, int(cfg.get("minute", 0))))
    except (TypeError, ValueError):
        weekday, hour, minute = 0, 9, 0
    return now.weekday() == weekday and (now.hour, now.minute) >= (hour, minute)


async def run_weekly_digest_if_due(
    session_factory, config, *, now: datetime | None = None,
    notify: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """周期任务入口：默认关（enabled=False）直接跳过；影子开只生成+审计
    不发送；真发送经 notify 注入（通知层），当周只发一次（审计去重）。
    任何失败只返回 error，不抛给周期调度。"""
    current = now or datetime.now().replace(tzinfo=None)
    try:
        settings = (config.global_settings() or {}) if config is not None else {}
    except Exception:  # noqa: BLE001
        settings = {}
    cfg = settings.get("weekly_digest") or {}
    if not cfg.get("enabled", False):
        return {"status": "disabled"}
    if not weekly_digest_due(cfg, current):
        return {"status": "not_due"}
    shadow = bool(cfg.get("shadow_mode", True))
    iso = current.isocalendar()
    target = f"weekly_digest:{iso[0]}-W{iso[1]:02d}"
    action = "weekly_digest.shadow" if shadow else "weekly_digest.sent"
    try:
        async with session_factory() as session:
            done = await session.scalar(
                select(AuditLog.id).where(
                    AuditLog.action.in_(
                        ("weekly_digest.shadow", "weekly_digest.sent")),
                    AuditLog.target == target).limit(1))
            if done is not None:
                return {"status": "already_done", "target": target}
            digest = await weekly_digest(session, now=current)
            delivered = None
            if not shadow:
                if notify is None:
                    return {"status": "no_notifier", "target": target,
                            "digest": digest}
                delivered = bool(await notify(digest["text"], digest))
            add_audit(session, member_id=None, action=action, target=target,
                      detail={"text": digest["text"], "shadow": shadow,
                              "delivered": delivered,
                              "new_habits": digest["new_habits"],
                              "adoption_rate":
                                  digest["proposals"]["adoption_rate"]})
            await session.commit()
        return {"status": "shadow" if shadow else "sent", "target": target,
                "delivered": delivered, "digest": digest}
    except Exception as exc:  # noqa: BLE001 - 周报失败不阻塞周期任务
        return {"status": "error", "target": target, "error": str(exc)[:300]}
