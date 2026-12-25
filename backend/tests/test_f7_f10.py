"""V2.0 F7–F10：决策快照 / 季节衰减 / 离家两阶段 / 分流率按请求计数。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.leave_home import (
    build_restore_actions,
    build_stage1_actions,
    build_stage2_actions,
    evaluate_leave_home,
)
from app.agent.proposals import ProposalService, build_decision_snapshot
from app.agent.triggers import detect_triggered_scenes
from app.db.base import Base
from app.db.models import (
    AuditLog,
    ChatMessage,
    ChatSession,
    Member,
    MemberPreference,
    Proposal,
    ReasoningTrace,
    Space,
)
from app.memory.learning import (
    compare_replay,
    export_replay_cases_json,
    list_replay_cases,
)
from app.memory.service import decay_space_profiles, record_space_observation
from app.services.config_service import DEFAULT_GLOBAL
from app.services.cost import aggregate_usage, fast_path_share

DAY = datetime(2026, 12, 24, 10, 0, 0)


@pytest.fixture()
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture()
async def session(factory):
    async with factory() as sess:
        yield sess


class _Config:
    def global_settings(self):
        return {}


def _proposal_service(factory) -> ProposalService:
    return ProposalService(session_factory=factory, config=_Config())


async def _make_space(session) -> Space:
    member = Member(username="dad", display_name="爸爸", password_hash="x")
    session.add(member)
    await session.commit()
    await session.refresh(member)
    space = Space(name="客厅", room_type="normal", primary_member_id=member.id)
    session.add(space)
    await session.commit()
    await session.refresh(space)
    return space


# ---------- F7 决策快照 ----------

def test_f7_snapshot_sanitizes_and_normalizes() -> None:
    snapshot = build_decision_snapshot({
        "trigger_signal": {"scene": "leave_home", "token": "secret-x",
                           "name": "爸爸"},
        "device_states": {
            "climate.living": {
                "state": "cool",
                "attributes": {"temperature": 26, "friendly_name": "客厅空调",
                               "access_token": "abc"},
            },
        },
        "preferences": {"climate_temp": "26", "phone": "13800000000"},
        "presence": {"1": False, "member_name": "爸爸"},
        "versions": {"model": "deepseek-chat", "prompt_version": "p1",
                     "threshold_version": "t1"},
    })
    assert snapshot["schema_version"] == 1
    assert snapshot["trigger"] == {"scene": "leave_home"}
    assert snapshot["device_states"] == {
        "climate.living": {"state": "cool", "attributes": {"temperature": 26}}
    }
    assert snapshot["recalled_preferences"] == {"climate_temp": "26"}
    assert snapshot["presence"] == {"1": False}
    assert snapshot["model"] == "deepseek-chat"
    assert snapshot["prompt_version"] == "p1"
    assert snapshot["threshold_version"] == "t1"
    assert "secret-x" not in json.dumps(snapshot)
    assert build_decision_snapshot(None) == {}


async def test_f7_proposal_context_saved_and_replayed(session, factory) -> None:
    service = _proposal_service(factory)
    record, outcome = await service.create(
        entity_id="climate.living", event_type="leave_home_stage1",
        actions=[{"domain": "climate", "service": "set_temperature",
                  "entity_id": "climate.living", "data": {"temperature": 28.0}}],
        thought="离家回退", suggestion="回退到 28 度吗？",
        risk_level="low", risk_source="code", trace_id="t-f7",
        member_id=None, source="leave_home", grade="L2b",
        context={
            "trigger": {"scene": "leave_home", "stage": 1},
            "device_states": {"climate.living": {
                "state": "cool", "attributes": {"temperature": 26}}},
            "recalled_preferences": {"climate_temp": "26"},
            "presence": {"1": False},
            "model": "rule", "prompt_version": "", "threshold_version": "g1",
        },
    )
    assert outcome == "created"
    assert record["context"]["trigger"]["stage"] == 1
    row = await session.get(Proposal, record["id"])
    assert json.loads(row.context_json)["device_states"]["climate.living"][
        "attributes"]["temperature"] == 26

    # 被拒后进错例集，快照随 list/export 带出
    row.status = "rejected"
    row.operated_at = DAY
    await session.commit()
    cases = await list_replay_cases(session)
    assert len(cases) == 1
    assert cases[0]["context"]["threshold_version"] == "g1"
    exported = json.loads(await export_replay_cases_json(session))
    assert exported["cases"][0]["context"]["presence"] == {"1": False}

    # 回放对比只比决策：新阈值下不再提案 -> changed；同决策 -> unchanged
    result = compare_replay(cases, lambda case: {"should_propose": False})
    assert result["total"] == 1 and result["changed"] == 1
    assert result["details"][0]["diff_fields"] == [
        "should_propose", "grade", "actions"]
    same = compare_replay(cases, lambda case: {
        "should_propose": True, "grade": "L2b", "actions": case["actions"]})
    assert same["unchanged"] == 1 and same["changed"] == 0

    def boom(case):
        raise RuntimeError("model down")

    failed = compare_replay(cases, boom)
    assert failed["errors"] == 1 and failed["details"][0]["error"] == "model down"


def test_f7_migration_chains_current_head() -> None:
    versions = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    revisions: dict[str, str] = {}
    downs: set[str] = set()
    for path in versions.glob("*.py"):
        text = path.read_text()
        for line in text.splitlines():
            if line.startswith("revision"):
                rev = line.split("=", 1)[1].strip().strip("\"'")
                revisions[path.name] = rev
            if line.startswith("down_revision") and '"' in line:
                downs.update(
                    part.strip().strip("\"'()") for part in
                    line.split("=", 1)[1].strip().strip("()").split(",")
                )
    heads = set(revisions.values()) - downs
    # 单 head 链：合并迁移 → 分类回填 → auto_policy 元数据/空间区域唯一索引
    assert heads == {"b3c4d5e6f7a8"}
    migration = (versions / "d7f8a9b0c1e2_proposal_context.py").read_text()
    assert 'down_revision: str | tuple[str, ...] | None = "c3d4e5f6a7b8"' in migration
    assert "context_json" in migration


# ---------- F8 季节衰减 ----------

async def test_f8_off_season_frozen(session) -> None:
    space = await _make_space(session)
    # 冬季样本（证据 1）：夏季衰减时冻结，不减半不删除
    await record_space_observation(
        session, space.id, "evening", "climate_temp", "22",
        now=datetime(2026, 1, 10, 19, 0), season="winter")
    result = await decay_space_profiles(session, now=datetime(2026, 7, 20))
    assert result["frozen"] == 1 and result["decayed"] == 0
    assert result["deleted"] == 0
    rows = (await session.scalars(select(MemberPreference))).all()
    assert len(rows) == 1 and rows[0].evidence_count == 1


async def test_f8_in_season_cumulative_days(session) -> None:
    space = await _make_space(session)
    for i in range(8):  # 2026-02-13..20 冬季观察，证据 8
        await record_space_observation(
            session, space.id, "evening", "climate_temp", "22",
            now=datetime(2026, 2, 13, 19, 0) + timedelta(days=i), season="winter")
    # 次年冬天 12-20：当季累计未出现 = 2-21..28(8) + 12-1..20(20) = 28 < 30
    result = await decay_space_profiles(session, now=datetime(2026, 12, 20))
    assert result["decayed"] == 0 and result["frozen"] == 0
    # 12-25：累计 33 天 -> 减半
    result = await decay_space_profiles(session, now=datetime(2026, 12, 25))
    assert result["decayed"] == 1
    row = (await session.scalars(select(MemberPreference))).one()
    assert row.evidence_count == 4


async def test_f8_unmarked_keeps_original_behavior(session) -> None:
    space = await _make_space(session)
    session.add(MemberPreference(
        member_id=space.primary_member_id, key=f"space.{space.id}.morning.curtain",
        value="50", scope="space", evidence_count=1, value_json="{}",
        updated_at=datetime(2026, 7, 1)))
    await session.commit()
    result = await decay_space_profiles(session, now=datetime(2026, 11, 1))
    assert result["deleted"] == 1 and result["frozen"] == 0


# ---------- F9 离家两阶段 ----------

def _states() -> dict:
    return {
        "climate.living": {"state": "cool", "attributes": {"temperature": 26}},
        "climate.bedroom": {"state": "heat", "attributes": {"temperature": 20}},
        "climate.study": {"state": "cool", "attributes": {"temperature": 29}},
        "light.living": {"state": "on", "attributes": {}},
        "light.kitchen": {"state": "off", "attributes": {}},
        "media_player.tv": {"state": "playing", "attributes": {}},
    }


def test_f9_stage_actions_and_config() -> None:
    actions, pre_state = build_stage1_actions(_states())
    by_entity = {a["entity_id"]: a["data"]["temperature"] for a in actions}
    # 制冷 26->28、制热 20->17；已 29 度的制冷不反向调低
    assert by_entity == {"climate.living": 28.0, "climate.bedroom": 17.0}
    assert pre_state["climate.living"]["temperature"] == 26.0
    custom, _ = build_stage1_actions(
        _states(), {"cool_fallback_temperature": 27.0,
                    "heat_fallback_temperature": 18.0})
    assert {a["data"]["temperature"] for a in custom} == {27.0, 18.0}

    stage2 = build_stage2_actions(_states())
    assert {a["entity_id"] for a in stage2} == {
        "climate.living", "climate.bedroom", "climate.study",
        "light.living", "media_player.tv"}
    assert all(a["service"] == "turn_off" for a in stage2)

    # 恢复仅无人改过时：设定仍为回退温度才恢复，改过/手动标记不恢复
    states = _states()
    states["climate.living"]["attributes"]["temperature"] = 28
    states["climate.bedroom"]["attributes"]["temperature"] = 19
    restore = build_restore_actions(pre_state, states)
    assert [a["entity_id"] for a in restore] == ["climate.living"]
    assert restore[0]["data"]["temperature"] == 26.0
    assert build_restore_actions(
        pre_state, states, {"climate.living"}) == []


def test_f9_defaults_shadow_and_m0_off() -> None:
    assert DEFAULT_GLOBAL["leave_home"]["shadow_mode"] is True
    assert DEFAULT_GLOBAL["leave_home"]["cool_fallback_temperature"] == 28.0
    assert DEFAULT_GLOBAL["leave_home"]["heat_fallback_temperature"] == 17.0
    assert DEFAULT_GLOBAL["m0"]["l1_enabled"] is False
    # 超时执行已删除（L2a 并入 L2b），默认配置不再包含该开关
    assert "timeout_execute_enabled" not in DEFAULT_GLOBAL["m0"]
    # 两阶段接管时通用离家场景不重复触发
    now = datetime(2026, 12, 24, 10, 0)
    assert ("leave_home", 1) in detect_triggered_scenes(
        now, {"all_away": True, "leave_space_ids": [1]})
    assert ("leave_home", 1) not in detect_triggered_scenes(
        now, {"all_away": True, "leave_space_ids": [1],
              "leave_home_two_stage": True})


def _away_context(minutes: float, **overrides) -> dict:
    context = {
        "all_away": True, "any_home": False, "presence": {"1": False},
        "away_since": DAY - timedelta(minutes=minutes),
        "entity_states": _states(),
        "leave_home": {"shadow_mode": False},
    }
    context.update(overrides)
    return context


async def test_f9_shadow_records_without_proposal(session, factory) -> None:
    service = _proposal_service(factory)
    context = _away_context(10, leave_home={"shadow_mode": True})
    result = await evaluate_leave_home(
        session, now=DAY, context=context, proposal_service=service)
    assert result["stage"] == 1 and result["mode"] == "shadow"
    assert result["proposal_id"] is None and len(result["actions"]) == 2
    assert (await session.scalars(select(Proposal))).all() == []
    again = await evaluate_leave_home(
        session, now=DAY + timedelta(minutes=1), context=context,
        proposal_service=service)
    assert again.get("already_recorded") is True
    # 未持续满 5 分钟不触发；访客模式不触发
    waiting = await evaluate_leave_home(
        session, now=DAY, context=_away_context(3), proposal_service=service)
    assert waiting["stage"] is None and waiting["mode"] == "waiting"
    visitor = await evaluate_leave_home(
        session, now=DAY, context=_away_context(40, visitor_mode=True),
        proposal_service=service)
    assert visitor["stage"] is None


async def test_f9_two_stages_ask_then_arrival_cancels(session, factory) -> None:
    service = _proposal_service(factory)
    stage1 = await evaluate_leave_home(
        session, now=DAY, context=_away_context(10), proposal_service=service)
    assert stage1["stage"] == 1 and stage1["mode"] == "ask"
    assert stage1["grade"] == "L2b"  # M0 L1 默认关，先问后做
    proposal1 = await session.get(Proposal, stage1["proposal_id"])
    assert proposal1.status == "pending" and proposal1.grade == "L2b"
    assert json.loads(proposal1.context_json)["trigger"]["stage"] == 1

    stage2 = await evaluate_leave_home(
        session, now=DAY + timedelta(minutes=25),
        context=_away_context(35), proposal_service=service)
    # away_since 相同 episode（DAY-10 与 DAY+25-35 一致）
    assert stage2["stage"] == 2 and stage2["grade"] == "L2b"
    proposal2 = await session.get(Proposal, stage2["proposal_id"])
    actions2 = json.loads(proposal2.actions_json)
    assert {a["entity_id"] for a in actions2} >= {"light.living", "media_player.tv"}
    assert all(a["service"] == "turn_off" for a in actions2)

    home_states = _states()
    arrival = await evaluate_leave_home(
        session, now=DAY + timedelta(minutes=40),
        context={"any_home": True, "arrived_member_ids": [1],
                 "presence": {"1": True}, "entity_states": home_states,
                 "leave_home": {"shadow_mode": False}},
        proposal_service=service)
    assert set(arrival["cancelled_proposal_ids"]) == {
        stage1["proposal_id"], stage2["proposal_id"]}
    await session.refresh(proposal1)
    await session.refresh(proposal2)
    assert proposal1.status == "cancelled" and proposal2.status == "cancelled"
    # 阶段一未执行（被作废），不产生恢复
    assert arrival["restore_actions"] == []
    # 周期评估重复调用回家处理不重复作废、不刷审计
    audits_before = len((await session.scalars(select(AuditLog))).all())
    again = await evaluate_leave_home(
        session, now=DAY + timedelta(minutes=41),
        context={"any_home": True, "presence": {"1": True},
                 "entity_states": home_states,
                 "leave_home": {"shadow_mode": False}},
        proposal_service=service)
    assert again["cancelled_proposal_ids"] == []
    assert len((await session.scalars(select(AuditLog))).all()) == audits_before


async def test_f9_restore_only_when_untouched(session, factory) -> None:
    service = _proposal_service(factory)
    stage1 = await evaluate_leave_home(
        session, now=DAY, context=_away_context(10), proposal_service=service)
    proposal = await session.get(Proposal, stage1["proposal_id"])
    proposal.status = "executed"
    await session.commit()

    states = _states()
    states["climate.living"]["attributes"]["temperature"] = 28  # 回退后无人改
    states["climate.bedroom"]["attributes"]["temperature"] = 19  # 有人改过
    arrival = await evaluate_leave_home(
        session, now=DAY + timedelta(minutes=20),
        context={"any_home": True, "presence": {"1": True},
                 "entity_states": states,
                 "leave_home": {"shadow_mode": False}},
        proposal_service=service)
    assert [a["entity_id"] for a in arrival["restore_actions"]] == [
        "climate.living"]
    assert arrival["restore_proposal_id"] is not None
    restore = await session.get(Proposal, arrival["restore_proposal_id"])
    assert restore.grade == "L2b" and restore.status == "pending"


async def test_f9_stage1_l1_requires_m0_and_eligibility(session, factory) -> None:
    service = _proposal_service(factory)
    # 资格达标但 M0 L1 关 -> 仍 L2b 先问
    result = await evaluate_leave_home(
        session, now=DAY,
        context=_away_context(10, stage1_eligible=True, l1_enabled=False),
        proposal_service=service)
    assert result["grade"] == "L2b" and result["mode"] == "ask"


# ---------- F10 分流率按用户请求 ----------

async def test_f10_share_by_user_requests(session) -> None:
    member = Member(username="dad", display_name="爸爸", password_hash="x")
    session.add(member)
    await session.commit()
    await session.refresh(member)
    chat = ChatSession(member_id=member.id)
    session.add(chat)
    await session.commit()
    await session.refresh(chat)
    rows: list = []
    for i in range(4):  # 4 个用户请求
        rows.append(ChatMessage(session_id=chat.id, role="user",
                                content=f"请求{i}", created_at=DAY))
    rows.append(ChatMessage(
        session_id=chat.id, role="assistant", content="已开灯", created_at=DAY,
        tool_calls_json=json.dumps({"route": {"route": "fast_path"}})))
    for _ in range(3):
        rows.append(ChatMessage(
            session_id=chat.id, role="assistant", content="慢思考回复",
            created_at=DAY,
            tool_calls_json=json.dumps({"route": {"route": "slow_path"}})))
    # 一个慢请求多轮 LLM 调用 + 主动推理，都不进分母
    for round_index in (1, 2, 3):
        rows.append(ReasoningTrace(
            trace_id=f"chat-{round_index}", kind="chat", created_at=DAY,
            input_summary=json.dumps({"session_id": chat.id,
                                      "round": round_index})))
    for i in range(5):
        rows.append(ReasoningTrace(
            trace_id=f"proactive-{i}", kind="proposal", created_at=DAY))
    session.add_all(rows)
    await session.commit()

    result = await fast_path_share(
        session, start_day=DAY.date(), end_day=DAY.date())
    assert result["user_requests"] == 4
    assert result["fast_requests"] == 1 and result["slow_requests"] == 3
    assert result["share"] == 0.25
    assert result["fast_handled"] == 1 and result["slow_calls"] == 3
    assert result["source"] == "chat_message"
    assert "compat_note" in result and "definition" in result

    usage = await aggregate_usage(
        session, start_day=DAY.date(), end_day=DAY.date(), pricing={})
    assert usage["fast_path"]["share"] == 0.25


async def test_f10_fallback_counts_requests_not_calls(session) -> None:
    session.add_all([
        AuditLog(action="fast_path.execute", created_at=DAY),
        AuditLog(action="fast_path.execute", created_at=DAY),
        # 场景审计与同请求 execute 成对，不重复计
        AuditLog(action="fast_path.scene", created_at=DAY),
        ReasoningTrace(trace_id="a", kind="chat", created_at=DAY,
                       input_summary=json.dumps({"round": 1})),
        ReasoningTrace(trace_id="b", kind="chat", created_at=DAY,
                       input_summary=json.dumps({"round": 2})),
        ReasoningTrace(trace_id="c", kind="chat", created_at=DAY,
                       input_summary=json.dumps({"round": 1})),
        ReasoningTrace(trace_id="d", kind="proposal", created_at=DAY),
    ])
    await session.commit()
    result = await fast_path_share(
        session, start_day=DAY.date(), end_day=DAY.date())
    assert result["fast_requests"] == 2 and result["slow_requests"] == 2
    assert result["user_requests"] == 4 and result["share"] == 0.5
    assert result["source"] == "audit_trace_fallback"
