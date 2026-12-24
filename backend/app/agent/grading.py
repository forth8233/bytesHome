"""V1.7-d 主动分级：置信度 × 动作代价 → L1/L2a/L2b/L3，纯函数不依赖 LLM。

- L1 直接执行：高置信 + 低代价可逆
- L2a 默认执行：中置信 + 低代价，卡片忽略超时默认执行，可一键撤销
- L2b 确认才执行：高代价或难逆，忽略默认不执行（现有行为的默认值）
- L3 只提醒：低置信，或涉及他人/安全提醒类

硬规则（代码层，不靠模型自觉）：
- 老人/儿童房（room_type=elderly/child）不进 L1，封顶 L2a
- 安防动作（action_kind=security：开锁/解除报警/关摄像头）封顶 L2b
- 关机类（shutdown）与覆盖手动调整（overrides_manual）不进 L1/L2a，封顶 L2b
- 显式指令（explicit=True）绕过分级，返回 "explicit" 立即执行
"""

from __future__ import annotations

from typing import Any

GRADES = ("L1", "L2a", "L2b", "L3")
# 数值越大越保守；封顶 = 取更保守者
_GRADE_RANK = {"L1": 0, "L2a": 1, "L2b": 2, "L3": 3}
_RANK_GRADE = {rank: grade for grade, rank in _GRADE_RANK.items()}

PROTECTED_ROOM_TYPES = {"elderly", "child"}


def _cap(grade: str, ceiling: str) -> str:
    return _RANK_GRADE[max(_GRADE_RANK[grade], _GRADE_RANK[ceiling])]


def decide_grade(
    confidence: float,
    action_cost: str = "low",
    *,
    room_type: str = "normal",
    action_kind: str = "adjust",
    overrides_manual: bool = False,
    explicit: bool = False,
) -> dict[str, Any]:
    """confidence 0~1（用户会授权的概率）；action_cost: low/high。

    返回 {grade, timeout_default, reasons}；explicit 时 grade="explicit"。
    """
    if explicit:
        return {"grade": "explicit", "timeout_default": "execute", "reasons": ["显式指令绕过分级"]}
    confidence = max(0.0, min(1.0, confidence))
    reasons: list[str] = []
    if confidence < 0.5:
        grade = "L3"
        reasons.append("低置信只提醒")
    elif action_cost == "high":
        grade = "L2b"
        reasons.append("高代价确认才执行")
    elif confidence >= 0.85:
        grade = "L1"
        reasons.append("高置信低代价直接执行")
    else:
        grade = "L2a"
        reasons.append("中置信低代价默认执行可撤销")

    if room_type in PROTECTED_ROOM_TYPES:
        capped = _cap(grade, "L2a")
        if capped != grade:
            reasons.append("老人/儿童房不进 L1")
        grade = capped
    if action_kind == "security":
        capped = _cap(grade, "L2b")
        if capped != grade:
            reasons.append("安防封顶 L2b")
        grade = capped
    if action_kind == "shutdown":
        capped = _cap(grade, "L2b")
        if capped != grade:
            reasons.append("关机类不进 L1/L2a")
        grade = capped
    if overrides_manual:
        capped = _cap(grade, "L2b")
        if capped != grade:
            reasons.append("覆盖手动调整不进 L1/L2a")
        grade = capped

    return {
        "grade": grade,
        "timeout_default": "execute" if grade in ("L1", "L2a") else "skip",
        "reasons": reasons,
    }


def suggest_grade_adjustment(
    current_grade: str,
    recent_decisions: list[str],
) -> dict[str, Any]:
    """升降档建议：连续采纳 5 次升一档，连续拒绝/撤销 3 次降一档。

    recent_decisions 按时间从旧到新，取值 approved/rejected/undone。
    只返回建议，不修改任何存量提案；L3 不再降，L1 不再升。
    """
    if current_grade not in _GRADE_RANK:
        raise ValueError(f"未知 grade: {current_grade}")
    streak_kind: str | None = None
    streak = 0
    for decision in reversed(recent_decisions):
        kind = "approved" if decision == "approved" else "negative"
        if streak_kind is None:
            streak_kind, streak = kind, 1
        elif kind == streak_kind:
            streak += 1
        else:
            break
    suggested = current_grade
    reason = "证据不足，保持现档"
    if streak_kind == "approved" and streak >= 5 and _GRADE_RANK[current_grade] > 0:
        suggested = _RANK_GRADE[_GRADE_RANK[current_grade] - 1]
        reason = f"连续采纳 {streak} 次，建议升档"
    elif streak_kind == "negative" and streak >= 3 and _GRADE_RANK[current_grade] < 3:
        suggested = _RANK_GRADE[_GRADE_RANK[current_grade] + 1]
        reason = f"连续拒绝/撤销 {streak} 次，建议降档"
    return {
        "current_grade": current_grade,
        "suggested_grade": suggested,
        "changed": suggested != current_grade,
        "streak": streak,
        "reason": reason,
    }
