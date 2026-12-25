"""V1.7-e 主动调节场景（服务层）：场景注册表 + 计划生成，不接真实设备执行。

计划生成结合空间画像（get_space_profile）：readiness=observe 只进计划标注不执行，
propose 进 L2（L2a/L2b 按场景默认），auto 才允许 L1；全部过 decide_grade 硬规则。
返回计划列表，执行由提案/ActionGuard 链路负责。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.grading import decide_grade
from app.db.models import Space
from app.memory.service import get_space_profile

# 每条场景：触发条件描述、默认分级（证据不足时的保守档）、涉及维度、动作代价、动作类型
SCENES: dict[str, dict[str, Any]] = {
    "arrive_home": {"name": "到家迎宾", "trigger": "成员到家且空间有人", "default_grade": "L2a",
                    "dimensions": ["light", "climate_temp", "curtain"], "cost": "low", "kind": "adjust"},
    "leave_home": {"name": "离家收尾", "trigger": "全员离家", "default_grade": "L2b",
                   "dimensions": ["light", "climate_temp", "curtain"], "cost": "high", "kind": "shutdown"},
    "bedtime": {"name": "睡前模式", "trigger": "作息睡前时间到", "default_grade": "L2a",
                "dimensions": ["light", "climate_temp", "curtain", "media"], "cost": "low", "kind": "adjust"},
    "wake_up": {"name": "起床模式", "trigger": "作息起床前 15 分钟", "default_grade": "L2a",
                "dimensions": ["curtain", "light", "climate_temp"], "cost": "low", "kind": "adjust"},
    "temp_drift": {"name": "温度漂移", "trigger": "室温偏离偏好 ±1.5 度持续 15 分钟", "default_grade": "L1",
                   "dimensions": ["climate_temp"], "cost": "low", "kind": "adjust"},
    "air_quality": {"name": "空气质量", "trigger": "PM2.5/CO2 超阈值且有人在场", "default_grade": "L2a",
                    "dimensions": ["fresh_air"], "cost": "low", "kind": "adjust"},
    "humidity": {"name": "湿度维持", "trigger": "湿度出舒适区持续 30 分钟", "default_grade": "L2a",
                 "dimensions": ["humidity"], "cost": "low", "kind": "adjust"},
    "lighting": {"name": "光照补足", "trigger": "学习/阅读时段照度不足或黄昏", "default_grade": "L2a",
                 "dimensions": ["light"], "cost": "low", "kind": "adjust"},
    "sunlight": {"name": "日照管理", "trigger": "夏季午后西晒或冬季取暖时段", "default_grade": "L2a",
                 "dimensions": ["curtain"], "cost": "low", "kind": "adjust"},
    "movie": {"name": "观影模式", "trigger": "电视/投影开启", "default_grade": "L2a",
              "dimensions": ["light", "curtain", "climate_mode"], "cost": "low", "kind": "adjust"},
    "cooking": {"name": "做饭模式", "trigger": "厨房活动 + 油烟信号", "default_grade": "L2a",
                "dimensions": ["fresh_air"], "cost": "low", "kind": "adjust"},
    "shower": {"name": "洗澡模式", "trigger": "卫生间湿度骤升", "default_grade": "L1",
               "dimensions": ["fresh_air", "humidity"], "cost": "low", "kind": "adjust"},
    "night_path": {"name": "夜间起夜", "trigger": "夜间走廊/卫生间人体感应", "default_grade": "L1",
                   "dimensions": ["light"], "cost": "low", "kind": "adjust"},
    "vacancy_saving": {"name": "无人节能", "trigger": "空间无人超 30 分钟", "default_grade": "L2a",
                       "dimensions": ["light", "climate_temp"], "cost": "low", "kind": "adjust"},
}

# readiness -> 置信度近似，喂 decide_grade；observe 低于 0.5 自然落 L3（只标注）
_READINESS_CONFIDENCE = {"observe": 0.3, "propose": 0.65, "auto": 0.9}


async def build_adjustment_plan(
    session: AsyncSession,
    scene_key: str,
    space_id: int,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成动作计划（不执行）。context 可含 time_bucket、overrides_manual、explicit。"""
    scene = SCENES.get(scene_key)
    if scene is None:
        raise ValueError(f"未知场景: {scene_key}")
    context = context or {}
    space = await session.get(Space, space_id)
    room_type = space.room_type if space is not None else "normal"
    profile = await get_space_profile(session, space_id, context.get("time_bucket"))
    by_dimension = {entry["dimension"]: entry for entry in profile}

    actions: list[dict[str, Any]] = []
    for dimension in scene["dimensions"]:
        entry = by_dimension.get(dimension)
        if entry is None:
            actions.append({
                "dimension": dimension, "target_value": None, "readiness": "observe",
                "grade": "L3", "timeout_default": "skip", "executable": False,
                "reasons": ["无空间画像，只观察"],
            })
            continue
        readiness = entry["readiness"]
        decision = decide_grade(
            _READINESS_CONFIDENCE[readiness],
            scene["cost"],
            room_type=room_type,
            action_kind=scene["kind"],
            overrides_manual=bool(context.get("overrides_manual")),
            explicit=bool(context.get("explicit")),
            feedback_count=int(entry.get("evidence_count") or 0),
            readiness=readiness,
            signals_fresh=bool(context.get("signals_fresh", True)),
            l1_enabled=bool(context.get("l1_enabled", True)),
        )
        grade = decision["grade"]
        # 场景默认档封顶：证据再足也不超过场景设计上限（L2b 场景不自动升 L1）。
        # 学习不能突破场景上限，因此不再对 readiness=auto 豁免。
        rank = {"L1": 0, "L2a": 1, "L2b": 2, "L3": 3}
        if grade in rank and rank[grade] < rank[scene["default_grade"]]:
            grade = scene["default_grade"]
        actions.append({
            "dimension": dimension,
            "target_value": entry["value"],
            "readiness": readiness,
            "evidence_count": entry["evidence_count"],
            "grade": grade,
            "timeout_default": "execute" if grade in ("L1", "L2a", "explicit") else "skip",
            "executable": grade in ("L1", "L2a", "L2b", "explicit"),
            "reasons": decision["reasons"],
        })
    return {
        "scene_key": scene_key,
        "scene_name": scene["name"],
        "trigger": scene["trigger"],
        "space_id": space_id,
        "room_type": room_type,
        "actions": actions,
    }
