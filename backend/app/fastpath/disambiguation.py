from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

"""实体消歧与置信度分级：纯函数，供引擎接线，不做任何执行决策的升级。

安防硬规则不在本模块：开锁/解除报警/关摄像头等由前置拦截
（intercept）与 ActionGuard 决定，封顶等级不可绕过。本模块的
grade_for_confidence 只在置信度维度上降级——低置信落慢路径、
中置信或高代价要确认；它返回 "execute" 仅表示「置信度这一关
过了」，调用方仍须先过拦截与 ActionGuard，绝不能拿本模块的
结论去放行安防动作。
"""

# matched 取值 → 基础置信度。精确命中最高；别名命中次之（说法是
# 用户/词库给的，但不是实体本名）；模糊/子串命中明显降档；未命中
# 只留底分，未知取值按保守的中间低分处理，不猜调用方意图。
_MATCH_BASE: dict[str, float] = {
    "exact": 0.95,
    "精确": 0.95,
    "alias": 0.90,
    "别名": 0.90,
    "fuzzy": 0.65,
    "partial": 0.65,
    "substring": 0.65,
    "模糊": 0.65,
    "none": 0.10,
    "": 0.10,
    "未命中": 0.10,
}
_UNKNOWN_MATCH_BASE = 0.50

_AMBIGUOUS_PENALTY = 0.25
_RESIDUE_PENALTY = 0.30
_EXTRA_ENTITY_PENALTY = 0.05
_MAX_EXTRA_ENTITY_PENALTY = 0.15

# 分级阈值：>= EXECUTE 才能（低代价时）直接执行；>= CONFIRM 要
# 用户确认；以下连确认都不值得问，落慢路径理解完整语义。
EXECUTE_THRESHOLD = 0.85
CONFIRM_THRESHOLD = 0.50


def _field(candidate: Any, *names: str) -> str:
    """dict 与对象属性两种候选形态统一取值，缺失/None 按空串。"""
    for name in names:
        value = (
            candidate.get(name)
            if isinstance(candidate, Mapping)
            else getattr(candidate, name, None)
        )
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _room_tier(candidate: Any, hint: str) -> int:
    """房间匹配档位：区域精确匹配 2，区域/名称子串匹配 1，无 0。"""
    if not hint:
        return 0
    # area_name 为约定字段；area/room/area_id 兼容现有 EntityRef 等形态。
    area = _field(candidate, "area_name", "area", "room", "area_id")
    if area:
        if area.casefold() == hint.casefold():
            return 2
        if hint.casefold() in area.casefold() or area.casefold() in hint.casefold():
            return 1
    # 区域未知时，名称里带房间词（如「客厅灯」）也算弱匹配。
    name = _field(candidate, "name", "display_name", "alias")
    if name and hint.casefold() in name.casefold():
        return 1
    return 0


def _usage(candidate: Any, usage_counts: Mapping[str, Any] | None) -> float:
    if not usage_counts:
        return 0.0
    for key in (
        _field(candidate, "entity_id", "id"),
        _field(candidate, "name", "display_name", "alias"),
    ):
        if key and key in usage_counts:
            try:
                return max(0.0, float(usage_counts[key]))
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def rank_candidates(
    candidates: Iterable[Any],
    *,
    room_hint: str = "",
    usage_counts: Mapping[str, Any] | None = None,
) -> list[Any]:
    """同名候选排序：房间上下文匹配优先，其次历史使用频率高优先，
    最后按名称（再 entity_id）稳定排序，保证结果确定。

    候选可以是 dict 或对象，含 entity_id/name/area_name/domain
    （domain 只透传，不参与排序）。usage_counts 以 entity_id 为键
    （缺失时回退到 name 键）。不改入参，返回新列表。
    """
    hint = (room_hint or "").strip()
    return sorted(
        candidates,
        key=lambda c: (
            -_room_tier(c, hint),
            -_usage(c, usage_counts),
            _field(c, "name", "display_name", "alias").casefold(),
            _field(c, "entity_id", "id"),
        ),
    )


def confidence_for(
    *,
    matched: str,
    ambiguous: bool,
    residue_ok: bool,
    entity_count: int,
) -> float:
    """解析置信度 0-1：精确匹配高，模糊/多候选/残余不净逐项降低。

    matched 取 "exact"/"alias"/"fuzzy"（或中文「精确」/「别名」/
    「模糊」）；ambiguous 表示消歧后仍分不清；residue_ok 表示
    句子残余部分已被完整消费（False 说明有没解析掉的词，可能
    藏着限定/否定，扣分最重）；entity_count 为最终候选实体数，
    0 个直接压到低分，多个逐个扣分（封顶）。
    """
    base = _MATCH_BASE.get((matched or "").strip().casefold(), _UNKNOWN_MATCH_BASE)
    score = base
    if ambiguous:
        score -= _AMBIGUOUS_PENALTY
    if not residue_ok:
        score -= _RESIDUE_PENALTY
    if entity_count <= 0:
        score = min(score, 0.10)
    elif entity_count > 1:
        score -= min(
            _EXTRA_ENTITY_PENALTY * (entity_count - 1),
            _MAX_EXTRA_ENTITY_PENALTY,
        )
    return round(max(0.0, min(1.0, score)), 4)


def grade_for_confidence(conf: float, *, high_cost: bool) -> str:
    """置信度分级："execute" / "confirm" / "slow_path"。

    低置信（< 0.50）落慢路径；中置信要确认；高代价动作无论
    置信多高都至少确认（只降级、不升级）；高置信且低代价才执行。

    注意：本分级不绕过安防硬规则——安防动作由拦截/ActionGuard
    决定并封顶，调用方须先过那一关，本函数只做置信度降级。
    """
    if conf < CONFIRM_THRESHOLD:
        return "slow_path"
    if high_cost or conf < EXECUTE_THRESHOLD:
        return "confirm"
    return "execute"
