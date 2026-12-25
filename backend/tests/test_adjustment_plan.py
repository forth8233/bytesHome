from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.adjustment import SCENES, build_adjustment_plan
from app.db.base import Base
from app.db.models import Member, Space
from app.memory.service import record_space_observation


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


_counter = 0


async def _make_space(session, room_type: str = "normal") -> Space:
    global _counter
    _counter += 1
    member = Member(username=f"user{_counter}", display_name="爸爸", password_hash="x")
    session.add(member)
    await session.commit()
    await session.refresh(member)
    space = Space(name="客厅", room_type=room_type, primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)
    return space


async def _observe(session, space_id: int, dimension: str, value: str, times: int) -> None:
    # M0/F1：证据按自然日计，跨日喂观察
    from datetime import datetime, timedelta

    base = datetime(2026, 12, 1, 19, 0)
    for i in range(times):
        await record_space_observation(session, space_id, "evening", dimension, value,
                                       now=base + timedelta(days=i))


def test_scene_registry_complete() -> None:
    expected = {
        "arrive_home", "leave_home", "bedtime", "wake_up", "temp_drift", "air_quality",
        "humidity", "lighting", "sunlight", "movie", "cooking", "shower",
        "night_path", "vacancy_saving",
    }
    assert set(SCENES) == expected
    for scene in SCENES.values():
        assert scene["trigger"] and scene["default_grade"] in ("L1", "L2a", "L2b")


async def test_plan_readiness_grading_linkage(session) -> None:
    space = await _make_space(session)
    await _observe(session, space.id, "light", "on", 1)          # observe
    await _observe(session, space.id, "climate_temp", "26", 4)   # propose
    await _observe(session, space.id, "curtain", "50", 8)        # auto
    plan = await build_adjustment_plan(
        session, "arrive_home", space.id, {"time_bucket": "evening"}
    )
    by_dim = {a["dimension"]: a for a in plan["actions"]}
    assert by_dim["light"]["grade"] == "L3" and by_dim["light"]["executable"] is False
    assert by_dim["climate_temp"]["grade"] == "L2a"
    assert by_dim["climate_temp"]["target_value"] == "26"
    # 学习结果即使 auto 也不直接进 L1，最高 L2a（学习不扩大授权）
    assert by_dim["curtain"]["grade"] == "L2a"
    assert by_dim["curtain"]["executable"] is True


async def test_plan_hard_rule_caps(session) -> None:
    # 儿童房：auto 证据也不进 L1
    child = await _make_space(session, room_type="child")
    await _observe(session, child.id, "light", "on", 10)
    plan = await build_adjustment_plan(session, "lighting", child.id, {"time_bucket": "evening"})
    assert plan["actions"][0]["grade"] == "L2a"

    # 离家收尾是关机类：auto 证据封顶 L2b
    living = await _make_space(session)
    await _observe(session, living.id, "light", "off", 10)
    plan = await build_adjustment_plan(session, "leave_home", living.id, {"time_bucket": "evening"})
    light = {a["dimension"]: a for a in plan["actions"]}["light"]
    assert light["grade"] == "L2b" and light["timeout_default"] == "skip"
    # 无画像维度只观察标注
    curtain = {a["dimension"]: a for a in plan["actions"]}["curtain"]
    assert curtain["grade"] == "L3" and curtain["target_value"] is None

    with pytest.raises(ValueError):
        await build_adjustment_plan(session, "nope", living.id)
