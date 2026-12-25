"""M0/F1 状态变化来源归因（V2.0 3.3）。

启发式规则，须按协议实测校准；归因不准时宁可 unknown 不学习，
也不能让 Agent 学习自己的动作（证据自我累积）。
"""

from __future__ import annotations

from typing import Any

ORIGINS = ("agent", "ha_automation", "human_ui", "human_physical", "unknown")
# §10.4 来源归因：人工来源先分 trusted / unknown / conflict，只有 trusted 参与学习
HUMAN_ORIGINS = frozenset({"human_ui", "human_physical"})
TRUSTED, UNKNOWN, CONFLICT = "trusted", "unknown", "conflict"
# 无 context 时可判为物理操作的域（开关/面板/遥控类）
_PHYSICAL_DOMAINS = frozenset({"light", "switch", "cover", "climate", "fan", "media_player"})


def classify_origin(
    context: dict[str, Any] | None,
    *,
    entity_id: str = "",
    agent_ha_user_id: str = "",
    matched_agent_action: bool = False,
) -> str:
    """按 HA context 归因。matched_agent_action 为延迟兜底匹配结果。"""
    if matched_agent_action:
        return "agent"
    ctx = context or {}
    user_id = str(ctx.get("user_id") or "")
    parent_id = str(ctx.get("parent_id") or "")
    if user_id and agent_ha_user_id and user_id == str(agent_ha_user_id):
        return "agent"
    if parent_id and not user_id:
        return "ha_automation"
    if user_id:
        return "human_ui"
    if not parent_id and entity_id.split(".", 1)[0] in _PHYSICAL_DOMAINS:
        # V2.0 3.3：user/parent 均空且为开关/面板类设备 -> 物理操作。
        # 注意部分自动化可能不带 parent_id，须按协议实测校准（见文档注意事项）。
        return "human_physical"
    return "unknown"


def attribution_of(origin: str, *, conflict: bool = False) -> str | None:
    """§10.4 来源归因：非人工返回 None；与 Agent 动作冲突 -> conflict；
    human_ui（HA user 可信）-> trusted；human_physical（user/parent 皆空，不能单独证明）-> unknown。
    unknown/conflict 只记录（事件日志保留 origin），不学习。"""
    if origin not in HUMAN_ORIGINS:
        return None
    if conflict:
        return CONFLICT
    return TRUSTED if origin == "human_ui" else UNKNOWN


def should_learn(origin: str, *, conflict: bool = False) -> bool:
    return attribution_of(origin, conflict=conflict) == TRUSTED
