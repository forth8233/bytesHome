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

# F7 决策快照记录的分级阈值版本；改 decide_grade 门槛/硬规则时同步递增
THRESHOLD_VERSION = "grading-v2.0-7.1-1"


def _cap(grade: str, ceiling: str) -> str:
    return _RANK_GRADE[max(_GRADE_RANK[grade], _GRADE_RANK[ceiling])]


def confidence_from_feedback(adopted: int, rejected: int, undone: int = 0) -> float:
    """V2.0 7.1：p=(采纳+1)/(采纳+拒绝+撤销+2)，只计人的明确反馈。

    零反馈 p=0.5 但样本不足，decide_grade 凭 feedback_count 拦到 L2b。
    """
    return (adopted + 1) / (adopted + rejected + undone + 2)


def decide_grade(
    confidence: float,
    action_cost: str = "low",
    *,
    room_type: str = "normal",
    action_kind: str = "adjust",
    overrides_manual: bool = False,
    explicit: bool = False,
    feedback_count: int | None = None,
    readiness: str | None = None,
    signals_fresh: bool = True,
    l1_enabled: bool = True,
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

    # M0/F4 冷启动门槛（V2.0 7.1）：样本不足不进默认执行
    if feedback_count is not None and feedback_count < 3 and grade in ("L1", "L2a"):
        grade = "L2b"
        reasons.append("人的反馈不足 3 次，冷启动只确认")
    # 学习得到的习惯（带 readiness）不直接进 L1，无论证据多少：学习不扩大授权（V2.3 §10）。
    # M0 期间 L1 关闭时，学习结果也不走 L2a 默认执行，直接 L2b。
    if grade == "L1" and readiness is not None:
        ok_feedback = feedback_count is None or feedback_count >= 3
        grade = "L2a" if (ok_feedback and l1_enabled) else "L2b"
        reasons.append("学习结果不直接进 L1，最高 L2a")
    if not signals_fresh and grade in ("L1", "L2a", "L2b"):
        grade = _cap(grade, "L2b") if grade != "L1" else "L2a"
        if feedback_count is not None and feedback_count < 3:
            grade = "L2b"
        reasons.append("情境信号缺失或不新鲜，降一级")
    if grade == "L1" and not l1_enabled:
        grade = "L2b"
        reasons.append("M0 期间 L1 关闭")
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

    recent_decisions 按时间从旧到新，取值 approved/rejected/undone/timeout。
    M0/F2：timeout（沉默）不计采纳、不喂升档，直接剔除。
    只返回建议，不修改任何存量提案；L3 不再降，L1 不再升。
    """
    if current_grade not in _GRADE_RANK:
        raise ValueError(f"未知 grade: {current_grade}")
    recent_decisions = [d for d in recent_decisions if d != "timeout"]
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


# ---------- M3 L1 评估门槛（V2.0 14.2：≥60 次执行且撤销率 <5% 才建议开） ----------

L1_MIN_EXECUTIONS = 60
L1_MAX_UNDO_RATE = 0.05


def l1_eligibility_from_counts(
    executed: int,
    undone: int = 0,
    manual_reverted: int = 0,
    *,
    scene_key: str | None = None,
    m0_l1_enabled: bool = False,
) -> dict[str, Any]:
    """按场景统计的 L1 资格判定：只建议、不自动开。

    executed 为该场景已执行条目数；undone 为一键撤销数；
    manual_reverted 为执行后被手动改回数。两者合计为「撤销」分子。
    达标（executed>=60 且撤销率<5%）只返回 recommend_open=True，
    M0 L1 开关保持原状（m0_l1_enabled 原样回显，绝不自动打开）。
    """
    executed = max(0, int(executed))
    undone = max(0, int(undone))
    manual_reverted = max(0, int(manual_reverted))
    negative = undone + manual_reverted
    undo_rate = (negative / executed) if executed else None
    eligible = executed >= L1_MIN_EXECUTIONS and undo_rate is not None \
        and undo_rate < L1_MAX_UNDO_RATE
    reasons: list[str] = []
    if executed < L1_MIN_EXECUTIONS:
        reasons.append(f"执行 {executed} 次，未达 {L1_MIN_EXECUTIONS} 次门槛")
    if undo_rate is not None and undo_rate >= L1_MAX_UNDO_RATE:
        reasons.append(f"撤销率 {undo_rate:.1%}，未低于 {L1_MAX_UNDO_RATE:.0%}")
    if eligible:
        reasons.append("达标，建议人工评估打开 L1（不自动开）")
    return {
        "scene_key": scene_key,
        "executed": executed,
        "undone": undone,
        "manual_reverted": manual_reverted,
        "undo_rate": round(undo_rate, 4) if undo_rate is not None else None,
        "eligible": eligible,
        "recommend_open": eligible,
        "auto_open": False,
        "m0_l1_enabled": bool(m0_l1_enabled),
        "min_executions": L1_MIN_EXECUTIONS,
        "max_undo_rate": L1_MAX_UNDO_RATE,
        "reasons": reasons,
    }
