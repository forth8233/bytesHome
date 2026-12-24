from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.proposals import ProposalError, ProposalService
from app.agent.reminders import (
    dispatch_reminders,
    evaluate_child_reminder,
    evaluate_elder_reminder,
)
from app.agent.triggers import detect_triggered_scenes, evaluate_adjustment_triggers
from app.db.base import Base
from app.db.models import AuditLog, Member, MemberPreference, Proposal, Space, UserFeedback
from app.memory.service import record_space_observation, run_periodic_decay
from app.safety.guard import GuardResult


class FakeConfig:
    def global_settings(self):
        return {"proposal_timeout_seconds": 900, "proposal_dedupe_seconds": 600,
                "m0": {"l1_enabled": True, "timeout_execute_enabled": True}}


class FakeGuard:
    def __init__(self, passed=True):
        self.passed = passed
        self.calls = []

    async def check(self, actions, *, member=None, source="proposal", **kw):
        self.calls.append((actions, source))
        return GuardResult(self.passed, False, "low",
                           [] if self.passed else ["blocked"], actions,
                           [f"sig-{i}" for i in range(len(actions))])


class FakeAdapter:
    def __init__(self):
        self.calls = []

    async def call_service(self, domain, service, payload):
        self.calls.append((domain, service, payload))
        return {"ok": True}


@pytest.fixture()
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, expire_on_commit=False)
    yield f
    await engine.dispose()


async def _member_space(factory, room_type="normal"):
    async with factory() as s:
        m = Member(username="dad", display_name="爸爸", password_hash="x")
        s.add(m)
        await s.commit()
        await s.refresh(m)
        sp = Space(name="客厅", room_type=room_type, primary_member_id=m.id,
                   entity_prefix="living_room")
        s.add(sp)
        await s.commit()
        await s.refresh(sp)
        return m, sp


def _service(factory, guard=None, adapter=None):
    return ProposalService(session_factory=factory, config=FakeConfig(),
                           adapter=adapter or FakeAdapter(), guard=guard or FakeGuard())


# ---------- 1. 待自动执行消费与撤销 ----------

async def test_auto_approved_consumed_through_guard_and_undo(factory):
    member, _ = await _member_space(factory)
    adapter, guard = FakeAdapter(), FakeGuard()
    svc = _service(factory, guard, adapter)
    created, _ = await svc.create(
        entity_id="light.living_room", event_type="adjustment:arrive_home",
        actions=[{"domain": "light", "service": "turn_on",
                  "entity_id": "light.living_room", "data": {}}],
        thought="t", suggestion="开灯", risk_level="low", risk_source="code",
        trace_id="x", member_id=member.id, grade="L1", auto_execute=True)
    assert created["status"] == "approved"
    summary = await svc.process_auto_approved()
    assert summary["executed"] == 1 and guard.calls[0][1] == "proposal_auto"
    assert adapter.calls == [("light", "turn_on", {"entity_id": "light.living_room"})]
    undone = await svc.undo(created["id"], member)
    assert adapter.calls[-1][1] == "turn_off"
    assert undone["execution_result"]["undone"] is True
    async with factory() as s:
        audits = (await s.scalars(select(AuditLog.action))).all()
        feedback = (await s.scalars(select(UserFeedback))).all()
    assert "proposal.auto_executed" in audits and "proposal.undone" in audits
    assert feedback and feedback[0].decision == "undone"
    assert feedback[0].consecutive_rejects == 1  # 撤销计入负反馈喂降档
    with pytest.raises(ProposalError):  # 重复撤销拒绝
        await svc.undo(created["id"], member)


async def test_auto_approved_guard_reject_fails_with_audit(factory):
    member, _ = await _member_space(factory)
    svc = _service(factory, FakeGuard(passed=False), FakeAdapter())
    created, _ = await svc.create(
        entity_id="light.x", event_type="e",
        actions=[{"domain": "light", "service": "turn_on", "entity_id": "light.x", "data": {}}],
        thought="t", suggestion="s", risk_level="low", risk_source="code",
        trace_id="x", member_id=member.id, grade="L2a",
        timeout_default="execute", auto_execute=True)
    summary = await svc.process_auto_approved()
    assert summary["failed"] == 1
    assert (await svc.get(created["id"]))["status"] == "failed"
    async with factory() as s:
        assert "proposal.auto_execute_failed" in (await s.scalars(select(AuditLog.action))).all()


async def test_undo_without_reverse_info_explicit_reason(factory):
    member, _ = await _member_space(factory)
    svc = _service(factory)
    created, _ = await svc.create(
        entity_id="climate.ac", event_type="e",
        actions=[{"domain": "climate", "service": "set_temperature",
                  "entity_id": "climate.ac", "data": {"temperature": 26}}],
        thought="t", suggestion="s", risk_level="low", risk_source="code",
        trace_id="x", member_id=member.id, grade="L1", auto_execute=True)
    await svc.process_auto_approved()
    with pytest.raises(ProposalError) as exc:
        await svc.undo(created["id"], member)
    assert exc.value.status_code == 422 and "无反向动作" in exc.value.message


# ---------- 2. 主动调节触发 ----------

def test_detect_scenes():
    now = datetime(2026, 12, 24, 22, 35)  # 周四睡前窗
    scenes = detect_triggered_scenes(now, {
        "arrived_member_ids": [1], "arrive_space_ids": [2], "any_home": True,
        "bedroom_space_id": 3,
        "spaces": {4: {"occupied": False, "vacant_minutes": 45}},
        "scene_signals": {"movie": {"space_id": 2}, "unknown_scene": True},
    })
    assert ("arrive_home", 2) in scenes and ("bedtime", 3) in scenes
    assert ("vacancy_saving", 4) in scenes and ("movie", 2) in scenes
    assert all(s != "leave_home" for s, _ in scenes)


