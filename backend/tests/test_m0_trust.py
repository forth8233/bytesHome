"""M0 可信底座验收 T1-T12（V2.0 第 13 章）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.emergency import clear_emergencies, set_emergency
from app.agent.grading import (
    confidence_from_feedback,
    decide_grade,
    suggest_grade_adjustment,
)
from app.agent.proposals import ProposalService, process_expired_proposals
from app.agent.reminders import should_suppress_reminder
from app.agent.watchdog import Heartbeat, reconcile_on_reconnect, watchdog_alert_due
from app.db.base import Base
from app.db.models import AuditLog, Member, ProcessedEventLog, Proposal, Space, utcnow
from app.memory.learning import weekly_digest
from app.memory.origin import classify_origin
from app.memory.service import get_space_profile
from app.memory.space_ingest import ingest_state_change
from app.safety.guard import ActionGuard
from app.services.config_service import DEFAULT_GLOBAL


@pytest.fixture()
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, expire_on_commit=False)
    yield f
    await engine.dispose()
    clear_emergencies()


async def _space(factory):
    async with factory() as s:
        m = Member(username="dad", display_name="爸爸", password_hash="x", role="admin")
        s.add(m)
        await s.commit()
        await s.refresh(m)
        sp = Space(name="客厅", primary_member_id=m.id, entity_prefix="living_room")
        s.add(sp)
        await s.commit()
        await s.refresh(sp)
        return m, sp


def _proposal(member_id, **kw):
    base = dict(dedupe_key=kw.pop("dedupe_key", "k"), grade="L2b",
                timeout_default="skip", status="pending", member_id=member_id,
                entity_id="light.living_room",
                actions_json=json.dumps([{"domain": "light", "service": "turn_on",
                                          "entity_id": "light.living_room", "data": {}}]),
                expire_at=utcnow() - timedelta(minutes=1),
                created_at=utcnow() - timedelta(minutes=16))
    base.update(kw)
    return Proposal(**base)


# T1/T2/T3 来源归因与每日证据上限
async def test_t1_t2_agent_and_automation_not_learned(factory):
    member, space = await _space(factory)
    assert classify_origin({"user_id": "agent1"}, entity_id="light.x",
                           agent_ha_user_id="agent1") == "agent"
    assert classify_origin({"parent_id": "p1"}, entity_id="light.x") == "ha_automation"
    assert classify_origin({"user_id": "dad"}, entity_id="light.x",
                           agent_ha_user_id="agent1") == "human_ui"
    async with factory() as s:
        for i in range(7):  # Agent 连调 7 天
            await ingest_state_change(
                s, "light.living_room", "on", {},
                datetime(2026, 12, 17 + i, 19, 0), origin="agent")
            await ingest_state_change(
                s, "light.living_room", "on", {},
                datetime(2026, 12, 17 + i, 19, 0), origin="ha_automation")
        assert await get_space_profile(s, space.id) == []


async def test_t3_same_day_evidence_at_most_one(factory):
    member, space = await _space(factory)
    async with factory() as s:
        for i in range(10):
            await ingest_state_change(
                s, "light.living_room", "on" if i % 2 else "off", {},
                datetime(2026, 12, 24, 19, i), origin="human_ui",
                tz=timezone.utc)  # 固定分桶时区，不随进程 TZ 漂移
        profile = await get_space_profile(s, space.id, "evening")
    assert profile[0]["evidence_count"] == 1


# T4 超时不算采纳、不喂升档
async def test_t4_timeout_not_adoption(factory):
    member, _ = await _space(factory)
    now = utcnow()
    async with factory() as s:
        s.add(_proposal(member.id, status="executed", decision_source="timeout",
                        executed_at=now - timedelta(hours=1),
                        created_at=now - timedelta(hours=2)))
        await s.commit()
        digest = await weekly_digest(s, now=now)
    assert digest["proposals"]["adopted"] == 0
    assert digest["proposals"]["adoption_rate"] is None
    assert suggest_grade_adjustment("L2b", ["timeout"] * 5)["changed"] is False


# T5 超时一律不执行：未送达与已送达的过期提案都转 timeout，不转 approved
async def test_t5_expired_always_timeout_never_executed(factory):
    assert DEFAULT_GLOBAL["m0"]["l1_enabled"] is False
    assert "timeout_execute_enabled" not in DEFAULT_GLOBAL["m0"]
    member, _ = await _space(factory)
    now = utcnow()
    async with factory() as s:
        p = _proposal(member.id, notify_delivered=False)
        s.add(p)
        await s.commit()
        result = await process_expired_proposals(s, now)
        assert result["timed_out_ids"] == [p.id] and result["auto_approved"] == 0
        await s.refresh(p)
        assert p.status == "timeout" and p.decision_source == ""
    async with factory() as s:
        p2 = _proposal(member.id, dedupe_key="k2", notify_delivered=True)
        s.add(p2)
        await s.commit()
        result = await process_expired_proposals(s, now)
        assert result["timed_out_ids"] == [p2.id] and result["auto_approved"] == 0
        await s.refresh(p2)
        assert p2.status == "timeout"


# T6 历史遗留的 L2a 待确认提案过期后同样只转 timeout（L2a 已并入 L2b）
async def test_t6_legacy_l2a_pending_times_out_not_executed(factory):
    member, _ = await _space(factory)
    now = utcnow()
    async with factory() as s:
        p = _proposal(member.id, notify_delivered=True)
        p.grade = "L2a"
        p.timeout_default = "execute"
        s.add(p)
        await s.commit()
        result = await process_expired_proposals(s, now)
        assert result["timed_out_ids"] == [p.id] and result["auto_approved"] == 0
        await s.refresh(p)
        assert p.status == "timeout"


# T7 冷启动零反馈只能 L2b/L3；置信度公式
def test_t7_cold_start_and_confidence_formula():
    assert confidence_from_feedback(0, 0) == 0.5
    assert confidence_from_feedback(5, 0) == pytest.approx(6 / 7)
    assert decide_grade(0.5, "low", feedback_count=0)["grade"] == "L2b"
    assert decide_grade(0.9, "low", feedback_count=0)["grade"] == "L2b"
    assert decide_grade(0.9, "low", feedback_count=5, readiness="propose")["grade"] == "L2b"
    assert decide_grade(0.9, "low", feedback_count=5, readiness="auto",
                        l1_enabled=False)["grade"] == "L2b"
    # 学习结果即使 auto 也不直接进 L1，需确认（学习不扩大授权）
    assert decide_grade(0.9, "low", feedback_count=5, readiness="auto",
                        l1_enabled=True)["grade"] == "L2b"
    # 无 readiness（非学习来源）的高置信低代价仍可进 L1
    assert decide_grade(0.9, "low", feedback_count=5, l1_enabled=True)["grade"] == "L1"


class _Cfg:
    def whitelist(self):
        from app.safety.whitelist import WhitelistRules
        from app.services.config_service import DEFAULT_WHITELIST
        return WhitelistRules.from_dict(DEFAULT_WHITELIST)

    def global_settings(self):
        return {}


# T8 燃气告警中开新风被拒并审计（Guard 拒绝原因即审计依据）
async def test_t8_gas_emergency_blocks_fan(factory):
    set_emergency("gas", True)
    guard = ActionGuard(_Cfg())
    result = await guard.check(
        [{"domain": "fan", "service": "turn_on",
          "entity_id": "fan.living_room_fresh_air", "data": {}}],
        source="proposal_auto")
    assert result.passed is False
    assert any("emergency:gas" in r for r in result.reasons)
    clear_emergencies()
    ok = await guard.check(
        [{"domain": "fan", "service": "turn_on",
          "entity_id": "fan.living_room_fresh_air", "data": {}}])
    assert ok.passed is True


# T9 心跳缺失超阈值外部告警
async def test_t9_watchdog():
    sent = []

    async def sender(payload):
        sent.append(payload)
        return True

    hb = Heartbeat(sender, interval_seconds=60)
    assert await hb.beat() is True and sent
    assert watchdog_alert_due(None, now_monotonic=1000, alert_after_seconds=180) is True
    assert watchdog_alert_due(1000, now_monotonic=1100, alert_after_seconds=180) is False
    assert watchdog_alert_due(1000, now_monotonic=1200, alert_after_seconds=180) is True


# T10 重连对账补发
async def test_t10_reconnect_reconcile_renotify(factory):
    member, _ = await _space(factory)
    notified = []

    async def notify(entity_id, kind):
        notified.append((entity_id, kind))
        return True

    async with factory() as s:
        result = await reconcile_on_reconnect(s, [
            {"entity_id": "binary_sensor.kitchen_water", "state": "on",
             "attributes": {"device_class": "moisture"}},
            {"entity_id": "light.living_room", "state": "on", "attributes": {}},
        ], notify=notify)
        audits = (await s.scalars(select(AuditLog))).all()
    assert result["renotified"] == 1
    assert notified == [("binary_sensor.kitchen_water", "water")]
    assert any(a.action == "safety.reconnect_renotify" for a in audits)


# T11 场景含开锁动作 high 强制确认；无法展开按 high
async def test_t11_scene_with_lock_is_high():
    guard = ActionGuard(_Cfg())
    result = await guard.check([{
        "domain": "scene", "service": "turn_on", "entity_id": "scene.home",
        "data": {}, "expanded_actions": [
            {"domain": "lock", "service": "unlock", "entity_id": "lock.door"}],
    }])
    assert result.risk_level == "high" and result.requires_confirm is True
    unknown = await guard.check([{
        "domain": "script", "service": "turn_on", "entity_id": "script.x", "data": {}}])
    assert unknown.risk_level == "high" and unknown.requires_confirm is True


# T12 安全提醒连拒不抑制
def test_t12_safety_reminder_not_suppressed():
    assert should_suppress_reminder("child_not_home", 3) is False
    assert should_suppress_reminder("gas", 10) is False
    assert should_suppress_reminder("comfort_tip", 3) is True


# M0 开关：L1 关闭时 create 不直达执行
async def test_m0_l1_disabled_downgrades(factory):
    member, _ = await _space(factory)
    svc = ProposalService(session_factory=factory, config=_Cfg())
    created, _ = await svc.create(
        entity_id="light.living_room", event_type="adjustment:arrive_home",
        actions=[{"domain": "light", "service": "turn_on",
                  "entity_id": "light.living_room", "data": {}}],
        thought="t", suggestion="开灯", risk_level="low", risk_source="code",
        trace_id="x", member_id=member.id, grade="L1", auto_execute=True)
    assert created["status"] == "pending" and created["grade"] == "L2b"


# §10.4 来源归因：trusted 学习；unknown（无 user/parent 的物理推测）与 conflict（与 Agent 动作冲突）只记录
async def test_t10_attribution_trusted_learns_unknown_and_conflict_do_not(factory):
    from app.memory.origin import attribution_of

    assert attribution_of("human_ui") == "trusted"
    assert attribution_of("human_physical") == "unknown"
    assert attribution_of("human_ui", conflict=True) == "conflict"
    assert attribution_of("agent") is None
    member, space = await _space(factory)
    base = datetime(2026, 12, 17, 19, 0)
    async with factory() as s:
        # unknown：物理开关推测不学习
        for i in range(7):
            await ingest_state_change(
                s, "light.living_room", "on", {}, base + timedelta(days=i),
                origin="human_physical", tz=timezone.utc)
        assert await get_space_profile(s, space.id) == []
        # trusted：同样 7 天的 HA 用户操作可学习
        for i in range(7):
            await ingest_state_change(
                s, "light.living_room", "on", {}, base + timedelta(days=i),
                origin="human_ui", tz=timezone.utc)
        assert (await get_space_profile(s, space.id))
        # conflict：窗口内有 Agent 已执行的同实体提案，人工记录不学习
        s.add(_proposal(member.id, status="executed", entity_id="light.living_room",
                        executed_at=datetime(2026, 12, 25, 19, 0, 10),
                        created_at=datetime(2026, 12, 25, 19, 0, 0)))
        await s.commit()
        recorded = await ingest_state_change(
            s, "light.living_room", "off", {}, datetime(2026, 12, 25, 19, 0, 20),
            origin="human_ui", tz=timezone.utc)
        assert recorded == []
