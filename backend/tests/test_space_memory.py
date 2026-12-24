from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import Member, Space, utcnow
from app.memory.service import (
    decay_space_profiles,
    get_space_profile,
    record_space_observation,
)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _make_space(session) -> Space:
    member = Member(username="dad", display_name="爸爸", password_hash="x")
    session.add(member)
    await session.commit()
    await session.refresh(member)
    space = Space(name="客厅", primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)
    return space


async def test_record_create_and_accumulate(session) -> None:
    space = await _make_space(session)
    first = await record_space_observation(session, space.id, "evening", "climate_temp", "26")
    assert first["evidence_count"] == 1
    assert first["key"] == f"space.{space.id}.evening.climate_temp"
    assert first["scope"] == "space"
    assert first["category"] == "environment"
    assert first["readiness"] == "observe"

    second = await record_space_observation(session, space.id, "evening", "climate_temp", "25", now=utcnow() + timedelta(days=1))
    assert second["id"] == first["id"]
    # climate_temp 按样本中位数聚合：[26, 25] -> 25.5
    assert second["value"] == "25.5"
    assert second["evidence_count"] == 2

    media = await record_space_observation(session, space.id, "night", "media", "tv_on")
    assert media["category"] == "device"


async def test_record_rejects_invalid_bucket_and_dimension(session) -> None:
    space = await _make_space(session)
    with pytest.raises(HTTPException) as exc:
        await record_space_observation(session, space.id, "brunch", "light", "on")
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException) as exc:
        await record_space_observation(session, space.id, "evening", "smell", "good")
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException) as exc:
        await record_space_observation(session, 9999, "evening", "light", "on")
    assert exc.value.status_code == 404


async def test_profile_readiness_tiers(session) -> None:
    space = await _make_space(session)
    base = utcnow()
    for i in range(2):
        await record_space_observation(session, space.id, "morning", "curtain", "80", now=base + timedelta(days=i))
    for i in range(4):
        await record_space_observation(session, space.id, "evening", "light", "on", now=base + timedelta(days=i))
    for i in range(8):
        await record_space_observation(session, space.id, "night", "climate_mode", "sleep", now=base + timedelta(days=i))

    profile = await get_space_profile(session, space.id)
    by_dim = {p["dimension"]: p for p in profile}
    assert by_dim["curtain"]["readiness"] == "observe"
    assert by_dim["light"]["readiness"] == "propose"
    assert by_dim["climate_mode"]["readiness"] == "auto"
    assert by_dim["light"]["evidence_count"] == 4
    assert by_dim["light"]["updated_at"] is not None

    evening_only = await get_space_profile(session, space.id, "evening")
    assert [p["dimension"] for p in evening_only] == ["light"]


async def test_decay_halves_and_deletes(session) -> None:
    space = await _make_space(session)
    now = utcnow()
    # 40 天未更新、证据 8 -> 减半为 4
    for i in range(8):
        row = await record_space_observation(session, space.id, "evening", "light", "on", now=now + timedelta(days=i))
    # 100 天未更新、证据 1 -> 删除
    await record_space_observation(session, space.id, "morning", "curtain", "50")
    # 新鲜条目不受影响
    await record_space_observation(session, space.id, "night", "media", "off")

    from sqlalchemy import select

    from app.db.models import MemberPreference

    rows = (
        await session.scalars(
            select(MemberPreference).where(MemberPreference.scope == "space")
        )
    ).all()
    for r in rows:
        # F8：本用例验证无季节标记的原行为，剥掉观察写入的季节标记
        r.value_json = "{}"
        if r.key.endswith(".light"):
            r.updated_at = now - timedelta(days=40)
        elif r.key.endswith(".curtain"):
            r.updated_at = now - timedelta(days=100)
    await session.commit()

    result = await decay_space_profiles(session, now=now)
    assert result == {"scanned": 3, "decayed": 1, "deleted": 1, "frozen": 0}

    profile = await get_space_profile(session, space.id)
    by_dim = {p["dimension"]: p for p in profile}
    assert by_dim["light"]["evidence_count"] == 4
    assert "curtain" not in by_dim
    assert by_dim["media"]["evidence_count"] == 1
    assert row["evidence_count"] == 8
