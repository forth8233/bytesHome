"""V2.0 最后一段：接线遗留 + D2/D4/D5 配置落地（D1/D3 已落地核对）。

覆盖：睡前信号组装/周期、周报定时、回放集 API、手动改回检测、
慢路径备用模型、统计页 API、D2 白名单可逆、D4 单户、D5 在线默认关、
8.3 抑制标记。约束：M0 开关默认关、影子默认开、快路径行为不变。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.bedtime import BedtimeService, build_bedtime_snapshot
from app.agent.proposals import is_reversible_action, process_expired_proposals
from app.agent.scene_card import evaluate_l1_eligibility
from app.agent.wiring import run_wiring_cycle
from app.db.base import Base
from app.db.models import (
    AuditLog, Member, MemberPreference, Proposal, ReasoningTrace, Space,
    SystemConfig, utcnow,
)
from app.events.manual_revert import detect_manual_revert, is_reverse_action
from app.memory.learning import list_replay_cases, run_weekly_digest_if_due
from app.memory.service import (
    MemoryService, delete_habit, get_space_profile, record_space_observation,
    release_suppression,
)
from app.services.config_service import DEFAULT_GLOBAL, DEFAULT_LLM
from app.services.cost import resolve_slow_path_settings

MONDAY_9AM = datetime(2026, 12, 21, 9, 5)  # 周一
BEDTIME_NOW = datetime(2026, 12, 24, 22, 40)


@pytest.fixture()
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, expire_on_commit=False)
    yield f
    await engine.dispose()


class _Config:
    def __init__(self, global_over=None, fallback=None):
        self._global = global_over or {}
        self._fallback = fallback or {}

    def global_settings(self):
        merged = dict(DEFAULT_GLOBAL)
        for key, value in self._global.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
        return merged

    def llm_settings(self, which="primary"):
        if which == "fallback":
            return dict(self._fallback)
        return dict(DEFAULT_LLM)


async def _member(factory, role="admin"):
    async with factory() as s:
        m = Member(username=f"u{role}", display_name="爸爸",
                   password_hash="x", role=role)
        s.add(m)
        await s.commit()
        await s.refresh(m)
        return m


def _state(state, *, minutes_ago=10, attrs=None, now=BEDTIME_NOW):
    changed = (now - timedelta(minutes=minutes_ago)).astimezone(
        timezone.utc).isoformat()
    return {"state": state, "attributes": attrs or {},
            "last_changed": changed, "last_updated": changed}


def _bedtime_states():
    return {
        "light.living_room": _state("on", attrs={"friendly_name": "客厅灯"}),
        "light.master_bedroom": _state(
            "off", minutes_ago=6, attrs={"friendly_name": "主卧灯"}),
        "media_player.tv": _state("paused", attrs={"friendly_name": "电视"}),
        "cover.living_room": _state(
            "open", attrs={"friendly_name": "客厅窗帘",
                           "current_position": 80}),
        "climate.master_bedroom": _state(
            "cool", attrs={"friendly_name": "卧室空调", "temperature": 26}),
        "binary_sensor.balcony_window": _state(
            "on", attrs={"friendly_name": "阳台窗", "device_class": "window"}),
        "binary_sensor.living_room_occupancy": _state(
            "off", attrs={"device_class": "occupancy"}),
    }


# ---------- 默认值约束：M0 关 / 影子开 / D4 单户 / D5 在线关 ----------

def test_defaults_m0_shadow_d4_d5():
    assert DEFAULT_GLOBAL["m0"]["l1_enabled"] is False
    assert DEFAULT_GLOBAL["m0"]["timeout_execute_enabled"] is False
    assert DEFAULT_GLOBAL["m0"]["timeout_execute_scenes"] == [
        "homecoming", "wake_up"]
    assert DEFAULT_GLOBAL["bedtime"]["shadow_mode"] is True
    assert DEFAULT_GLOBAL["weekly_digest"]["enabled"] is False
    assert DEFAULT_GLOBAL["weekly_digest"]["shadow_mode"] is True
    assert DEFAULT_GLOBAL["household"] == {"mode": "single",
                                           "multi_tenant": False}
    assert DEFAULT_GLOBAL["llm_online"]["enabled"] is False
    assert DEFAULT_LLM["provider"] == "ollama"  # 本地模型
    assert DEFAULT_LLM["model_name"] == ""  # 默认未配置/关
    # D1/D3 已落地核对
    assert DEFAULT_GLOBAL["night_light"]["d1_authorized"] is False
    assert DEFAULT_GLOBAL["care"]["shadow_validation"] is True
    assert DEFAULT_GLOBAL["care"]["auto_escalation_enabled"] is False


# ---------- 1. 睡前信号快照组装与周期调度 ----------

def test_bedtime_snapshot_assembly():
    ctx = build_bedtime_snapshot(_bedtime_states(), BEDTIME_NOW,
                                 settings=DEFAULT_GLOBAL["bedtime"])
    assert ctx["sleep_signal_minutes"] == pytest.approx(6, abs=1)
    assert ctx["public_occupied"] is False
    assert ctx["media_playing"] is False
    kinds = {e["entity_id"]: (e["kind"], e["area"]) for e in ctx["entities"]}
    assert kinds["light.living_room"] == ("light", "public")
    assert kinds["light.master_bedroom"] == ("light", "bedroom")
    assert kinds["media_player.tv"] == ("media", "public")
    assert kinds["binary_sensor.balcony_window"] == ("window", "public")
    # 无占用传感器 -> None 明示无法确认；无睡前动作 -> None 不触发
    states = _bedtime_states()
    del states["binary_sensor.living_room_occupancy"]
    states["light.master_bedroom"] = _state("on", attrs={"brightness": 255})
    states["media_player.tv"] = _state("playing")
    ctx2 = build_bedtime_snapshot(states, BEDTIME_NOW, settings={})
    assert ctx2["public_occupied"] is None
    assert ctx2["sleep_signal_minutes"] is None
    assert ctx2["media_playing"] is True


async def test_bedtime_periodic_shadow_via_wiring(factory):
    await _member(factory)

    class _Cache:
        async def snapshot(self):
            return _bedtime_states()

    class _Adapter:
        cache = _Cache()
        calls = []

        async def call_service(self, *args):
            self.calls.append(args)

    adapter = _Adapter()
    result = await run_wiring_cycle(factory, adapter, _Config(),
                                    now=BEDTIME_NOW)
    assert result["bedtime"]["mode"] == "shadow"  # 影子默认开不变
    assert result["bedtime"]["triggered"] is True
    assert adapter.calls == []
    async with factory() as s:
        assert (await s.execute(select(Proposal))).scalars().all() == []
        audits = (await s.execute(select(AuditLog).where(
            AuditLog.action == "bedtime.shadow_plan"))).scalars().all()
        assert len(audits) == 1
    # 同晚再跑一周期：已触发不重复记录
    again = await run_wiring_cycle(factory, adapter, _Config(),
                                   now=BEDTIME_NOW + timedelta(minutes=5))
    assert again["bedtime"]["triggered"] is False


async def test_bedtime_evaluate_from_states_failure_isolated(factory):
    await _member(factory)
    svc = BedtimeService(session_factory=factory, config=_Config())
    result = await svc.evaluate_from_states(BEDTIME_NOW, {})
    assert result["triggered"] is False  # 缺信号不触发、不抛错


# ---------- 2. 周报定时发送 ----------

async def test_weekly_digest_schedule_shadow_and_send(factory):
    await _member(factory)
    # 默认关：到点也不生成
    result = await run_weekly_digest_if_due(factory, _Config(),
                                            now=MONDAY_9AM)
    assert result["status"] == "disabled"
    # 开 + 影子：只生成审计不发送，当周去重
    sent = []

    async def notify(text, digest):
        sent.append(text)
        return True

    shadow_cfg = _Config({"weekly_digest": {"enabled": True,
                                            "shadow_mode": True}})
    result = await run_weekly_digest_if_due(factory, shadow_cfg,
                                            now=MONDAY_9AM, notify=notify)
    assert result["status"] == "shadow" and sent == []
    again = await run_weekly_digest_if_due(factory, shadow_cfg,
                                           now=MONDAY_9AM, notify=notify)
    assert again["status"] == "already_done"
    # 未到点（周二）不发
    tuesday = MONDAY_9AM + timedelta(days=1)
    assert (await run_weekly_digest_if_due(
        factory, shadow_cfg, now=tuesday))["status"] == "not_due"


async def test_weekly_digest_send_and_failure_not_blocking(factory):
    await _member(factory)
    cfg = _Config({"weekly_digest": {"enabled": True, "shadow_mode": False}})

    async def boom(text, digest):
        raise RuntimeError("channel down")

    failed = await run_weekly_digest_if_due(factory, cfg, now=MONDAY_9AM,
                                            notify=boom)
    assert failed["status"] == "error"  # 失败不抛给调度

    sent = []

    async def notify(text, digest):
        sent.append(text)
        return True

    result = await run_weekly_digest_if_due(factory, cfg, now=MONDAY_9AM,
                                            notify=notify)
    assert result["status"] == "sent" and result["delivered"] is True
    assert len(sent) == 1 and "习惯" in sent[0]


# ---------- 4. 手动改回隐式反馈检测 ----------

async def _executed_proposal(factory, member_id, *, minutes_ago=5,
                             source="homecoming", entity="light.entry",
                             service="turn_on", grade="L1"):
    now = utcnow()
    async with factory() as s:
        p = Proposal(
            dedupe_key=f"k{entity}{service}{minutes_ago}", grade=grade,
            timeout_default="execute", status="executed", source=source,
            entity_id=entity, member_id=member_id,
            actions_json=json.dumps([{
                "domain": entity.split(".")[0], "service": service,
                "entity_id": entity, "data": {},
                "reverse": {"domain": entity.split(".")[0],
                            "service": "turn_off", "entity_id": entity,
                            "data": {}}}]),
            execution_result=json.dumps({"completed": [
                {"entity_id": entity, "item_id": entity}]}),
            executed_at=now - timedelta(minutes=minutes_ago),
            expire_at=now, created_at=now - timedelta(minutes=20))
        s.add(p)
        await s.commit()
        await s.refresh(p)
        return p


async def test_manual_revert_detection_and_feeds(factory):
    member = await _member(factory)
    proposal = await _executed_proposal(factory, member.id)
    now = utcnow()
    async with factory() as s:
        hit = await detect_manual_revert(
            s, entity_id="light.entry", origin="human_physical",
            old_state="on", new_state="off", occurred_at=now)
        assert hit and hit["scene_key"] == "homecoming"
        assert hit["proposal_id"] == proposal.id
        # 同提案同实体重复拨弄不重复计
        again = await detect_manual_revert(
            s, entity_id="light.entry", origin="human_ui",
            old_state="on", new_state="off", occurred_at=now)
        assert again is None
        # 喂回放集 + L1 撤销率
        cases = await list_replay_cases(s)
        assert any(c["outcome"] == "manual_revert"
                   and c["proposal_id"] == proposal.id for c in cases)
        eligibility = await evaluate_l1_eligibility(s, "homecoming")
        assert eligibility["manual_reverted"] == 1


async def test_manual_revert_no_false_positives(factory):
    member = await _member(factory)
    await _executed_proposal(factory, member.id)
    now = utcnow()
    async with factory() as s:
        # agent 自己动作不算
        assert await detect_manual_revert(
            s, entity_id="light.entry", origin="agent",
            old_state="on", new_state="off", occurred_at=now) is None
        # 同方向（本来就关着再关）不算
        assert await detect_manual_revert(
            s, entity_id="light.entry", origin="human_ui",
            old_state="off", new_state="off", occurred_at=now) is None
        # 不同实体不算
        assert await detect_manual_revert(
            s, entity_id="light.other", origin="human_ui",
            old_state="on", new_state="off", occurred_at=now) is None
        # 超 10 分钟窗口不算
        assert await detect_manual_revert(
            s, entity_id="light.entry", origin="human_ui",
            old_state="on", new_state="off",
            occurred_at=now + timedelta(minutes=11)) is None
    assert is_reverse_action(
        {"domain": "climate", "service": "set_temperature",
         "entity_id": "climate.x", "data": {"temperature": 26}},
        old_state="cool", new_state="cool",
        attributes={"temperature": 22}) is True
    assert is_reverse_action(
        {"domain": "climate", "service": "set_temperature",
         "entity_id": "climate.x", "data": {"temperature": 26}},
        old_state="cool", new_state="cool",
        attributes={"temperature": 26}) is False


# ---------- 5. 慢路径备用模型调用点 ----------

async def test_slow_path_fallback_only_when_over_budget(factory):
    async with factory() as s:
        s.add(SystemConfig(key="global", value=json.dumps(
            {"daily_token_budget": 100})))
        s.add(ReasoningTrace(trace_id="t1", kind="chat", provider="ollama",
                             model="m", input_tokens=80,
                             output_tokens=40))
        await s.commit()
    fallback = {"provider": "ollama", "model_name": "small"}
    async with factory() as s:
        chosen = await resolve_slow_path_settings(
            s, _Config(fallback=fallback))
        assert chosen["model_name"] == "small"  # 超限+配 fallback 才切
        # 无 fallback 配置行为不变（None 保持 primary）
        assert await resolve_slow_path_settings(s, _Config()) is None
    # 未超限不切
    async with factory() as s:
        row = await s.get(SystemConfig, "global")
        row.value = json.dumps({"daily_token_budget": 100000})
        await s.commit()
        assert await resolve_slow_path_settings(
            s, _Config(fallback=fallback)) is None


async def test_llm_client_settings_no_double_fallback(factory):
    from pydantic import BaseModel

    from app.llm.client import LLMClient, LLMResult

    class _Out(BaseModel):
        ok: bool = True

    config = _Config(fallback={"provider": "ollama", "model_name": "small"})
    config.llm_settings = lambda which="primary": (
        {"provider": "ollama", "model_name": "small"}
        if which == "fallback"
        else {"provider": "ollama", "model_name": "big"})
    client = LLMClient(config)
    calls = []

    async def fake_structured(messages, model_cls, *, settings=None, **kw):
        calls.append(settings["model_name"])
        return LLMResult(ok=False, parsed_ok=False, error="boom",
                         model=settings["model_name"])

    client.structured = fake_structured
    result = await client.structured_with_fallback(
        [], _Out, settings={"provider": "ollama", "model_name": "small"})
    assert calls == ["small"]  # 已是备用模型，不再重复 fallback
    assert result.attempts == 1
    calls.clear()
    await client.structured_with_fallback([], _Out)  # 无 settings 旧行为
    assert calls == ["big", "small"]


# ---------- 7. D2 白名单 + 可逆校验 ----------

def test_is_reversible_action():
    assert is_reversible_action(
        {"domain": "light", "service": "turn_on", "entity_id": "light.x"})
    assert not is_reversible_action(
        {"domain": "light", "service": "turn_off", "entity_id": "light.x"})
    assert not is_reversible_action(
        {"domain": "lock", "service": "unlock", "entity_id": "lock.x",
         "reverse": {"domain": "lock", "service": "lock"}})
    assert not is_reversible_action(
        {"domain": "climate", "service": "set_temperature",
         "entity_id": "climate.x", "data": {"temperature": 26}})
    assert is_reversible_action(
        {"domain": "climate", "service": "set_temperature",
         "entity_id": "climate.x", "data": {"temperature": 26},
         "reverse": {"domain": "climate", "service": "set_temperature",
                     "entity_id": "climate.x", "data": {"temperature": 24}}})


async def test_d2_timeout_execute_whitelist_and_reversible(factory):
    member = await _member(factory)
    now = utcnow()

    def pending(key, source, action):
        return Proposal(
            dedupe_key=key, grade="L2a", timeout_default="execute",
            status="pending", source=source, member_id=member.id,
            entity_id=action["entity_id"], notify_delivered=True,
            actions_json=json.dumps([action]),
            expire_at=now - timedelta(minutes=1),
            created_at=now - timedelta(minutes=16))

    rows = [
        pending("ok", "homecoming",
                {"domain": "light", "service": "turn_on",
                 "entity_id": "light.entry", "data": {}}),
        pending("scene", "air_quality",
                {"domain": "fan", "service": "turn_on",
                 "entity_id": "fan.fresh", "data": {}}),
        pending("shutdown", "wake_up",
                {"domain": "light", "service": "turn_off",
                 "entity_id": "light.bedroom", "data": {}}),
        pending("irreversible", "wake_up",
                {"domain": "climate", "service": "set_temperature",
                 "entity_id": "climate.bedroom",
                 "data": {"temperature": 26}}),
    ]
    async with factory() as s:
        s.add_all(rows)
        await s.commit()
        ids = [r.id for r in rows]
        result = await process_expired_proposals(
            s, now, timeout_execute_enabled=True)
        assert result["auto_approved_ids"] == [ids[0]]
        assert set(result["cancelled_ids"]) == set(ids[1:])
        audits = (await s.execute(select(AuditLog))).scalars().all()
        reasons = " ".join(a.detail_json or "" for a in audits)
        assert "d2_scene_not_whitelisted" in reasons
        assert "d2_action_not_reversible" in reasons
    # 白名单清空：首发场景也不超时执行
    async with factory() as s:
        p = pending("ok2", "homecoming",
                    {"domain": "light", "service": "turn_on",
                     "entity_id": "light.entry", "data": {}})
        s.add(p)
        await s.commit()
        result = await process_expired_proposals(
            s, now, timeout_execute_enabled=True, timeout_execute_scenes=[])
        assert result["auto_approved"] == 0
        assert result["cancelled_ids"] == [p.id]


# ---------- 8. 抑制标记 ----------

async def test_suppression_marker_blocks_relearn_and_release(factory):
    member = await _member(factory)
    async with factory() as s:
        space = Space(name="客厅", primary_member_id=member.id,
                      entity_prefix="living_room")
        s.add(space)
        await s.commit()
        await s.refresh(space)
        space_id = space.id
        await record_space_observation(s, space_id, "evening", "light", "on")
        profile = await get_space_profile(s, space_id, "evening")
        assert len(profile) == 1
        habit_id = profile[0]["id"]
        deleted = await delete_habit(s, member, habit_id)
        assert deleted["suppression"]["key"] == \
            f"space.{space_id}.evening.light"
        # 同一行为次日不重学
        result = await record_space_observation(
            s, space_id, "evening", "light", "on")
        assert result["suppressed"] is True
        assert await get_space_profile(s, space_id, "evening") == []
        # 解除后可重学
        await release_suppression(s, member, deleted["suppression"]["id"])
        await record_space_observation(s, space_id, "evening", "light", "on")
        assert len(await get_space_profile(s, space_id, "evening")) == 1


async def test_suppression_preference_manual_readd_clears(factory):
    member = await _member(factory)
    async with factory() as s:
        service = MemoryService(s)
        created = await service.upsert_preference(
            member.id, "climate.sleep_temp", "26", source="llm")
        await delete_habit(s, member, created["id"])
        # 非手动学习写入被抑制
        blocked = await service.upsert_preference(
            member.id, "climate.sleep_temp", "25", source="llm")
        assert blocked["suppressed"] is True
        # 手动重新添加 = 显式解除
        manual = await service.upsert_preference(
            member.id, "climate.sleep_temp", "25", source="manual")
        assert manual["value"] == "25"


# ---------- 3/6. API：回放集、空间画像、家庭事件、分组统计、健康、暂停、解释、认领 ----------

async def test_replay_cases_api_and_export(client, auth_headers):
    assert client.get("/api/memory/replay-cases").status_code == 401
    from app.db.session import SessionFactory

    async with SessionFactory() as s:
        admin = await s.scalar(select(Member).where(Member.role == "admin"))
        s.add(Proposal(
            dedupe_key="v20-replay", grade="L2b", status="rejected",
            source="bedtime_close", entity_id="light.living",
            member_id=admin.id, suggestion="睡前收尾？",
            actions_json="[]", expire_at=utcnow(),
            operated_at=utcnow()))
        await s.commit()
    resp = client.get("/api/memory/replay-cases", headers=auth_headers)
    assert resp.status_code == 200
    assert any(c["scene"] == "bedtime_close" or c["outcome"] == "rejected"
               for c in resp.json()["cases"])
    export = client.get("/api/memory/replay-cases/export",
                        headers=auth_headers)
    assert export.status_code == 200
    assert "attachment" in export.headers["content-disposition"]
    assert json.loads(export.text)["count"] >= 1


def test_space_profiles_and_suppressions_api(client, auth_headers):
    assert client.get("/api/memory/space-profiles").status_code == 401
    resp = client.get("/api/memory/space-profiles", headers=auth_headers)
    assert resp.status_code == 200 and "spaces" in resp.json()
    assert client.get("/api/memory/space-profiles/999999",
                      headers=auth_headers).status_code == 404
    resp = client.get("/api/memory/habit-suppressions",
                      headers=auth_headers)
    assert resp.status_code == 200 and "suppressions" in resp.json()


def test_family_events_crud_api(client, auth_headers):
    assert client.get("/api/family-events").status_code == 401
    created = client.post("/api/family-events", headers=auth_headers, json={
        "title": "妈妈生日", "event_date": "2027-03-08",
        "recurrence": "yearly", "remind_days_before": 3,
        "member_ids": [], "note": ""})
    assert created.status_code == 201, created.text
    event_id = created.json()["id"]
    listed = client.get("/api/family-events", headers=auth_headers).json()
    assert any(e["id"] == event_id for e in listed["events"])
    updated = client.put(f"/api/family-events/{event_id}",
                         headers=auth_headers, json={
                             "title": "妈妈生日（改）",
                             "event_date": "2027-03-08",
                             "recurrence": "yearly",
                             "remind_days_before": 1, "member_ids": []})
    assert updated.status_code == 200
    assert updated.json()["title"].endswith("（改）")
    bad = client.post("/api/family-events", headers=auth_headers, json={
        "title": "x", "event_date": "2027-01-01", "recurrence": "daily"})
    assert bad.status_code == 422
    deleted = client.delete(f"/api/family-events/{event_id}",
                            headers=auth_headers)
    assert deleted.status_code == 200


async def test_grouped_stats_and_health_components(client, auth_headers):
    from app.db.session import SessionFactory

    async with SessionFactory() as s:
        admin = await s.scalar(select(Member).where(Member.role == "admin"))
        s.add_all([
            Proposal(dedupe_key="v20-g1", grade="L2a", status="executed",
                     source="homecoming", decision_source="human",
                     notify_delivered=True, member_id=admin.id,
                     actions_json="[]", expire_at=utcnow()),
            Proposal(dedupe_key="v20-g2", grade="L2a", status="timeout",
                     source="homecoming", notify_delivered=True,
                     member_id=admin.id, actions_json="[]",
                     expire_at=utcnow()),
            AuditLog(action="care.lifecycle", target="v20-care-1",
                     detail_json=json.dumps({"state": {
                         "event_id": "v20-care-1", "status": "delivered",
                         "attempts": [{"delivered": True}]}})),
        ])
        await s.commit()
    assert client.get("/api/stats/grouped").status_code == 401
    resp = client.get("/api/stats/grouped?days=28", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert "L2a" in body["by_grade"] and "homecoming" in body["by_scene"]
    assert body["by_scene"]["homecoming"]["no_response_rate"] is not None
    assert body["safety"]["delivery_rate"] is not None

    assert client.get("/api/health/components").status_code == 401
    health = client.get("/api/health/components", headers=auth_headers)
    assert health.status_code == 200
    body = health.json()
    assert body["household"] == {"mode": "single", "multi_tenant": False}
    assert body["m0"]["l1_enabled"] is False
    assert "online_model_enabled" in body["llm"]
    assert body["database"]["ok"] is True


def test_control_pause_resume_api(client, auth_headers):
    assert client.post("/api/control/pause", json={}).status_code == 401
    try:
        paused = client.post("/api/control/pause", headers=auth_headers,
                             json={"scope": "scene",
                                   "target": "bedtime_close",
                                   "duration_minutes": 120})
        assert paused.status_code == 200
        assert "scene:bedtime_close" in paused.json()["control"]["scopes"]
        current = client.get("/api/control", headers=auth_headers).json()
        assert "scene:bedtime_close" in current["control"]["scopes"]
        bad = client.post("/api/control/pause", headers=auth_headers,
                          json={"scope": "scene"})
        assert bad.status_code == 422
    finally:
        resumed = client.post("/api/control/resume", headers=auth_headers,
                              json={"scope": "scene",
                                    "target": "bedtime_close"})
    assert resumed.status_code == 200
    assert "scene:bedtime_close" not in resumed.json()["control"]["scopes"]


async def test_proposal_explain_and_safety_ack_api(client, auth_headers):
    from app.db.session import SessionFactory

    async with SessionFactory() as s:
        admin = await s.scalar(select(Member).where(Member.role == "admin"))
        proposal = Proposal(
            dedupe_key="v20-explain", grade="L2b", status="pending",
            source="bedtime_close", entity_id="light.living",
            member_id=admin.id, suggestion="准备睡了吗？客厅灯还开着",
            actions_json=json.dumps([{
                "domain": "light", "service": "turn_off",
                "entity_id": "light.living", "item_name": "客厅灯",
                "data": {}}]),
            expire_at=utcnow() + timedelta(minutes=15))
        s.add(proposal)
        s.add(AuditLog(action="care.lifecycle", target="v20-ack-1",
                       detail_json=json.dumps({"state": {
                           "event_id": "v20-ack-1", "kind": "elder_inactive",
                           "status": "delivered", "attempts": [],
                           "ack_by": None, "ack_at": None}})))
        await s.commit()
        await s.refresh(proposal)
        pid, admin_id = proposal.id, admin.id
    resp = client.get(f"/api/proposal/{pid}/explain", headers=auth_headers)
    assert resp.status_code == 200
    assert "客厅灯" in resp.json()["explanation"]
    assert resp.json()["grade"] == "L2b"
    assert client.get("/api/proposal/999999/explain",
                      headers=auth_headers).status_code == 404

    ack = client.post("/api/safety/v20-ack-1/ack", headers=auth_headers)
    assert ack.status_code == 200, ack.text
    assert ack.json()["status"] == "acknowledged"
    assert ack.json()["ack_by"] == admin_id
    assert client.post("/api/safety/no-such-event/ack",
                       headers=auth_headers).status_code == 404


def test_d4_multi_tenant_rejected_and_d5_online_gate(client, auth_headers):
    resp = client.post("/api/config/global", headers=auth_headers, json={
        "household": {"mode": "multi", "multi_tenant": True}})
    assert resp.status_code == 422
    # 在线模型未显式开启被拒（D5），不改变现有配置
    resp = client.post("/api/config/llm", headers=auth_headers, json={
        "provider": "deepseek", "model_name": "deepseek-chat",
        "api_key": "sk-x"})
    assert resp.status_code == 422
    assert "D5" in resp.json()["message"]
