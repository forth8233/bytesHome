"""M4 舒适类 + M5 看护验收（V2.0 6.8/6.9/6.10、14.2 M4/M5、15 D3）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.care import (
    CallableChannel,
    CareService,
    UnconfiguredChannel,
    care_chain_enabled,
)
from app.agent.comfort import ComfortService, build_comfort_card
from app.agent.emergency import clear_emergencies, set_emergency
from app.agent.proposals import (
    ProposalService,
    process_expired_proposals,
    recover_executing_proposals,
)
from app.agent.reminders import evaluate_child_reminder, evaluate_elder_reminder
from app.agent.suppression import (
    arbitrate_candidates,
    median_from_daily_counts,
    reminder_median_stats,
)
from app.agent.triggers import detect_triggered_scenes
from app.agent.watchdog import reconcile_on_reconnect
from app.db.base import Base
from app.db.models import AuditLog, Member, MemberPreference, Proposal, Space
from app.services.config_service import DEFAULT_GLOBAL

NOW = datetime(2026, 12, 24, 20, 0)  # 周四晚（非安静时段）


class _Config:
    def __init__(self, **sections):
        self._sections = sections

    def global_settings(self):
        merged = dict(DEFAULT_GLOBAL)
        for key, value in self._sections.items():
            base = DEFAULT_GLOBAL.get(key)
            merged[key] = {**base, **value} if isinstance(base, dict) else value
        return merged


class _Adapter:
    def __init__(self, states=None):
        self.states = dict(states or {})
        self.calls = []

    async def call_service(self, domain, service, payload):
        self.calls.append((domain, service, dict(payload)))
        entity_id = payload.get("entity_id")
        raw = self.states.get(entity_id)
        attrs = dict(raw.get("attributes") or {}) if isinstance(raw, dict) else {}
        if service == "turn_off":
            state = "off"
        elif service == "turn_on":
            state = "on"
            if payload.get("brightness_pct") is not None:
                attrs["brightness"] = round(payload["brightness_pct"] / 100 * 255)
        elif service == "set_temperature":
            state = "cool"
            attrs["temperature"] = payload["temperature"]
        elif service == "set_cover_position":
            attrs["current_position"] = payload["position"]
            state = "open" if payload["position"] else "closed"
        else:
            state = "on"
        self.states[entity_id] = {"state": state, "attributes": attrs}
        return {"ok": True}

    async def get_state(self, entity_id):
        raw = self.states.get(entity_id, {"state": "off", "attributes": {}})
        return raw if isinstance(raw, dict) else {"state": raw, "attributes": {}}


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
    clear_emergencies()


async def _member(factory, username="dad", **kw):
    async with factory() as s:
        m = Member(username=username, display_name=username,
                   password_hash="x", role="admin", **kw)
        s.add(m)
        await s.commit()
        await s.refresh(m)
        return m


def _ctx(scene, cfg, states, **over):
    ctx = {"comfort": {"shadow_mode": False, "scenes": {scene: cfg}},
           "entity_states": states, "occupied": True, "member_id": 1,
           "m0": {"l1_enabled": False, "timeout_execute_enabled": False}}
    ctx.update(over)
    return ctx


def _st(state, **attrs):
    return {"state": state, "attributes": attrs}


# ---------- M4 ① 空气质量 ----------

def test_air_quality_requires_signal_and_emergency_blocks():
    cfg = {"co2_entity_id": "sensor.co2", "pm25_entity_id": "sensor.pm25",
           "fresh_air_entity_id": "fan.fresh"}
    states = {"sensor.co2": _st("1400"), "fan.fresh": _st("off")}
    card = build_comfort_card("air_quality", NOW, _ctx("air_quality", cfg, states))
    assert card["triggered"] and card["grade"] == "L2a"
    assert card["mode"] == "ask" and not card["auto_execute"]  # M0 关先问
    # 必需信号缺失不触发
    missing = build_comfort_card(
        "air_quality", NOW,
        _ctx("air_quality", cfg, {"fan.fresh": _st("off")}))
    assert not missing["triggered"] and missing["unknowns"]
    # 燃气/烟感告警禁止开新风
    for kind in ("gas_alarm", "smoke_alarm"):
        blocked = build_comfort_card(
            "air_quality", NOW,
            _ctx("air_quality", cfg, states, **{kind: True}))
        assert not blocked["triggered"] and not blocked["items"]


# ---------- M4 ② 温湿度 + 多人仲裁 + 手动让位 ----------

async def test_climate_comfort_arbitration_and_manual_yield(factory):
    dad = await _member(factory, "dad")
    mom = await _member(factory, "mom", relation="mother")
    gran = await _member(factory, "gran", relation="mother",
                         age_group="elderly")
    async with factory() as s:
        space = Space(name="客厅", entity_prefix="living")
        s.add(space)
        await s.flush()
        # 个人（妈妈 24）> 空间（23）> 家庭（22）
        s.add_all([
            MemberPreference(member_id=mom.id, key="comfort.target_temperature",
                             value="24", scope="member", source="learned"),
            MemberPreference(member_id=dad.id, key="comfort.target_temperature",
                             value="23", scope="space"),
            MemberPreference(member_id=gran.id, key="comfort.target_temperature",
                             value="22", scope="home"),
        ])
        await s.commit()
        space_id = space.id
    cfg = {"temperature_entity_id": "sensor.temp",
           "humidity_entity_id": "sensor.hum",
           "climate_entity_id": "climate.living",
           "humidifier_entity_id": "humidifier.living",
           "space_id": space_id}
    states = {"sensor.temp": _st("27"), "sensor.hum": _st("30"),
              "climate.living": _st("cool", temperature=26),
              "humidifier.living": _st("off")}
    config = _Config(comfort={"shadow_mode": True, "scenes": {
        "climate_comfort": cfg}})
    svc = ComfortService(session_factory=factory, config=config)
    result = await svc.evaluate(
        "climate_comfort", NOW,
        {"entity_states": states, "occupied": True, "member_id": dad.id,
         "present_member_ids": [dad.id, mom.id]})
    assert result["mode"] == "shadow" and result["triggered"]
    assert result["target_temperature"] == 24.0  # 个人层胜出
    assert result["preference_arbitration"]["source_layer"] == "member"
    assert {i["entity_id"] for i in result["items"]} == {
        "climate.living", "humidifier.living"}
    # 手动调整后 30 分钟不动空调
    manual = build_comfort_card(
        "climate_comfort", NOW,
        _ctx("climate_comfort", cfg, states,
             resolved_preference={"value": 24, "source_layer": "member"},
             manual_adjusted_at={"climate.living": NOW - timedelta(minutes=10)}))
    assert "climate.living" not in {i["entity_id"] for i in manual["items"]}
    # 无在场不触发
    away = build_comfort_card(
        "climate_comfort", NOW,
        _ctx("climate_comfort", cfg, states, occupied=False))
    assert not away["triggered"]


# ---------- M4 ③④ 洗澡/做饭 ----------

def test_shower_and_cooking_boundaries():
    shower_cfg = {"humidity_entity_id": "sensor.bath_hum",
                  "exhaust_entity_id": "fan.bath"}
    states = {"sensor.bath_hum": _st("85"), "fan.bath": _st("off")}
    card = build_comfort_card("shower", NOW, _ctx(
        "shower", shower_cfg, states, previous_humidity=55))
    assert card["triggered"]
    assert all("water_heater" not in i["entity_id"] for i in card["items"])
    no_rise = build_comfort_card("shower", NOW, _ctx(
        "shower", shower_cfg, states, previous_humidity=82))
    assert not no_rise["triggered"]

    cooking_cfg = {"range_hood_entity_id": "fan.hood",
                   "exhaust_entity_id": "fan.kitchen"}
    cstates = {"fan.hood": _st("on"), "fan.kitchen": _st("off")}
    card = build_comfort_card("cooking", NOW, _ctx("cooking", cooking_cfg, cstates))
    assert card["triggered"]
    assert all("stove" not in i["entity_id"] for i in card["items"])
    # 燃气告警禁任何电器
    gas = build_comfort_card("cooking", NOW, _ctx(
        "cooking", cooking_cfg, cstates, gas_alarm=True))
    assert not gas["triggered"] and not gas["items"]
    # 功率信号也可触发
    power_cfg = {"kitchen_power_entity_id": "sensor.kitchen_power",
                 "exhaust_entity_id": "fan.kitchen"}
    power = build_comfort_card("cooking", NOW, _ctx(
        "cooking", power_cfg,
        {"sensor.kitchen_power": _st("800"), "fan.kitchen": _st("off")}))
    assert power["triggered"]


# ---------- M4 ⑤ 观影 ----------

def test_movie_play_pause_and_other_activity():
    cfg = {"media_entity_id": "media_player.tv",
           "light_entities": [{"entity_id": "light.living",
                               "brightness_pct": 10}],
           "curtain_entities": [{"entity_id": "cover.living", "position": 0}]}
    states = {"media_player.tv": _st("playing"),
              "light.living": _st("on", brightness=255),
              "cover.living": _st("open", current_position=100)}
    card = build_comfort_card("movie", NOW, _ctx("movie", cfg, states))
    assert card["triggered"] and len(card["items"]) == 2
    others = build_comfort_card("movie", NOW, _ctx(
        "movie", cfg, states, other_activity=True))
    assert not others["triggered"]
    paused_states = {**states, "media_player.tv": _st("paused"),
                     "light.living": _st("on", brightness=26),
                     "cover.living": _st("closed", current_position=0)}
    paused = build_comfort_card("movie", NOW, _ctx(
        "movie", cfg, paused_states,
        movie_snapshot={
            "light.living": {"state": "on", "attributes": {"brightness": 255}},
            "cover.living": {"state": "open",
                             "attributes": {"current_position": 100}}}))
    assert paused["triggered"] and len(paused["items"]) == 2
    no_snap = build_comfort_card("movie", NOW, _ctx("movie", cfg, paused_states))
    assert not no_snap["triggered"]


# ---------- M4 ⑥ 无人节能拆分 ----------

async def test_vacancy_saving_split_and_confirm(factory):
    cfg = {"presence_entity_id": "binary_sensor.living_presence",
           "adjust_entities": [{"entity_id": "climate.living",
                                "temperature": 28}],
           "shutdown_entities": ["light.living", "water_heater.bath"]}
    states = {"binary_sensor.living_presence": _st("off"),
              "climate.living": _st("cool", temperature=24),
              "light.living": _st("on", brightness=200),
              "water_heater.bath": _st("on")}
    card = build_comfort_card("vacancy_saving", NOW, _ctx(
        "vacancy_saving", cfg, states, occupied=False, vacant_minutes=45))
    assert card["triggered"] and card["grade"] == "L2b"  # 整卡最严格
    assert card["adjust_item_ids"] == ["climate.living"]
    assert card["shutdown_item_ids"] == ["light.living"]  # 热水器不进卡
    shutdown = next(i for i in card["items"] if i["kind"] == "shutdown")
    assert shutdown["grade"] == "L2b" and not shutdown["default_checked"]
    adjust = next(i for i in card["items"] if i["kind"] == "climate_adjust")
    assert adjust["grade"] == "L2a"  # 调节可自动语义，M0 关先问
    assert card["timeout_default"] == "skip"
    # 存在信号缺失无法判断
    unknown = build_comfort_card("vacancy_saving", NOW, _ctx(
        "vacancy_saving", cfg, {}, occupied=None, vacant_minutes=None))
    assert not unknown["triggered"] and unknown["unknowns"]

    # 非影子先问提案 -> 逐项确认只执行勾选项 -> 回读 -> 逐项撤销
    member = await _member(factory)
    adapter = _Adapter(states)
    config = _Config(comfort={"shadow_mode": False, "scenes": {
        "vacancy_saving": {**cfg, "shadow_mode": False}}})
    proposals = ProposalService(session_factory=factory, config=config,
                                adapter=adapter, guard=_Guard())
    svc = ComfortService(session_factory=factory, config=config,
                         proposal_service=proposals, adapter=adapter,
                         guard=_Guard())
    result = await svc.evaluate("vacancy_saving", NOW, {
        "entity_states": states, "occupied": False, "vacant_minutes": 45,
        "member_id": member.id})
    assert result["proposal_id"] and adapter.calls == []  # 先问不执行
    confirmed = await svc.confirm_card(
        result["proposal_id"], member,
        selected_item_ids=["climate.living"])  # 关机项未勾不关
    assert [c["item_id"] for c in confirmed["completed"]] == ["climate.living"]
    assert adapter.states["light.living"]["state"] == "on"
    undone = await svc.undo_item(result["proposal_id"], "climate.living", member)
    assert undone["undone"]
    assert adapter.states["climate.living"]["attributes"]["temperature"] == 24


# ---------- M4 ⑦ 光照与日照 ----------

def test_lighting_sunlight_manual_yield():
    cfg = {"illuminance_entity_id": "sensor.lux",
           "light_entities": [{"entity_id": "light.living",
                               "brightness_pct": 60}],
           "curtain_entities": [{"entity_id": "cover.living", "position": 0}]}
    dark = {"sensor.lux": _st("10"), "sun.sun": _st("below_horizon"),
            "light.living": _st("off"),
            "cover.living": _st("open", current_position=100)}
    card = build_comfort_card("lighting_sunlight", NOW,
                              _ctx("lighting_sunlight", cfg, dark))
    assert card["triggered"] and len(card["items"]) == 2
    manual = build_comfort_card("lighting_sunlight", NOW, _ctx(
        "lighting_sunlight", cfg, dark,
        manually_operated=["light.living", "cover.living"]))
    assert not manual["triggered"]  # 手动后让位
    glare = {**dark, "sensor.lux": _st("2000"), "sun.sun": _st("above_horizon")}
    card = build_comfort_card("lighting_sunlight", NOW,
                              _ctx("lighting_sunlight", cfg, glare))
    assert card["triggered"]
    assert card["items"][0]["action"]["data"]["position"] == 30


def test_comfort_shadow_default_and_takeover():
    assert DEFAULT_GLOBAL["comfort"]["shadow_mode"] is True
    assert all(s["shadow_mode"] for s in
               DEFAULT_GLOBAL["comfort"]["scenes"].values())
    assert DEFAULT_GLOBAL["m0"]["l1_enabled"] is False
    assert DEFAULT_GLOBAL["m0"]["timeout_execute_enabled"] is False
    # 接管后通用场景不重复触发
    triggered = detect_triggered_scenes(NOW, {
        "comfort_takeover": {"air_quality"},
        "scene_signals": {"air_quality": {"space_id": 1},
                          "movie": {"space_id": 1}}})
    assert ("air_quality", 1) not in triggered
    assert ("movie", 1) in triggered


# ---------- 6.10 全局抑制仲裁 ----------

def test_suppression_arbitration_rules():
    candidates = [
        {"id": "energy", "scene_key": "vacancy_saving", "category": "energy",
         "member_id": 1, "grade": "L2a"},
        {"id": "env", "scene_key": "air_quality", "category": "environment",
         "member_id": 1, "grade": "L2a"},
        {"id": "safety1", "kind": "gas", "category": "safety",
         "member_id": 1, "grade": "L3"},
        {"id": "safety2", "kind": "water", "category": "safety",
         "member_id": 1, "grade": "L3"},
    ]
    result = arbitrate_candidates(candidates, now=NOW, daily_counts={1: 5})
    allowed = {c["id"] for c in result["allowed"]}
    # 安全豁免上限+同窗口一条；非安全达上限被抑制
    assert allowed == {"safety1", "safety2"}
    assert {c["id"] for c in result["suppressed"]} == {"env", "energy"}

    # 优先级 + 同窗口只发一条
    result = arbitrate_candidates(candidates[:2], now=NOW, daily_counts={1: 0})
    assert [c["id"] for c in result["allowed"]] == ["env"]  # 环境 > 用能
    assert result["deferred"][0]["id"] == "energy"

    # 安静时段顺延；过期丢弃；安全可破
    quiet_now = datetime(2026, 12, 24, 23, 30)
    result = arbitrate_candidates([
        {"id": "env", "category": "environment", "member_id": 1,
         "grade": "L2a"},
        {"id": "old", "category": "routine", "member_id": 2, "grade": "L2b",
         "expires_at": datetime(2026, 12, 25, 1, 0)},
        {"id": "gas", "kind": "gas", "member_id": 1, "grade": "L3"},
    ], now=quiet_now)
    assert [c["id"] for c in result["allowed"]] == ["gas"]
    assert result["deferred"][0]["defer_until"] == "2026-12-25T07:00:00"
    assert result["suppressed"][0]["id"] == "old"

    # 拒绝冷却翻倍 + 连拒 3 降级 + 客人降级（安全豁免降级）
    result = arbitrate_candidates([
        {"id": "cooling", "category": "environment", "member_id": 1,
         "grade": "L2a", "consecutive_rejects": 2,
         "last_rejected_at": NOW - timedelta(minutes=30)},  # 冷却 60 分钟
        {"id": "downgraded", "category": "routine", "member_id": 2,
         "grade": "L1", "consecutive_rejects": 3,
         "last_rejected_at": NOW - timedelta(days=1)},
    ], now=NOW, guest_mode=True)
    assert result["suppressed"][0]["id"] == "cooling"
    # L1 -连拒降-> L2a -客人降-> L2b
    assert result["allowed"][0]["adjusted_grade"] == "L2b"

    # 手动 30 分钟 + 无人在场舒适类
    result = arbitrate_candidates([
        {"id": "manual", "category": "environment", "member_id": 1,
         "grade": "L2a", "manual_adjusted_minutes_ago": 10},
        {"id": "empty", "category": "environment", "member_id": 2,
         "grade": "L2a", "occupied": False, "comfort": True},
    ], now=NOW)
    assert len(result["suppressed"]) == 2 and not result["allowed"]


# ---------- 提醒中位数 ----------

async def test_reminder_median_stats(factory):
    pure = median_from_daily_counts({1: {"d1": 1, "d2": 2, "d3": 9},
                                     2: {"d1": 0, "d2": 1, "d3": 2}})
    assert pure["per_member"]["1"]["median"] == 2
    assert pure["overall_median"] == 1.5 and pure["meets_target"]
    assert not median_from_daily_counts({1: {"d1": 5, "d2": 6}})["meets_target"]

    member = await _member(factory)
    async with factory() as s:
        for i in range(4):  # 今天 4 条非安全 + 1 条安全（不计）
            s.add(AuditLog(member_id=member.id,
                           action="proactive.reminder_sent",
                           target=f"t{i}", created_at=NOW,
                           detail_json=json.dumps(
                               {"kind": "air_quality", "safety": False})))
        s.add(AuditLog(member_id=member.id, action="proactive.reminder_sent",
                       target="safe", created_at=NOW,
                       detail_json=json.dumps({"kind": "gas", "safety": True})))
        await s.commit()
        stats = await reminder_median_stats(
            s, days=3, end_day=NOW.date())
    counts = stats["per_member"][str(member.id)]["daily_counts"]
    assert counts[NOW.date().isoformat()] == 4  # 安全不计
    assert stats["excludes_safety"] and stats["target"] == 3


# ---------- M5 信号缺失明说 ----------

def test_signal_missing_says_unknown():
    late = datetime(2026, 12, 24, 18, 20)
    events = evaluate_child_reminder(
        {"signal_missing": True}, None, late)
    assert events[0]["conclusion"] == "unknown"
    assert "无法判断" in events[0]["message"]
    assert "未回家" not in events[0]["message"]
    elder = evaluate_elder_reminder(
        {"signal_missing": True, "last_activity_at": None}, None,
        datetime(2026, 12, 24, 11, 0))
    assert elder[0]["conclusion"] == "unknown"
    assert "无法判断" in elder[0]["message"]
    assert "一切正常" not in elder[0]["message"]


# ---------- M5 D3 影子 + 独立通道未配置 ----------

async def test_care_d3_shadow_and_unconfigured_channel(factory):
    assert DEFAULT_GLOBAL["care"]["shadow_validation"] is True
    assert DEFAULT_GLOBAL["care"]["auto_escalation_enabled"] is False
    assert DEFAULT_GLOBAL["care"]["independent_channel_configured"] is False
    assert not care_chain_enabled(DEFAULT_GLOBAL["care"])

    sent = []

    async def sender(contact, **kw):
        sent.append(contact)
        return True

    svc = CareService(session_factory=factory,
                      channel=CallableChannel(sender), config=_Config())
    event = {"kind": "child_not_home", "level": 1, "message": "还没到家"}
    result = await svc.evaluate_and_dispatch(
        [event], [{"id": 1, "member_id": 1}], now=NOW)
    assert result["mode"] == "shadow" and sent == []  # 只记录不发升级
    assert result["recorded"]
    async with factory() as s:
        rows = (await s.scalars(select(AuditLog).where(
            AuditLog.action == "care.shadow_judgement"))).all()
    assert len(rows) == 1

    # 打开链但通道未配置：明示不可用，不假装送达，未送达告警
    open_cfg = {"care": {"shadow_validation": False,
                         "auto_escalation_enabled": True,
                         "independent_channel_configured": False}}
    svc2 = CareService(session_factory=factory, channel=None,
                       config=_Config(**open_cfg))
    assert not svc2.channel_status(open_cfg["care"])["available"]
    result = await svc2.evaluate_and_dispatch(
        [event], [{"id": 1, "member_id": 1}, {"id": 2, "member_id": 2}],
        now=NOW)
    state = result["states"][0]
    assert state["status"] == "delivery_failed"
    assert "未配置" in state["undelivered_reason"]
    assert result["delivered"] == 0
    async with factory() as s:
        alerts = (await s.scalars(select(AuditLog).where(
            AuditLog.action == "care.undelivered_alert"))).all()
    assert alerts
    # UnconfiguredChannel 同样明示
    raw = await UnconfiguredChannel().send(
        {"id": 1}, title="t", message="m", event_id="e", kind="k")
    assert raw["delivered"] is False and raw["unavailable"]


# ---------- M5 生命周期：送达/ack/升级/解除/重启续 ----------

async def test_care_lifecycle_escalation_ack_resolve_restart(factory):
    deliveries = []

    async def sender(contact, **kw):
        deliveries.append((contact["id"], kw["title"]))
        return {"sent": True, "delivered": True}

    open_cfg = {"care": {"shadow_validation": False,
                         "auto_escalation_enabled": True,
                         "independent_channel_configured": True,
                         "ack_timeout_minutes": 15,
                         "escalation_interval_minutes": 15}}
    config = _Config(**open_cfg)
    contacts = [{"id": 1, "member_id": 1}, {"id": 2, "member_id": 2},
                {"id": 3, "member_id": 3}]
    svc = CareService(session_factory=factory,
                      channel=CallableChannel(sender), config=config)
    state = await svc.start_event(
        {"kind": "elder_inactive", "level": 1, "message": "老人无活动"},
        contacts, now=NOW)
    assert state["status"] == "delivered"  # 触发->发送->送达
    assert state["attempts"][0]["delivered"] is True  # 送达结果回写
    assert deliveries == [(1, "看护提醒")]

    # 杀进程模拟：新实例从审计恢复升级计时，超时按顺序升级到联系人 2
    svc_restarted = CareService(session_factory=factory,
                                channel=CallableChannel(sender), config=config)
    ticked = await svc_restarted.tick(
        now=NOW + timedelta(minutes=16),
        contacts_by_id={c["id"]: c for c in contacts})
    assert ticked and ticked[0]["escalated"]
    assert ticked[0]["contact_index"] == 1 and ticked[0]["level"] == 2
    assert deliveries[-1][0] == 2

    # ack 后停升级
    acked = await svc_restarted.ack(state["event_id"], 2,
                                    now=NOW + timedelta(minutes=20))
    assert acked["status"] == "acknowledged" and acked["ack_by"] == 2
    assert await svc_restarted.tick(now=NOW + timedelta(hours=2)) == []

    # 恢复解除 + 解除通知
    resolved = await svc_restarted.resolve(
        state["event_id"], now=NOW + timedelta(hours=3), contacts=contacts)
    assert resolved["status"] == "resolved"
    assert resolved["resolution_notice"]["delivered"] is True
    assert any(title == "看护解除" for _, title in deliveries)


async def test_care_delivery_failure_escalates_then_exhausts(factory):
    async def failing(contact, **kw):
        return {"sent": False, "delivered": False, "reason": "通道失败"}

    config = _Config(care={"shadow_validation": False,
                           "auto_escalation_enabled": True,
                           "independent_channel_configured": True})
    svc = CareService(session_factory=factory,
                      channel=CallableChannel(failing), config=config)
    contacts = [{"id": 1, "member_id": 1}, {"id": 2, "member_id": 2}]
    state = await svc.start_event(
        {"kind": "child_not_home", "message": "未到家"}, contacts, now=NOW)
    assert state["status"] == "delivery_failed"
    ticked = await svc.tick(now=NOW + timedelta(minutes=1),
                            contacts_by_id={c["id"]: c for c in contacts})
    assert ticked[0]["escalated"] and ticked[0]["contact_index"] == 1
    ticked = await svc.tick(now=NOW + timedelta(minutes=2),
                            contacts_by_id={c["id"]: c for c in contacts})
    assert ticked[0]["status"] == "undelivered" and ticked[0]["exhausted"]


# ---------- 故障注入：断连对账 / executing 恢复 / 通知全失败 ----------

async def test_fault_injection_disconnect_reconcile(factory):
    notified = []

    async def notify(entity_id, kind):
        notified.append((entity_id, kind))
        return True

    async with factory() as s:
        result = await reconcile_on_reconnect(s, [
            {"entity_id": "binary_sensor.gas", "state": "on",
             "attributes": {"device_class": "gas"}},
            {"entity_id": "binary_sensor.water", "state": "on",
             "attributes": {"device_class": "moisture"}},
            {"entity_id": "light.living", "state": "on", "attributes": {}},
        ], notify=notify)
    assert result["renotified"] == 2 and len(notified) == 2
    # 断连期间舒适场景信号缺失不动作
    cfg = {"co2_entity_id": "sensor.co2", "fresh_air_entity_id": "fan.fresh"}
    card = build_comfort_card("air_quality", NOW, _ctx("air_quality", cfg, {}))
    assert not card["triggered"]
    clear_emergencies()


async def test_fault_injection_executing_recovery_no_resend(factory):
    async with factory() as s:
        reached = Proposal(
            dedupe_key="a", entity_id="fan.fresh", source="air_quality",
            status="executing",
            actions_json=json.dumps([{
                "domain": "fan", "service": "turn_on",
                "entity_id": "fan.fresh", "data": {},
                "target_state": "on"}]),
            expire_at=NOW)
        unreached = Proposal(
            dedupe_key="b", entity_id="light.living", source="movie",
            status="executing",
            actions_json=json.dumps([{
                "domain": "light", "service": "turn_off",
                "entity_id": "light.living", "data": {},
                "target_state": "off"}]),
            expire_at=NOW)
        s.add_all([reached, unreached])
        await s.commit()
        ids = (reached.id, unreached.id)
    adapter = _Adapter({"fan.fresh": _st("on"),
                        "light.living": _st("on", brightness=200)})
    summary = await recover_executing_proposals(factory, adapter, now=NOW)
    assert summary == {"scanned": 2, "executed": 1, "failed": 1,
                       "ids": list(ids)}
    assert adapter.calls == []  # 回读判定，绝不重发
    async with factory() as s:
        rows = {p.id: p for p in (await s.scalars(select(Proposal))).all()}
    assert rows[ids[0]].status == "executed"
    assert rows[ids[1]].status == "failed"
    assert json.loads(rows[ids[0]].execution_result)["resent"] is False


async def test_fault_injection_notifications_all_failed_stops_default(factory):
    async with factory() as s:
        proposal = Proposal(
            dedupe_key="c", entity_id="fan.fresh", source="air_quality",
            grade="L2a", timeout_default="execute", status="pending",
            notify_delivered=False, actions_json="[]",
            created_at=NOW - timedelta(minutes=20),
            expire_at=NOW - timedelta(minutes=1))
        s.add(proposal)
        await s.commit()
        pid = proposal.id
        # 即使超时执行打开，通知全失败也停默认执行
        result = await process_expired_proposals(
            s, now=NOW, timeout_execute_enabled=True,
            notifications_all_failed=True)
        row = await s.get(Proposal, pid)
    assert result["cancelled"] == 1 and result["auto_approved"] == 0
    assert row.status == "cancelled"