async def test_trigger_routing_and_cooldown(factory):
    member, space = await _member_space(factory)
    async with factory() as s:  # 灯光画像证据>=7 -> auto -> L1 待执行
        for i in range(7):
            await record_space_observation(s, space.id, "evening", "light", "on",
                                           now=datetime(2026, 12, 17, 19, 0) + timedelta(days=i))
    svc = _service(factory)
    now = datetime(2026, 12, 24, 19, 0)
    ctx = {"arrived_member_ids": [member.id], "arrive_space_ids": [space.id],
           "member_id": member.id, "time_bucket": "evening"}
    async with factory() as s:
        result = await evaluate_adjustment_triggers(s, now, ctx, proposal_service=svc)
    assert result["triggered"] == [{"scene_key": "arrive_home", "space_id": space.id}]
    assert len(result["auto_execute"]) == 1
    assert result["auto_execute"][0]["action"]["entity_id"] == "light.living_room"
    # 无画像的空调/窗帘只提醒记录
    assert {r["dimension"] for r in result["reminders"]} == {"climate_temp", "curtain"}
    async with factory() as s:
        proposals = (await s.scalars(select(Proposal))).all()
    assert len(proposals) == 1 and proposals[0].status == "approved"
    assert proposals[0].grade == "L1"
    # 冷却期内不重复触发
    async with factory() as s:
        again = await evaluate_adjustment_triggers(
            s, now + timedelta(minutes=5), ctx, proposal_service=svc)
    assert again["cooldown_skipped"] and not again["triggered"]


# ---------- 3. 看护提醒 ----------

def test_child_reminder_escalation_and_suppression():
    thu = datetime(2026, 12, 24, 18, 10)  # 窗口 18:00 结束，超 10 分钟未到升级线
    assert evaluate_child_reminder({}, None, thu) == []
    lvl1 = evaluate_child_reminder({}, None, thu.replace(minute=20))
    assert lvl1[0]["level"] == 1 and lvl1[0]["audience"] == "parent_one"
    lvl2 = evaluate_child_reminder(
        {"last_signal": {"at": "17:50", "source": "gate"}}, None, thu.replace(minute=35))
    assert lvl2[0]["level"] == 2 and lvl2[0]["last_signal"]["source"] == "gate"
    lvl3 = evaluate_child_reminder({}, None, thu.replace(hour=19, minute=5))
    assert lvl3[0]["level"] == 3 and "学校" in lvl3[0]["message"]
    late = thu.replace(hour=19)
    assert evaluate_child_reminder({"arrived": True}, None, late) == []
    assert evaluate_child_reminder({"suppressed": "家长接"}, None, late) == []
    assert evaluate_child_reminder({"is_holiday": True}, None, late) == []
    assert evaluate_child_reminder({}, None, datetime(2026, 12, 26, 19, 0)) == []  # 周六


def test_elder_reminder_escalation_and_suppression():
    last = datetime(2026, 12, 24, 7, 30)
    snap = {"last_activity_at": last, "last_space": "客厅"}
    assert evaluate_elder_reminder(snap, None, datetime(2026, 12, 24, 11, 0)) == []
    voice = evaluate_elder_reminder(snap, None, datetime(2026, 12, 24, 11, 35))
    assert voice[0]["level"] == 1 and voice[0]["audience"] == "elder_voice"
    # 午休放宽一倍：13:00 时阈值 8h，不触发
    assert evaluate_elder_reminder(snap, None, datetime(2026, 12, 24, 13, 0)) == []
    family = evaluate_elder_reminder(snap, None, datetime(2026, 12, 24, 11, 50))
    assert family[0]["level"] == 2
    allfam = evaluate_elder_reminder(snap, None, datetime(2026, 12, 24, 12, 20))
    assert allfam[0]["level"] == 3 and allfam[0]["last_space"] == "客厅"
    assert evaluate_elder_reminder({**snap, "away": True}, None,
                                   datetime(2026, 12, 24, 15, 0)) == []
    assert evaluate_elder_reminder(
        {**snap, "voice_responded_at": datetime(2026, 12, 24, 11, 36)},
        None, datetime(2026, 12, 24, 15, 0)) == []
    assert evaluate_elder_reminder(snap, None, datetime(2026, 12, 24, 23, 0)) == []  # 夜间不计


async def test_dispatch_reminders_via_injected_notifier():
    sent = []

    class Notifier:
        async def notify_alert(self, member, title, message):
            sent.append((member, message))
            return True

    events = evaluate_child_reminder({}, None, datetime(2026, 12, 24, 18, 20))
    assert await dispatch_reminders(events, Notifier(), {"parent_one": "mom"}) == 1
    assert sent and "孩子" in sent[0][1]


# ---------- 4. 衰减调度 ----------

async def test_periodic_decay_runs_and_survives(factory):
    member, space = await _member_space(factory)
    async with factory() as s:
        await record_space_observation(s, space.id, "evening", "light", "on")
        row = await s.scalar(select(MemberPreference))
        row.evidence_count = 8
        row.value_json = "{}"  # F8：无季节标记按日历天数衰减（原行为）
        row.updated_at = datetime(2026, 10, 1)  # >30 天
        await s.commit()
    task = asyncio.create_task(
        run_periodic_decay(factory, interval_seconds=0.05, initial_delay_seconds=0))
    await asyncio.sleep(0.12)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with factory() as s:
        row = await s.scalar(select(MemberPreference))
    assert row.evidence_count < 8  # 已衰减
