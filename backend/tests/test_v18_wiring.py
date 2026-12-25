from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.proposals import process_expired_proposals
from app.db.base import Base
from app.db.models import AuditLog, Member, Proposal, ReasoningTrace, Space, utcnow
from app.events.models import ProcessedEvent
from app.memory import space_ingest
from app.memory.service import get_space_profile
from app.memory.space_ingest import SpaceMemorySink, ingest_state_change

SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.fixture()
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _make_space(factory) -> Space:
    async with factory() as session:
        member = Member(username="dad", display_name="爸爸", password_hash="x")
        session.add(member)
        await session.commit()
        await session.refresh(member)
        space = Space(
            name="客厅", primary_member_id=member.id, entity_prefix="living_room"
        )
        session.add(space)
        await session.commit()
        await session.refresh(space)
        return space


async def test_ingest_state_change_maps_space_dimensions_and_bucket(session_factory) -> None:
    space = await _make_space(session_factory)
    now = datetime(2026, 12, 24, 19, 30, tzinfo=SHANGHAI)
    async with session_factory() as session:
        recorded = await ingest_state_change(
            session,
            "climate.living_room_ac",
            "cool",
            {"temperature": 26.0},
            now,
            tz=SHANGHAI,
            origin="human_ui",  # §10.4：只有 trusted 来源参与学习
        )
        assert {(row["dimension"], row["value"]) for row in recorded} == {
            ("climate_temp", "26"),
            ("climate_mode", "cool"),
        }
        assert {row["time_bucket"] for row in recorded} == {"evening"}

        curtain = await ingest_state_change(
            session,
            "cover.window_1",
            "open",
            {"current_position": 80},
            now,
            area_name="客厅",
            tz=SHANGHAI,
            origin="human_ui",
        )
        assert [(row["dimension"], row["value"]) for row in curtain] == [("curtain", "80")]

        # 映射不到空间、未知状态、非目标 domain 都静默跳过
        assert await ingest_state_change(session, "light.bedroom", "on", {}, now) == []
        assert await ingest_state_change(
            session, "light.living_room_main", "unavailable", {}, now
        ) == []
        assert await ingest_state_change(
            session, "sensor.living_room_temp", "25", {}, now
        ) == []

        profile = await get_space_profile(session, space.id, "evening")
        assert {row["dimension"] for row in profile} == {
            "climate_temp",
            "climate_mode",
            "curtain",
        }


async def test_space_memory_sink_consumes_and_isolates_failures(
    session_factory, monkeypatch
) -> None:
    await _make_space(session_factory)
    queue: asyncio.Queue[ProcessedEvent] = asyncio.Queue()
    sink = SpaceMemorySink(session_factory, queue)
    await sink.start()
    try:
        await queue.put(
            ProcessedEvent(
                event_id="e1",
                entity_id="light.living_room_main",
                entity_name="客厅灯",
                domain="light",
                event_type="state_changed",
                old_state="off",
                new_state="on",
                occurred_at=datetime(2026, 12, 24, 11, 0, tzinfo=timezone.utc), origin="human_ui",
            )
        )
        await asyncio.wait_for(queue.join(), timeout=2)
        assert sink.recorded == 1

        async def broken_ingest(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(space_ingest, "ingest_state_change", broken_ingest)
        await queue.put(
            ProcessedEvent(
                event_id="e2",
                entity_id="light.living_room_main",
                entity_name="客厅灯",
                domain="light",
                event_type="state_changed",
                old_state="on",
                new_state="off",
                occurred_at=datetime(2026, 12, 24, 11, 1, tzinfo=timezone.utc),
            )
        )
        await asyncio.wait_for(queue.join(), timeout=2)
        assert sink.failed == 1
        assert sink._task is not None and not sink._task.done()
    finally:
        await sink.stop()


async def test_process_expired_proposals_only_times_out(session_factory) -> None:
    """超时一律不执行（L2a 并入 L2b 后）：过期提案含历史 L2a 执行型都只转 timeout。"""
    now = utcnow()
    async with session_factory() as session:
        member = Member(username="dad", display_name="爸爸", password_hash="x")
        session.add(member)
        await session.commit()
        await session.refresh(member)
        light = json.dumps([{"domain": "light", "service": "turn_on",
                             "entity_id": "light.entry", "data": {}}])
        proposals = [
            Proposal(
                dedupe_key="legacy-l2a",
                grade="L2a",
                timeout_default="execute",
                status="pending",
                member_id=member.id,
                notify_delivered=True,
                expire_at=now - timedelta(minutes=1),
                source="homecoming",
                entity_id="light.entry",
                actions_json=light,
            ),
            Proposal(
                dedupe_key="expired-l2b",
                grade="L2b",
                timeout_default="skip",
                status="pending",
                member_id=member.id,
                notify_delivered=True,
                expire_at=now - timedelta(minutes=1),
                source="homecoming",
                entity_id="light.entry",
                actions_json=light,
            ),
            Proposal(
                dedupe_key="not-expired",
                grade="L2b",
                timeout_default="skip",
                status="pending",
                member_id=member.id,
                notify_delivered=True,
                expire_at=now + timedelta(minutes=30),
                source="homecoming",
                entity_id="light.entry",
                actions_json=light,
            ),
        ]
        session.add_all(proposals)
        await session.commit()
        ids = [row.id for row in proposals]

        result = await process_expired_proposals(session, now)
        assert result["scanned"] == 2
        assert result["auto_approved"] == 0
        assert result["timed_out_ids"] == [ids[0], ids[1]]

        rows = {
            row.id: row
            for row in (await session.scalars(select(Proposal))).all()
        }
        assert rows[ids[0]].status == "timeout"
        assert rows[ids[1]].status == "timeout"
        assert rows[ids[2]].status == "pending"

        audits = list((await session.scalars(select(AuditLog))).all())
        assert {row.action for row in audits} == {"proposal.timeout"}

        # 幂等：再次处理不重复推进
        again = await process_expired_proposals(session, now)
        assert again["scanned"] == 0


async def test_cost_stats_endpoint(client, auth_headers) -> None:
    assert client.get("/api/stats/cost?days=7").status_code == 401
    assert client.get("/api/stats/cost?days=0", headers=auth_headers).status_code == 422

    from app.db.session import SessionFactory

    async with SessionFactory() as session:
        session.add(
            ReasoningTrace(
                trace_id="v18-cost-test",
                kind="chat",
                provider="ollama",
                model="v18-cost-model",
                input_tokens=123,
                output_tokens=45,
                created_at=utcnow(),
            )
        )
        await session.commit()

    response = client.get("/api/stats/cost?days=7", headers=auth_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["days"] == 7
    assert payload["usage"]["by_model"]["v18-cost-model"]["input_tokens"] >= 123
    assert payload["usage"]["fast_path"]["share"] >= 0
    assert payload["budget"]["day"] == utcnow().date().isoformat()
    assert "exceeded" in payload["budget"]
