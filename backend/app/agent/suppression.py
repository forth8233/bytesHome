"""M4 全局抑制仲裁（V2.0 6.10）+ 主动提醒中位数统计（14.2 M4 准出）。

仲裁纯函数：优先级 安全>离家>环境>作息>用能；同窗口非安全只发一条；
安静时段顺延合并（过期丢弃）；每人每日上限 5（安全不计）；拒绝冷却翻倍、
连拒 3 次降级；手动调整后 30 分钟不主动再动；客人留宿整套降一级；
无人在场不发舒适类。安全类豁免冷却、降级、条数上限、安静时段与
「同窗口一条」，不同安全事件并发分别送达。

中位数：每人每日主动提醒（不含安全）计数以审计
``proactive.reminder_sent`` 为据（detail 含 kind/category/safety），
统计每人每日中位数与全体 member-day 中位数，目标 ≤3 判定。
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from statistics import median
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.reminders import SAFETY_REMINDER_KINDS
from app.db.models import AuditLog, Member

PRIORITY = {"safety": 0, "leave_home": 1, "environment": 2,
            "routine": 3, "energy": 4}
# 场景 -> 仲裁类别
SCENE_CATEGORY = {
    "air_quality": "environment", "climate_comfort": "environment",
    "temp_drift": "environment", "humidity": "environment",
    "shower": "environment", "cooking": "environment",
    "movie": "environment", "lighting_sunlight": "environment",
    "lighting": "environment", "sunlight": "environment",
    "vacancy_saving": "energy", "leave_home": "leave_home",
    "bedtime": "routine", "wake_up": "routine",
    "child_not_home": "safety", "elder_inactive": "safety",
}
_GRADE_RANK = {"L1": 0, "L2a": 1, "L2b": 2, "L3": 3}
_RANK_GRADE = {v: k for k, v in _GRADE_RANK.items()}

DEFAULT_SUPPRESSION: dict[str, Any] = {
    "daily_cap": 5,
    "quiet_start": "22:30",
    "quiet_end": "07:00",
    "reject_cooldown_base_minutes": 30,
    "manual_yield_minutes": 30,
    "median_target": 3,
}


def downgrade_grade(grade: str, steps: int = 1) -> str:
    if grade not in _GRADE_RANK:
        return grade
    return _RANK_GRADE[min(3, _GRADE_RANK[grade] + steps)]


def is_safety(candidate: dict[str, Any]) -> bool:
    return bool(candidate.get("safety")) \
        or candidate.get("category") == "safety" \
        or candidate.get("kind") in SAFETY_REMINDER_KINDS \
        or candidate.get("scene_key") in SAFETY_REMINDER_KINDS


def _hhmm(value: Any, default: time) -> time:
    try:
        hour, minute = str(value).split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return default


def quiet_defer_until(now: datetime, cfg: dict[str, Any]) -> datetime | None:
    """now 在安静时段内返回顺延到的时刻（安静结束），否则 None。"""
    start = _hhmm(cfg.get("quiet_start"), time(22, 30))
    end = _hhmm(cfg.get("quiet_end"), time(7, 0))
    current = now.time()
    if start <= end:
        if start <= current < end:
            return now.replace(hour=end.hour, minute=end.minute,
                               second=0, microsecond=0)
        return None
    if current >= start:  # 跨午夜：今晚开始，明早结束
        return (now + timedelta(days=1)).replace(
            hour=end.hour, minute=end.minute, second=0, microsecond=0)
    if current < end:
        return now.replace(hour=end.hour, minute=end.minute,
                           second=0, microsecond=0)
    return None


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    return None


def arbitrate_candidates(
    candidates: list[dict[str, Any]], *, now: datetime,
    config: dict[str, Any] | None = None,
    daily_counts: dict[Any, int] | None = None,
    guest_mode: bool = False,
) -> dict[str, Any]:
    """对一批同窗口候选做 6.10 仲裁。

    candidate: {id/kind/scene_key, category, member_id, grade, safety,
    expires_at, consecutive_rejects, last_rejected_at,
    manual_adjusted_minutes_ago, occupied, comfort, window_key}
    返回 {allowed, deferred, suppressed}，每条带 decision/reason/
    adjusted_grade（deferred 带 defer_until）。
    """
    cfg = {**DEFAULT_SUPPRESSION, **(config or {})}
    counts = dict(daily_counts or {})
    defer_until = quiet_defer_until(now, cfg)
    ordered = sorted(
        candidates,
        key=lambda c: (0 if is_safety(c) else 1,
                       PRIORITY.get(str(c.get("category")
                                        or SCENE_CATEGORY.get(
                                            c.get("scene_key"), "routine")), 3)))
    allowed: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    window_taken: set[Any] = set()

    for cand in ordered:
        entry = dict(cand)
        category = str(cand.get("category")
                       or SCENE_CATEGORY.get(cand.get("scene_key"), "routine"))
        entry["category"] = category
        grade = str(cand.get("grade") or "L2b")
        entry["adjusted_grade"] = grade
        safety = is_safety(cand)
        entry["safety"] = safety

        def suppress(reason: str) -> None:
            suppressed.append({**entry, "decision": "suppressed",
                               "reason": reason})

        expires = _parse_dt(cand.get("expires_at"))
        if expires is not None and expires <= now:
            suppress("已过期，丢弃不补发")
            continue
        if safety:
            # 安全豁免：安静/上限/冷却/降级/同窗口一条全部不适用
            allowed.append({**entry, "decision": "allowed",
                            "reason": "安全类豁免抑制"})
            continue
        if cand.get("comfort", category == "environment") \
                and cand.get("occupied") is False:
            suppress("无人在场不发舒适类提醒")
            continue
        manual_ago = cand.get("manual_adjusted_minutes_ago")
        if manual_ago is not None and float(manual_ago) < float(
                cfg["manual_yield_minutes"]):
            suppress(f"手动调整后 {cfg['manual_yield_minutes']} 分钟内不主动再动")
            continue
        rejects = int(cand.get("consecutive_rejects") or 0)
        last_rejected = _parse_dt(cand.get("last_rejected_at"))
        if rejects > 0 and last_rejected is not None:
            cooldown = timedelta(minutes=float(
                cfg["reject_cooldown_base_minutes"]) * (2 ** (rejects - 1)))
            if now < last_rejected + cooldown:
                suppress(f"拒绝冷却中（连拒 {rejects} 次，冷却翻倍）")
                continue
        if rejects >= 3:
            entry["adjusted_grade"] = downgrade_grade(entry["adjusted_grade"])
            entry["downgrade_reason"] = "连拒 3 次降级"
        if guest_mode or cand.get("guest_mode"):
            entry["adjusted_grade"] = downgrade_grade(entry["adjusted_grade"])
            entry["downgrade_reason"] = (
                (entry.get("downgrade_reason") or "") + "客人留宿降一级").strip()
        member_key = cand.get("member_id")
        if counts.get(member_key, 0) >= int(cfg["daily_cap"]):
            suppress(f"每人每日主动提醒已达上限 {cfg['daily_cap']} 条（安全不计）")
            continue
        if defer_until is not None:
            if expires is not None and expires <= defer_until:
                suppress("安静时段顺延后已过期，丢弃")
            else:
                deferred.append({**entry, "decision": "deferred",
                                 "reason": "安静时段顺延合并",
                                 "defer_until": defer_until.isoformat()})
            continue
        window_key = cand.get("window_key", member_key)
        if window_key in window_taken:
            deferred.append({**entry, "decision": "deferred",
                             "reason": "同窗口非安全类只发一条，顺延"})
            continue
        window_taken.add(window_key)
        counts[member_key] = counts.get(member_key, 0) + 1
        allowed.append({**entry, "decision": "allowed", "reason": "仲裁通过"})
    return {"allowed": allowed, "deferred": deferred,
            "suppressed": suppressed, "daily_counts": counts}


# ---------- 主动提醒中位数（M4 准出：每人每日中位数 ≤3，不含安全） ----------

def median_from_daily_counts(
    daily_counts: dict[Any, dict[str, int]], *, target: float = 3,
) -> dict[str, Any]:
    """纯函数：{member_id: {date_iso: count}} -> 每人中位数 + 全体判定。"""
    per_member: dict[str, Any] = {}
    all_days: list[int] = []
    for member_id, days in (daily_counts or {}).items():
        values = [int(v) for v in (days or {}).values()]
        all_days.extend(values)
        med = float(median(values)) if values else None
        per_member[str(member_id)] = {
            "daily_counts": dict(days or {}),
            "median": med,
            "meets_target": med is not None and med <= target,
        }
    overall = float(median(all_days)) if all_days else None
    return {
        "per_member": per_member,
        "overall_median": overall,
        "target": target,
        "meets_target": overall is not None and overall <= target,
        "member_days": len(all_days),
        "excludes_safety": True,
    }


async def reminder_median_stats(
    session: AsyncSession, *, days: int = 28,
    end_day: date | None = None, target: float = 3,
) -> dict[str, Any]:
    """API 数据：近 days 天每人每日主动提醒（不含安全）中位数与 ≤3 判定。

    计数据审计 proactive.reminder_sent；无提醒的日子计 0（中位数口径
    为每人每日）。安全类（detail.safety 或 kind 属安全集）不计。
    """
    days = max(1, int(days))
    end = end_day or datetime.now().date()
    start = end - timedelta(days=days - 1)
    members = [m for m in (await session.scalars(
        select(Member).where(Member.enabled.is_(True)))).all()]
    daily: dict[Any, dict[str, int]] = {
        m.id: {(start + timedelta(days=i)).isoformat(): 0
               for i in range(days)} for m in members}
    rows = (await session.scalars(
        select(AuditLog).where(
            AuditLog.action == "proactive.reminder_sent",
            AuditLog.created_at >= datetime(start.year, start.month, start.day),
        ))).all()
    for row in rows:
        if row.member_id is None or row.member_id not in daily:
            continue
        try:
            detail = json.loads(row.detail_json or "{}")
        except (ValueError, TypeError):
            detail = {}
        if detail.get("safety") or detail.get("kind") in SAFETY_REMINDER_KINDS \
                or detail.get("category") == "safety":
            continue
        day = row.created_at.date().isoformat() if row.created_at else None
        if day in daily[row.member_id]:
            daily[row.member_id][day] += 1
    result = median_from_daily_counts(daily, target=target)
    result.update({"days": days, "start_day": start.isoformat(),
                   "end_day": end.isoformat(),
                   "source": "audit:proactive.reminder_sent"})
    return result


async def daily_reminder_count(
    session: AsyncSession, member_id: int | None, *, now: datetime,
) -> int:
    """某成员今日已发非安全主动提醒数（仲裁每日上限输入）。"""
    if member_id is None:
        return 0
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (await session.scalars(
        select(AuditLog).where(
            AuditLog.action == "proactive.reminder_sent",
            AuditLog.member_id == member_id,
            AuditLog.created_at >= start))).all()
    count = 0
    for row in rows:
        try:
            detail = json.loads(row.detail_json or "{}")
        except (ValueError, TypeError):
            detail = {}
        if detail.get("safety") or detail.get("category") == "safety":
            continue
        count += 1
    return count
