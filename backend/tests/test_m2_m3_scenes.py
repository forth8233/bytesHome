"""M2 离家/回家 + M3 起夜/起床验收（V2.0 6.4-6.7、14.2、15 D1）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.grading import l1_eligibility_from_counts
from app.agent.homecoming import HomecomingService, build_homecoming_card
from app.agent.leave_home import (
    LeaveHomeService,
    build_leave_home_card,
    evaluate_leave_home,
)
from app.agent.night_light import NightLightService, build_night_light_card
from app.agent.proposals import ProposalService, process_expired_proposals
from app.agent.scene_card import evaluate_l1_eligibility
from app.agent.triggers import detect_triggered_scenes
from app.agent.wake_up import WakeUpService, build_wake_up_card
from app.db.base import Base
from app.db.models import AuditLog, Member, Proposal
from app.services.config_service import DEFAULT_GLOBAL

DAY = datetime(2026, 12, 24, 18, 0)  # 周四


class _Config:
    def __init__(self, **sections):
        self._sections = sections

    def global_settings(self):
        merged = dict(DEFAULT_GLOBAL)
        merged["m0"] = {**DEFAULT_GLOBAL["m0"], **self._sections.get("m0", {})}
        for key, value in self._sections.items():
            if key != "m0":
                merged[key] = {**DEFAULT_GLOBAL.get(key, {}), **value}
        return merged


class _Adapter:
    def __init__(self, states=None):
        self.states = dict(states or {})
        self.calls = []

    async def call_service(self, domain, service, payload):
        self.calls.append((domain, service, dict(payload)))
        entity_id = payload.get("entity_id")
        if service == "turn_off":
            self.states[entity_id] = "off"
        elif service == "turn_on":
            self.states[entity_id] = "on"
        elif service == "set_cover_position":
            self.states[entity_id] = "open" if payload["position"] else "closed"
        elif service == "set_hvac_mode":
            self.states[entity_id] = payload["hvac_mode"]
        return {"ok": True}

    async def get_state(self, entity_id):
        return {"state": self.states.get(entity_id, "off"), "attributes": {}}


class _Guard:
    async def check(self, actions, member=None, source=""):
        class R:
            passed, reasons, signatures = True, [], []
        return R()


@pytest.fixture()
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, expire_on_commit=False)
    yield f
    await engine.dispose()


async def _member(factory):
    async with factory() as s:
        m = Member(username="dad", display_name="爸爸", password_hash="x",
                   role="admin")
        s.add(m)
        await s.commit()
        await s.refresh(m)
        return m


def _proposals(factory, config, adapter):
    return ProposalService(session_factory=factory, config=config,
                           adapter=adapter, guard=_Guard())


def _away_states():
    return {
        "climate.living": {"state": "cool",
                           "attributes": {"temperature": 26}},
        "light.living": {"state": "on", "attributes": {"brightness": 200}},
        "media_player.tv": {"state": "playing", "attributes": {}},
        "binary_sensor.front_door": {
            "state": "on", "attributes": {"device_class": "door",
                                          "friendly_name": "大门"}},
        "lock.front": {"state": "unlocked", "attributes": {}},
    }


def _away_ctx(minutes=10, **over):
    ctx = {"all_away": True, "any_home": False, "presence": {1: False},
           "away_since": DAY - timedelta(minutes=minutes),
           "entity_states": _away_states(),
           "leave_home": {"shadow_mode": False}}
    ctx.update(over)
    return ctx


# ---------- M2 离家收尾场景卡 ----------
def test_leave_card_stages_items_reminders_grade():
    stage1 = build_leave_home_card(_away_ctx(10), stage=1, away_minutes=10)
    assert stage1["triggered"] and stage1["grade"] == "L2b"  # 先问后做
    assert [i["entity_id"] for i in stage1["items"]] == ["climate.living"]
    assert stage1["items"][0]["action"]["data"]["temperature"] == 28.0
    # 门窗/门锁仅提醒，永不生成安防动作
    assert {r["kind"] for r in stage1["reminders"]} == {"door", "lock"}
    assert all(i["action"]["domain"] != "lock" for i in stage1["items"])

    stage2 = build_leave_home_card(_away_ctx(40), stage=2, away_minutes=40)
    assert stage2["grade"] == "L2b"
    assert {i["entity_id"] for i in stage2["items"]} == {
        "climate.living", "light.living", "media_player.tv"}
    assert all(i["action"]["service"] == "turn_off" for i in stage2["items"])
    # 撤销快照：执行前状态保存
    light = next(i for i in stage2["items"] if i["entity_id"] == "light.living")
    assert light["snapshot"]["state"] == "on"
    assert light["action"]["reverse"]["service"] == "turn_on"


@pytest.mark.parametrize("over,reason", [
    ({"visitor_mode": True}, "访客模式"),
    ({"elder_home": True}, "老人/儿童在家"),
    ({"child_home": True}, "老人/儿童在家"),
    ({"pet_home": True}, "宠物在家"),
    ({"presence_unknown": True}, "成员在场状态未知"),
    ({"members": [{"age_group": "elderly", "home": True}]}, "老人/儿童在家"),
    ({"members": [{"kind": "pet", "home": True}]}, "宠物在家"),
    ({"member_states": {1: "unknown"}}, "成员在场状态未知"),
])
def test_leave_card_exclusions(over, reason):
    card = build_leave_home_card(_away_ctx(40, **over), stage=2, away_minutes=40)
    assert not card["triggered"] and reason in card["reasons"]


def test_leave_card_not_yet_5_minutes():
    card = build_leave_home_card(_away_ctx(3), stage=1, away_minutes=3)
    assert not card["triggered"]


async def test_leave_shadow_default_and_no_duplicate_proposal(factory):
    assert DEFAULT_GLOBAL["leave_home"]["shadow_mode"] is True
    config = _Config()
    adapter = _Adapter()
    svc = _proposals(factory, config, adapter)
    async with factory() as s:
        shadow = await evaluate_leave_home(
            s, now=DAY, context=_away_ctx(
                40, leave_home={"shadow_mode": True}), proposal_service=svc)
        assert shadow["mode"] == "shadow" and shadow["proposal_id"] is None
        assert shadow["reminders"]  # 影子也记录提醒项
        assert (await s.scalars(select(Proposal))).all() == []
        # 非影子：与 F9 同一提案（逐项动作），重复评估不重复建
        first = await evaluate_leave_home(
            s, now=DAY, context=_away_ctx(40), proposal_service=svc)
        again = await evaluate_leave_home(
            s, now=DAY + timedelta(minutes=1),
            context=_away_ctx(40),  # 同一 away_since episode
            proposal_service=svc)
    assert first["proposal_id"] and again.get("already_recorded")
    async with factory() as s:
        proposals = (await s.scalars(select(Proposal))).all()
    assert len(proposals) == 1
    assert proposals[0].grade == "L2b"
    assert proposals[0].timeout_default == "skip"  # 无人回应不执行
    actions = json.loads(proposals[0].actions_json)
    assert all(a["snapshot"] for a in actions)  # 撤销快照随提案保存


async def test_leave_confirm_items_feedback_readback_undo_snapshot(factory):
    member = await _member(factory)
    config = _Config()
    adapter = _Adapter({"climate.living": "cool", "light.living": "on",
                        "media_player.tv": "playing"})
    proposals = _proposals(factory, config, adapter)
    svc = LeaveHomeService(session_factory=factory, config=config,
                           proposal_service=proposals, adapter=adapter,
                           guard=_Guard())
    result = await svc.evaluate(DAY, _away_ctx(40))
    # 取消勾选电视，其余确认；逐项反馈单独记录
    confirmed = await svc.confirm_card(
        result["proposal_id"], member,
        selected_item_ids=["climate.living", "light.living"])
    assert {c["item_id"] for c in confirmed["completed"]} == {
        "climate.living", "light.living"}
    assert confirmed["skipped"][0]["item_id"] == "media_player.tv"
    assert adapter.states["light.living"] == "off"  # 回读达标
    async with factory() as s:
        feedback = (await s.scalars(select(AuditLog).where(
            AuditLog.action == "leave_home.item_feedback"))).all()
    outcomes = {row.target: json.loads(row.detail_json)["outcome"]
                for row in feedback}
    assert outcomes["media_player.tv"] == "rejected"
    assert outcomes["light.living"] == "approved"

    # 撤销恢复执行前状态；期间手动改过不覆盖
    blocked = await svc.undo_item(
        result["proposal_id"], "light.living", member,
        manually_operated={"light.living"})
    assert blocked["undone"] is False and adapter.states["light.living"] == "off"
    undone = await svc.undo_item(result["proposal_id"], "light.living", member)
    assert undone["undone"] and adapter.states["light.living"] == "on"
    with pytest.raises(ValueError):
        await svc.undo_item(result["proposal_id"], "light.living", member)


async def test_leave_excluded_when_protected_home(factory):
    config = _Config()
    svc = _proposals(factory, config, _Adapter())
    async with factory() as s:
        result = await evaluate_leave_home(
            s, now=DAY, context=_away_ctx(40, pet_home=True),
            proposal_service=svc)
    assert result["stage"] is None and "宠物在家" in result["reasons"]


# ---------- M2 回家迎接 ----------
def _homecoming_ctx(**over):
    ctx = {
        "away_minutes": 45, "entry_event": True, "is_dark": True,
        "air_quality": {"co2": 1200, "pm25": 20},
        "entity_states": {
            "light.entry": {"state": "off", "attributes": {}},
            "climate.living": {"state": "off", "attributes": {}},
            "fan.fresh": {"state": "off", "attributes": {}},
            "lock.front": {"state": "unlocked", "attributes": {}},
        },
        "homecoming": {
            "shadow_mode": False, "entry_light_entity_id": "light.entry",
            "entry_entities": ["lock.front"],
            "climate_entities": [{"entity_id": "climate.living",
                                  "temperature": 26, "hvac_mode": "cool"}],
            "fresh_air_entity_id": "fan.fresh",
        },
        "m0": {"timeout_execute_enabled": False, "l1_enabled": False},
        "member_name": "爸爸",
    }
    ctx.update(over)
    return ctx


def test_homecoming_card_l2a_no_lock_no_name():
    card = build_homecoming_card(DAY, _homecoming_ctx())
    assert card["triggered"] and card["grade"] == "L2a"
    assert card["timeout_execute_enabled"] is False  # M0 关时先问
    assert {i["entity_id"] for i in card["items"]} == {
        "light.entry", "climate.living", "fan.fresh"}
    assert all(i["action"]["domain"] != "lock" for i in card["items"])
    assert "爸爸" not in card["phrase"]  # 不播报姓名行踪


def test_homecoming_gates_and_already_home_only_entry_light():
    assert not build_homecoming_card(
        DAY, _homecoming_ctx(away_minutes=30))["triggered"]  # 须 >30
    assert not build_homecoming_card(
        DAY, _homecoming_ctx(entry_event=False))["triggered"]
    card = build_homecoming_card(
        DAY, _homecoming_ctx(someone_home_before=True))
    assert [i["entity_id"] for i in card["items"]] == ["light.entry"]
    # 白天不开玄关灯；空气好不开新风
    day_card = build_homecoming_card(
        DAY, _homecoming_ctx(is_dark=False,
                             air_quality={"co2": 600, "pm25": 10}))
    assert {i["entity_id"] for i in day_card["items"]} == {"climate.living"}


async def test_homecoming_shadow_default_and_ask_when_m0_off(factory):
    assert DEFAULT_GLOBAL["homecoming"]["shadow_mode"] is True
    member = await _member(factory)
    config = _Config()
    adapter = _Adapter({"light.entry": "off", "climate.living": "off",
                        "fan.fresh": "off"})
    proposals = _proposals(factory, config, adapter)
    svc = HomecomingService(session_factory=factory, config=config,
                            proposal_service=proposals, adapter=adapter,
                            guard=_Guard())
    shadow_ctx = _homecoming_ctx()
    shadow_ctx["homecoming"] = {**shadow_ctx["homecoming"],
                                "shadow_mode": True}
    shadow = await svc.evaluate(DAY, shadow_ctx)
    assert shadow["mode"] == "shadow" and shadow["proposal_id"] is None
    assert adapter.calls == []

    result = await svc.evaluate(DAY, _homecoming_ctx(member_id=member.id))
    assert result["mode"] == "ask" and result["proposal_id"]
    async with factory() as s:
        proposal = await s.get(Proposal, result["proposal_id"])
        assert proposal.grade == "L2a" and proposal.status == "pending"
        # M0 超时执行关：过期取消，绝不超时执行
        proposal.expire_at = DAY - timedelta(minutes=1)
        await s.commit()
        expired = await process_expired_proposals(
            s, DAY, timeout_execute_enabled=False)
        await s.refresh(proposal)
    assert expired["cancelled"] == 1 and proposal.status == "cancelled"
    assert adapter.calls == []


# ---------- M3 起夜微光 ----------
def _night_ctx(**over):
    ctx = {
        "entity_states": {
            "binary_sensor.corridor_motion": {"state": "on", "attributes": {}},
            "light.corridor": {"state": "off", "attributes": {}},
        },
        "night_light": {
            "shadow_mode": False,
            "sensors": [{"sensor_entity_id": "binary_sensor.corridor_motion",
                         "light_entity_id": "light.corridor",
                         "area": "corridor", "room_type": "normal"}],
        },
        "m0": {"l1_enabled": False},
    }
    ctx.update(over)
    return ctx


NIGHT = datetime(2026, 12, 25, 2, 30)


def test_night_card_deterministic_10pct_sensor_required():
    card = build_night_light_card(NIGHT, _night_ctx())
    assert card["triggered"] and card["llm_used"] is False
    assert card["items"][0]["action"]["data"]["brightness_pct"] == 10
    # 无传感器不做；白天不做；灯已开排除；手动操作排除
    no_sensor = _night_ctx()
    no_sensor["night_light"] = {"shadow_mode": False, "sensors": []}
    assert not build_night_light_card(NIGHT, no_sensor)["triggered"]
    assert not build_night_light_card(DAY, _night_ctx())["triggered"]
    on_ctx = _night_ctx()
    on_ctx["entity_states"]["light.corridor"]["state"] = "on"
    assert not build_night_light_card(NIGHT, on_ctx)["triggered"]
    assert not build_night_light_card(
        NIGHT, _night_ctx(manually_operated={"light.corridor"}))["triggered"]


def test_night_d1_authorization_and_elderly_bedroom_no_exception():
    # 未单独授权：不进 L1 候选
    card = build_night_light_card(NIGHT, _night_ctx())
    assert card["l1_candidate"] is False and card["grade"] == "L2b"
    # 走廊单独授权：可为 L1 候选（仍须资格+M0）
    ctx = _night_ctx()
    ctx["night_light"] = {**ctx["night_light"], "d1_authorized": True,
                          "authorized_light_entity_ids": ["light.corridor"]}
    assert build_night_light_card(NIGHT, ctx)["l1_candidate"] is True
    # 老人卧室内不开例外：即使授权也不进 L1
    elder = _night_ctx()
    elder["night_light"] = {
        "shadow_mode": False, "d1_authorized": True,
        "authorized_light_entity_ids": ["light.corridor"],
        "sensors": [{"sensor_entity_id": "binary_sensor.corridor_motion",
                     "light_entity_id": "light.corridor",
                     "area": "elderly_bedroom", "room_type": "elderly"}]}
    elder_card = build_night_light_card(NIGHT, elder)
    assert elder_card["triggered"] and elder_card["l1_candidate"] is False
    # 儿童房同样不进 L1
    elder["night_light"]["sensors"][0]["room_type"] = "child"
    elder["night_light"]["sensors"][0]["area"] = "bathroom"
    assert build_night_light_card(NIGHT, elder)["l1_candidate"] is False


async def test_night_shadow_default_ask_and_vacant_turn_off_own_light(factory):
    assert DEFAULT_GLOBAL["night_light"]["shadow_mode"] is True
    assert DEFAULT_GLOBAL["night_light"]["d1_authorized"] is False
    member = await _member(factory)
    config = _Config()
    adapter = _Adapter({"light.corridor": "off"})
    proposals = _proposals(factory, config, adapter)
    svc = NightLightService(session_factory=factory, config=config,
                            proposal_service=proposals, adapter=adapter,
                            guard=_Guard())
    shadow_ctx = _night_ctx()
    shadow_ctx["night_light"] = {**shadow_ctx["night_light"],
                                 "shadow_mode": True}
    shadow = await svc.evaluate(NIGHT, shadow_ctx)
    assert shadow["mode"] == "shadow" and adapter.calls == []

    # 非影子未授权/未达标：先问 L2b，不自动开
    result = await svc.evaluate(NIGHT, _night_ctx(member_id=member.id))
    assert result["mode"] == "ask" and result["grade"] == "L2b"
    assert adapter.calls == []
    confirmed = await svc.confirm_card(result["proposal_id"], member)
    assert confirmed["completed"] and adapter.states["light.corridor"] == "on"

    # 无人 3 分钟关本场景自己开的灯
    vacant_ctx = _night_ctx(vacant_minutes=3)
    vacant_ctx["entity_states"]["binary_sensor.corridor_motion"]["state"] = "off"
    vacant_ctx["entity_states"]["light.corridor"] = {
        "state": "on", "attributes": {"brightness": 26}}  # ≈10%
    off = await svc.evaluate(NIGHT + timedelta(minutes=5), vacant_ctx)
    assert off["turned_off"][0]["turned_off"] is True
    assert adapter.states["light.corridor"] == "off"


async def test_night_vacant_manual_operation_not_turned_off(factory):
    member = await _member(factory)
    config = _Config()
    adapter = _Adapter({"light.corridor": "off"})
    proposals = _proposals(factory, config, adapter)
    svc = NightLightService(session_factory=factory, config=config,
                            proposal_service=proposals, adapter=adapter,
                            guard=_Guard())
    result = await svc.evaluate(NIGHT, _night_ctx(member_id=member.id))
    await svc.confirm_card(result["proposal_id"], member)
    # 期间手动调亮到 80%：无人也不关
    ctx = _night_ctx(vacant_minutes=5)
    ctx["entity_states"]["binary_sensor.corridor_motion"]["state"] = "off"
    ctx["entity_states"]["light.corridor"] = {
        "state": "on", "attributes": {"brightness": 204}}
    off = await svc.evaluate(NIGHT + timedelta(minutes=10), ctx)
    assert off["turned_off"][0]["turned_off"] is False
    assert adapter.states["light.corridor"] == "on"


async def test_night_auto_requires_d1_eligibility_and_m0(factory):
    member = await _member(factory)
    config = _Config(m0={"l1_enabled": True})
    adapter = _Adapter({"light.corridor": "off"})
    proposals = _proposals(factory, config, adapter)
    svc = NightLightService(session_factory=factory, config=config,
                            proposal_service=proposals, adapter=adapter,
                            guard=_Guard())
    ctx = _night_ctx(member_id=member.id, l1_eligible=True,
                     m0={"l1_enabled": True})
    ctx["night_light"] = {**ctx["night_light"], "d1_authorized": True,
                          "authorized_light_entity_ids": ["light.corridor"]}
    result = await svc.evaluate(NIGHT, ctx)
    assert result["mode"] == "auto" and result["executed"] is True
    assert adapter.states["light.corridor"] == "on"
    # M0 L1 关时即使授权+达标也先问
    adapter2 = _Adapter({"light.corridor": "off"})
    svc2 = NightLightService(
        session_factory=factory, config=_Config(),
        proposal_service=_proposals(factory, _Config(), adapter2),
        adapter=adapter2, guard=_Guard())
    ctx2 = _night_ctx(member_id=member.id, l1_eligible=True,
                      m0={"l1_enabled": False})
    ctx2["night_light"] = ctx["night_light"]
    result2 = await svc2.evaluate(NIGHT + timedelta(hours=1), ctx2)
    assert result2["mode"] == "ask" and adapter2.calls == []


# ---------- M3 起床预备 ----------
def _wake_ctx(**over):
    ctx = {
        "wake_time": "07:00",
        "entity_states": {
            "climate.bedroom": {"state": "off", "attributes": {}},
            "cover.bedroom": {"state": "closed",
                              "attributes": {"current_position": 0}},
            "light.bedroom": {"state": "off", "attributes": {}},
            "fan.vent": {"state": "off", "attributes": {}},
        },
        "wake_up": {
            "shadow_mode": False, "wake_time": "07:00",
            "climate_entities": [{"entity_id": "climate.bedroom",
                                  "temperature": 24, "hvac_mode": "heat"}],
            "curtain_entities": [{"entity_id": "cover.bedroom",
                                  "position": 80}],
            "light_entities": [{"entity_id": "light.bedroom",
                                "brightness_pct": 60}],
            "ventilation_entity_id": "fan.vent",
        },
        "m0": {"timeout_execute_enabled": False},
    }
    ctx.update(over)
    return ctx


def test_wake_card_phases_holiday_shared_severe_weather():
    card = build_wake_up_card(datetime(2026, 12, 24, 21, 0), _wake_ctx(),
                              target_date=datetime(2026, 12, 25).date())
    assert card["triggered"] and card["grade"] == "L2a"
    phases = {i["entity_id"]: i["phase"] for i in card["items"]}
    assert phases["climate.bedroom"] == "pre_wake"
    assert phases["cover.bedroom"] == "wake"
    # 节假日未设置起床：不触发（2026-12-26 周六）
    holiday = build_wake_up_card(datetime(2026, 12, 25, 21, 0), _wake_ctx(),
                                 target_date=datetime(2026, 12, 26).date())
    assert not holiday["triggered"] and "节假日未设置" in holiday["reasons"][0]
    # 同卧室作息不同：只提醒 L3，无可执行项
    shared = build_wake_up_card(
        DAY, _wake_ctx(shared_room_different_schedule=True),
        target_date=datetime(2026, 12, 25).date())
    assert not shared["triggered"] and shared["grade"] == "L3"
    assert shared["reminders"]
    # 恶劣天气：不开通风，窗帘仍可缓开
    severe = build_wake_up_card(
        DAY, _wake_ctx(severe_weather=True),
        target_date=datetime(2026, 12, 25).date())
    assert "fan.vent" not in {i["entity_id"] for i in severe["items"]}
    assert "cover.bedroom" in {i["entity_id"] for i in severe["items"]}


async def test_wake_shadow_propose_confirm_next_day_phases(factory):
    assert DEFAULT_GLOBAL["wake_up"]["shadow_mode"] is True
    member = await _member(factory)
    config = _Config()
    adapter = _Adapter({"climate.bedroom": "off", "cover.bedroom": "closed",
                        "light.bedroom": "off", "fan.vent": "off"})
    proposals = _proposals(factory, config, adapter)
    svc = WakeUpService(session_factory=factory, config=config,
                        proposal_service=proposals, adapter=adapter,
                        guard=_Guard())
    evening = datetime(2026, 12, 24, 21, 0)
    shadow_ctx = _wake_ctx()
    shadow_ctx["wake_up"] = {**shadow_ctx["wake_up"], "shadow_mode": True}
    shadow = await svc.evaluate(evening, shadow_ctx)
    assert shadow["mode"] == "shadow" and shadow["proposal_id"] is None

    proposed = await svc.evaluate(evening, _wake_ctx(member_id=member.id))
    assert proposed["mode"] == "ask" and proposed["proposal_id"]
    assert adapter.calls == []  # 前一晚只提议不执行
    plan = await svc.confirm_plan(proposed["proposal_id"], member)
    assert plan["plan_confirmed"] and adapter.calls == []

    # 次日 06:50 前 10 分钟只调空调；07:00 缓开窗帘/渐亮/通风
    pre = await svc.evaluate(datetime(2026, 12, 25, 6, 50),
                             _wake_ctx(member_id=member.id, member=member))
    assert pre["due_phases"] == ["pre_wake"]
    assert [c[0] for c in adapter.calls] == ["climate"]
    at_wake = await svc.evaluate(datetime(2026, 12, 25, 7, 0),
                                 _wake_ctx(member_id=member.id, member=member))
    assert at_wake["due_phases"] == ["wake"]
    assert {c[0] for c in adapter.calls} >= {"cover", "light", "fan"}
    # 重复评估不重复执行
    again = await svc.evaluate(datetime(2026, 12, 25, 7, 5),
                               _wake_ctx(member_id=member.id, member=member))
    assert again["executed"] is False


async def test_wake_unconfirmed_plan_not_executed(factory):
    config = _Config()
    adapter = _Adapter({"climate.bedroom": "off"})
    svc = WakeUpService(session_factory=factory, config=config,
                        proposal_service=_proposals(factory, config, adapter),
                        adapter=adapter, guard=_Guard())
    result = await svc.evaluate(datetime(2026, 12, 25, 7, 0), _wake_ctx())
    assert result["executed"] is False and adapter.calls == []
    assert "未确认" in result["reasons"][0]


# ---------- L1 评估门槛 ----------
def test_l1_eligibility_thresholds_only_recommend():
    assert not l1_eligibility_from_counts(59, 0)["eligible"]
    assert not l1_eligibility_from_counts(60, 3)["eligible"]  # 5% 不算 <5%
    report = l1_eligibility_from_counts(60, 2, manual_reverted=0)
    assert report["eligible"] and report["recommend_open"] is True
    assert report["auto_open"] is False
    assert report["m0_l1_enabled"] is False  # M0 开关默认仍关，不自动开
    # 撤销+手动改回合计分子
    assert not l1_eligibility_from_counts(100, 3, manual_reverted=2)["eligible"]
    assert DEFAULT_GLOBAL["m0"]["l1_enabled"] is False
    assert DEFAULT_GLOBAL["m0"]["timeout_execute_enabled"] is False


async def test_l1_eligibility_by_scene_from_audits(factory):
    async with factory() as s:
        for i in range(60):
            s.add(AuditLog(action="night_light.item_executed",
                           target="light.corridor", detail_json="{}"))
        for i in range(2):
            s.add(AuditLog(action="night_light.item_undone",
                           target="light.corridor", detail_json="{}"))
        s.add(AuditLog(action="homecoming.item_executed",
                       target="light.entry", detail_json="{}"))
        await s.commit()
        night = await evaluate_l1_eligibility(s, "night_light")
        home = await evaluate_l1_eligibility(s, "homecoming")
    assert night["executed"] == 60 and night["undone"] == 2
    assert night["eligible"] and night["auto_open"] is False
    assert home["executed"] == 1 and not home["eligible"]  # 按场景隔离


# ---------- 接管去重 ----------
def test_takeover_suppresses_generic_scenes():
    now = datetime(2026, 12, 24, 7, 5)
    scenes = detect_triggered_scenes(now, {
        "arrived_member_ids": [1], "arrive_space_ids": [2],
        "any_home": True, "bedroom_space_id": 3, "wake_time": "07:00",
        "homecoming_takeover": True, "wake_up_takeover": True,
        "night_light_takeover": True,
        "scene_signals": {"night_path": True},
    })
    keys = {s for s, _ in scenes}
    assert "arrive_home" not in keys and "wake_up" not in keys
    assert "night_path" not in keys


async def test_wake_generic_approve_registers_plan_not_execute(factory):
    member = await _member(factory)
    config = _Config()
    adapter = _Adapter({"climate.bedroom": "off", "cover.bedroom": "closed",
                        "light.bedroom": "off", "fan.vent": "off"})
    proposals = _proposals(factory, config, adapter)
    svc = WakeUpService(session_factory=factory, config=config,
                        proposal_service=proposals, adapter=adapter,
                        guard=_Guard())
    proposed = await svc.evaluate(datetime(2026, 12, 24, 21, 0),
                                  _wake_ctx(member_id=member.id))
    async with factory() as s:
        proposal = await s.get(Proposal, proposed["proposal_id"])
        assert proposal.timeout_default == "skip"  # 永不超时执行计划
        # 提案有效期覆盖到次日，不会在前一晚 15 分钟后过期
        assert (proposal.expire_at - proposal.created_at).total_seconds() > 3600
    approved = await proposals.approve(proposed["proposal_id"], member)
    assert approved["status"] == "approved"
    assert approved["execution_result"]["plan_confirmed"] is True
    assert adapter.calls == []  # 通用审批不立即执行


async def test_wiring_context_unknown_protected_and_takeover(factory):
    from app.agent.wiring import build_trigger_context

    class Cfg:
        def global_settings(self):
            return {
                "presence_map": {"person.dad": 1, "person.gran": 2},
                "homecoming": {"enabled": True, "shadow_mode": True,
                               "entry_light_entity_id": "light.entry",
                               "entry_entities": ["lock.front"]},
                "night_light": {"enabled": True, "shadow_mode": True,
                                "sensors": [{"sensor_entity_id": "binary_sensor.m",
                                             "light_entity_id": "light.c",
                                             "area": "corridor"}]},
                "m0": {"l1_enabled": False, "timeout_execute_enabled": False},
            }

    async with factory() as s:
        s.add_all([
            Member(id=1, username="dad", password_hash="x", age_group="adult"),
            Member(id=2, username="gran", password_hash="x",
                   age_group="elderly"),
        ])
        await s.commit()
        states = {
            "person.dad": {"state": "not_home", "attributes": {}},
            "person.gran": {"state": "unknown", "attributes": {}},
            "sun.sun": {"state": "below_horizon", "attributes": {}},
            "lock.front": {"state": "unlocked", "attributes": {},
                           # 带本地时区的 aware 时间，_parse_ts 转回本地 naive 后与 DAY 对齐，
                           # 不随进程 TZ 漂移（naive 会被按 UTC 解释再偏移）
                           "last_changed": DAY.replace(
                               tzinfo=datetime.now().astimezone().tzinfo).isoformat()},
        }
        ctx = await build_trigger_context(s, states, Cfg(), now=DAY)
    # 状态未知不算离家：不误判全员离家
    assert ctx["presence_unknown"] is True and ctx["all_away"] is False
    assert ctx["homecoming_takeover"] is True
    assert ctx["night_light_takeover"] is True
    assert ctx["entry_event"] is True and ctx["is_dark"] is True
