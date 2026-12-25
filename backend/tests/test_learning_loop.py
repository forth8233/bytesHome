from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import AuditLog, Member, MemberPreference, Proposal, ReasoningTrace, Space, utcnow
from app.memory.learning import export_replay_cases_json, list_replay_cases, weekly_digest
from app.memory.service import (
    delete_habit,
    get_space_profile,
    habits_overview,
    record_space_observation,
    season_for,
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


async def _member(session, username="dad", role="member") -> Member:
    member = Member(username=username, display_name=username, password_hash="x", role=role)
    session.add(member)
    await session.commit()
    await session.refresh(member)
    return member


def _proposal(member_id, status, *, grade="L2b", at=None, undone=False) -> Proposal:
    at = at or utcnow()
    return Proposal(
        dedupe_key=f"scene-{status}-{at.timestamp()}",
        entity_id="light.living",
        source="proposal",
        grade=grade,
        suggestion="开客厅灯",
        actions_json=json.dumps([{"domain": "light", "service": "turn_on",
                                  "entity_id": "light.living"}]),
        status=status,
        member_id=member_id,
        reject_reason="不需要" if status == "rejected" else None,
        execution_result=json.dumps({"auto_executed": True, "undone": True}) if undone else None,
        created_at=at,
        operated_at=at,
        updated_at=at,
    )


async def test_replay_cases_from_rejected_undone_and_audit(session) -> None:
    member = await _member(session)
    now = utcnow()
    session.add_all([
        _proposal(member.id, "rejected", at=now - timedelta(hours=2)),
        _proposal(member.id, "executed", at=now - timedelta(hours=1), undone=True),
        _proposal(member.id, "executed", at=now),  # 正常执行不进错例
        AuditLog(member_id=member.id, action="adjustment.manual_revert",
                 target="light.living",
                 detail_json=json.dumps({"scene": "movie", "entity_id": "light.living"}),
                 created_at=now),
    ])
    await session.commit()

    cases = await list_replay_cases(session, limit=10)
    assert [c["outcome"] for c in cases] == ["manual_revert", "undone", "rejected"]
    rejected = cases[-1]
    assert rejected["scene"].startswith("scene-rejected")
    assert rejected["actions"][0]["service"] == "turn_on"
    assert rejected["reason"] == "不需要"

    exported = json.loads(await export_replay_cases_json(session))
    assert exported["count"] == 3
    assert exported["cases"][0]["outcome"] == "manual_revert"


async def test_weekly_digest(session) -> None:
    member = await _member(session)
    now = datetime(2026, 12, 24, 22, 0, 0)
    space = Space(name="客厅", primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)
    await record_space_observation(session, space.id, "evening", "light", "on", now=now)
    # 连续采纳 5 次 L2b -> 升档建议
    for i in range(5):
        session.add(_proposal(member.id, "executed", grade="L2b",
                              at=now - timedelta(days=1, hours=i)))
    session.add(_proposal(member.id, "rejected", grade="L2a", at=now - timedelta(hours=3)))
    session.add(AuditLog(member_id=member.id, action="reminder.sent", target="x",
                         detail_json="{}", created_at=now - timedelta(days=2)))
    session.add(ReasoningTrace(trace_id="t1", kind="chat", provider="ollama",
                               model="ollama", input_tokens=100, output_tokens=50,
                               created_at=now - timedelta(days=1)))
    await session.commit()

    sent = []

    async def notify(text, digest):
        sent.append(text)

    digest = await weekly_digest(session, now=now, notify=notify)
    assert digest["new_habits"] >= 1
    assert digest["proposals"]["adopted"] == 5
    assert digest["proposals"]["rejected"] == 1
    assert digest["proposals"]["adoption_rate"] == round(5 / 6, 4)
    assert digest["reminders"] == 1
    assert digest["token_cost"]["input_tokens"] == 100
    assert digest["grade_suggestions"] and digest["grade_suggestions"][0]["suggested_grade"] == "L2a"
    assert "采纳率" in digest["text"] and sent == [digest["text"]]


async def test_habits_overview_and_delete_with_audit(session) -> None:
    admin = await _member(session, "admin", role="admin")
    member = await _member(session)
    space = Space(name="客厅", primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)
    await record_space_observation(session, space.id, "evening", "climate_temp", "26")
    session.add(MemberPreference(member_id=member.id, key="routine.bedtime", value="23:00",
                                 category="routine", scope="member"))
    await session.commit()

    overview = await habits_overview(session, admin)
    assert overview["category_counts"]["environment"] == 1
    assert overview["category_counts"]["routine"] == 1
    assert overview["member_count"] == 2  # 成员账号数，不是习惯条数
    assert overview["spaces"][0]["by_time_bucket"]["evening"][0]["dimension"] == "climate_temp"
    assert overview["spaces"][0]["readiness_counts"]["observe"] == 1

    habit_id = overview["spaces"][0]["profile"][0]["id"]
    result = await delete_habit(session, admin, habit_id)
    assert result["deleted"] is True
    audit = await session.scalar(
        select(AuditLog).where(AuditLog.action == "memory.habit_delete"))
    assert audit is not None and audit.target == f"preference:{habit_id}"
    assert await get_space_profile(session, space.id) == []


async def test_climate_temp_median_and_season(session) -> None:
    member = await _member(session)
    space = Space(name="卧室", primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)

    assert season_for(7) == "summer" and season_for(1) == "winter" and season_for(4) == "transition"
    # 夏季样本 26/25/27 -> 中位数 26；冬季样本 22/23 -> 22.5
    for value in ("26", "25", "27"):
        await record_space_observation(session, space.id, "night", "climate_temp", value,
                                       season="summer")
    for value in ("22", "23"):
        await record_space_observation(session, space.id, "night", "climate_temp", value,
                                       season="winter")

    summer = await get_space_profile(session, space.id, "night", season="summer")
    assert summer[0]["value"] == "26" and summer[0]["value_season"] == "summer"
    winter = await get_space_profile(session, space.id, "night", season="winter")
    assert winter[0]["value"] == "22.5" and winter[0]["sample_count"] == 2
    # 过渡季无同季样本 -> 回退全样本中位数 [22,23,25,26,27] -> 25
    transition = await get_space_profile(session, space.id, "night", season="transition")
    assert transition[0]["value"] == "25" and transition[0]["value_season"] == "all"

    # 非数值维度按季节记最近值，同季优先
    await record_space_observation(session, space.id, "evening", "curtain", "80", season="summer")
    await record_space_observation(session, space.id, "evening", "curtain", "20", season="winter")
    profile = await get_space_profile(session, space.id, "evening", season="summer")
    assert profile[0]["value"] == "80"


async def test_legacy_value_string_compat(session) -> None:
    member = await _member(session)
    space = Space(name="书房", primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)
    # 旧行：只有 value 字符串，无 value_json 样本结构
    session.add(MemberPreference(
        member_id=member.id, key=f"space.{space.id}.evening.climate_temp", value="24",
        domain="space", scope="space", category="environment", evidence_count=3))
    await session.commit()

    profile = await get_space_profile(session, space.id, "evening")
    assert profile[0]["value"] == "24"
    # 新观察把旧值并入全样本；旧样本无季节，同季新样本优先 -> 26
    recorded = await record_space_observation(session, space.id, "evening", "climate_temp", "26")
    assert recorded["value"] == "26" and recorded["evidence_count"] == 4
    # 无同季时回退全样本中位数 [24, 26] -> 25
    other = "summer" if recorded["season"] != "summer" else "winter"
    profile = await get_space_profile(session, space.id, "evening", season=other)
    assert profile[0]["value"] == "25" and profile[0]["value_season"] == "all"


def test_habits_api_requires_auth_and_returns_overview(client, auth_headers) -> None:
    assert client.get("/api/memory/habits").status_code == 401
    response = client.get("/api/memory/habits", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert set(body["category_counts"]) >= {"environment", "routine", "uncategorized"}
    assert "spaces" in body and "habits" in body
    missing = client.delete("/api/memory/habits/999999", headers=auth_headers)
    assert missing.status_code == 404
