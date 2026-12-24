"""M1 睡前收尾场景验收（V2.0 6.3 场景卡 S1-1~S1-5 + 影子/逐项/回读）。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.bedtime import BedtimeService, build_bedtime_card, shadow_report
from app.agent.proposals import ProposalService
from app.db.base import Base
from app.db.models import AuditLog, Member, Proposal
from app.services.config_service import DEFAULT_GLOBAL

NOW = datetime(2026, 12, 24, 22, 40)


def _entities(**over):
    base = [
        {"entity_id": "light.living", "kind": "light", "name": "客厅灯",
         "area": "public", "state": "on"},
        {"entity_id": "light.study", "kind": "light", "name": "书房灯",
         "area": "public", "state": "off"},
        {"entity_id": "media_player.tv", "kind": "media", "name": "电视",
         "area": "public", "state": "paused"},
        {"entity_id": "cover.living", "kind": "curtain", "name": "客厅窗帘",
         "area": "public", "state": "open", "position": 80},
        {"entity_id": "climate.bedroom", "kind": "climate", "name": "卧室空调",
         "area": "bedroom", "state": "cool", "temperature": 26, "sleep_temperature": 27},
        {"entity_id": "binary_sensor.balcony_window", "kind": "window", "name": "阳台窗",
         "area": "public", "state": "on"},
    ]
    for ent in base:
        ent.update(over.get(ent["entity_id"], {}))
    return base


def _context(**over):
    ctx = {"bedtime": "22:30", "sleep_signal_minutes": 5, "public_occupied": False,
           "media_playing": False, "entities": _entities()}
    ctx.update(over)
    return ctx


class _Config:
    def __init__(self, bedtime=None):
        self._bedtime = bedtime or {}

    def global_settings(self):
        merged = dict(DEFAULT_GLOBAL)
        merged["bedtime"] = {**DEFAULT_GLOBAL["bedtime"], **self._bedtime}
        merged["m0"] = dict(DEFAULT_GLOBAL["m0"])
        return merged


class _Adapter:
    def __init__(self, states=None, fail_entities=()):
        self.states = states or {}
        self.fail = set(fail_entities)
        self.calls = []

    async def call_service(self, domain, service, payload):
        self.calls.append((domain, service, payload))
        if payload.get("entity_id") in self.fail:
            raise RuntimeError("device offline")
        if service == "turn_off":
            self.states[payload["entity_id"]] = "off"
        elif service == "turn_on":
            self.states[payload["entity_id"]] = "on"
        elif service == "set_cover_position":
            self.states[payload["entity_id"]] = "closed" if payload["position"] == 0 else "open"
        return {"ok": True}

    async def get_state(self, entity_id):
        return {"state": self.states.get(entity_id, "off")}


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
        m = Member(username="dad", display_name="爸爸", password_hash="x", role="admin")
        s.add(m)
        await s.commit()
        await s.refresh(m)
        return m


def _service(factory, adapter=None, shadow=True):
    config = _Config({"shadow_mode": shadow})
    proposals = ProposalService(session_factory=factory, config=config,
                                adapter=adapter, guard=_Guard())
    return BedtimeService(session_factory=factory, config=config,
                          proposal_service=proposals, adapter=adapter, guard=_Guard())


# ---------- 触发判定 S1-1/S1-2/S1-5 ----------
def test_card_items_and_phrase():
    card = build_bedtime_card(NOW, _context())
    assert card["triggered"] and card["grade"] == "L2b"
    ids = {i["item_id"] for i in card["items"]}
    assert ids == {"light.living", "media_player.tv", "cover.living", "climate.bedroom"}
    climate = next(i for i in card["items"] if i["kind"] == "climate")
    assert climate["default_checked"] is False  # 未学到默认不勾
    assert card["reminders"][0]["name"] == "阳台窗"
    assert "要收尾吗" in card["phrase"]


def test_s1_1_media_playing_no_proposal():
    card = build_bedtime_card(NOW, _context(media_playing=True))
    assert not card["triggered"] and "影音正在播放" in card["reasons"]


def test_s1_2_all_closed_no_disturb():
    ents = _entities(**{"light.living": {"state": "off"},
                        "media_player.tv": {"state": "off"},
                        "cover.living": {"state": "closed", "position": 0},
                        "climate.bedroom": {"temperature": 27},
                        "binary_sensor.balcony_window": {"state": "off"}})
    card = build_bedtime_card(NOW, _context(entities=ents))
    assert not card["triggered"]


def test_s1_5_window_offline_unknown_not_claimed_closed():
    ents = _entities(**{"binary_sensor.balcony_window": {"available": False,
                                                         "state": "unavailable"}})
    card = build_bedtime_card(NOW, _context(entities=ents))
    assert card["triggered"]
    assert any("无法确认" in u for u in card["unknowns"])
    assert not card["reminders"]


def test_trigger_gates():
    assert not build_bedtime_card(NOW, _context(sleep_signal_minutes=None))["triggered"]
    assert not build_bedtime_card(NOW, _context(sleep_signal_minutes=1))["triggered"]
    assert not build_bedtime_card(datetime(2026, 12, 24, 20, 0), _context())["triggered"]
    assert not build_bedtime_card(NOW, _context(visitor_mode=True))["triggered"]
    assert not build_bedtime_card(NOW, _context(public_occupied=True))["triggered"]
    assert not build_bedtime_card(NOW, _context(ignored_tonight=True))["triggered"]


# ---------- 影子模式：不执行、不提案、吻合度 ----------
async def test_shadow_mode_records_only(factory):
    member = await _member(factory)
    adapter = _Adapter()
    svc = _service(factory, adapter, shadow=True)
    result = await svc.run_check(NOW, _context(), member_id=member.id)
    assert result["mode"] == "shadow" and result["executed"] is False
    assert adapter.calls == []
    async with factory() as s:
        assert (await s.execute(select(Proposal))).scalars().all() == []
        report = await shadow_report(s, manual_actions=[
            {"entity_id": "light.living", "service": "turn_off"},
            {"entity_id": "media_player.tv", "service": "turn_off"},
        ])
    assert report["trigger_count"] == 1 and report["planned_items"] == 4
    assert report["matched_items"] == 2 and report["match_rate"] == 0.5


# ---------- 先问后做 L2b + 逐项确认/反馈/回读 ----------
async def test_ask_mode_proposal_and_item_feedback(factory):
    member = await _member(factory)
    adapter = _Adapter(states={"light.living": "on", "media_player.tv": "paused",
                               "cover.living": "open", "climate.bedroom": "cool"})
    svc = _service(factory, adapter, shadow=False)
    result = await svc.run_check(NOW, _context(), member_id=member.id)
    assert result["mode"] == "ask" and result["proposal_id"]
    async with factory() as s:
        proposal = await s.get(Proposal, result["proposal_id"])
        assert proposal.grade == "L2b" and proposal.timeout_default == "skip"
        assert proposal.status == "pending"  # S1-3：未回应不执行
    assert adapter.calls == []

    # 取消勾选空调，其余确认
    confirmed = await svc.confirm_card(
        result["proposal_id"], member,
        selected_item_ids=["light.living", "media_player.tv", "cover.living"],
        refreshed=True)
    assert {c["item_id"] for c in confirmed["completed"]} == {
        "light.living", "media_player.tv", "cover.living"}
    assert confirmed["skipped"][0]["item_id"] == "climate.bedroom"
    assert not confirmed["failed"]
    async with factory() as s:
        feedback = (await s.execute(select(AuditLog).where(
            AuditLog.action == "bedtime.item_feedback"))).scalars().all()
        outcomes = {row.target: row.detail_json for row in feedback}
        assert "rejected" in outcomes["climate.bedroom"]
        assert "approved" in outcomes["light.living"]

    # 逐项撤销客厅灯
    undone = await svc.undo_item(result["proposal_id"], "light.living", member)
    assert undone["undone"] and adapter.states["light.living"] == "on"
    with pytest.raises(ValueError):
        await svc.undo_item(result["proposal_id"], "light.living", member)


async def test_readback_failure_reported_not_fake_success(factory):
    member = await _member(factory)
    # 电视 call 成功但回读仍 on（设备没真关）→ 列未完成
    adapter = _Adapter(states={"light.living": "on", "media_player.tv": "on",
                               "cover.living": "open"})
    orig = adapter.call_service

    async def call(domain, service, payload):
        if payload.get("entity_id") == "media_player.tv":
            adapter.calls.append((domain, service, payload))
            return {"ok": True}  # 不改状态，模拟执行无效
        return await orig(domain, service, payload)

    adapter.call_service = call
    svc = _service(factory, adapter, shadow=False)
    result = await svc.run_check(NOW, _context(), member_id=member.id)
    confirmed = await svc.confirm_card(
        result["proposal_id"], member,
        selected_item_ids=["light.living", "media_player.tv"],
        refreshed=True)
    assert [c["item_id"] for c in confirmed["completed"]] == ["light.living"]
    assert confirmed["failed"][0]["item_id"] == "media_player.tv"
    assert "回读" in confirmed["failed"][0]["reason"]
    assert confirmed["partial"] is True


async def test_s1_4_manual_operation_skips_item(factory):
    member = await _member(factory)
    adapter = _Adapter(states={"light.living": "on", "media_player.tv": "paused"})
    svc = _service(factory, adapter, shadow=False)
    result = await svc.run_check(NOW, _context(), member_id=member.id)
    confirmed = await svc.confirm_card(
        result["proposal_id"], member,
        selected_item_ids=["light.living", "media_player.tv"],
        manually_operated={"light.living"},
        refreshed=True)
    manual = [s for s in confirmed["skipped"] if "手动操作" in s["reason"]]
    assert [s["item_id"] for s in manual] == ["light.living"]
    assert adapter.states["light.living"] == "on"  # 家人开的灯保持开


async def test_stale_card_needs_refresh(factory):
    member = await _member(factory)
    svc = _service(factory, _Adapter(), shadow=False)
    result = await svc.run_check(NOW, _context(), member_id=member.id)
    # 提案 created_at 是真实当前时间，用其后 31 分钟确认
    async with factory() as s:
        proposal = await s.get(Proposal, result["proposal_id"])
        created = proposal.created_at
    confirmed = await svc.confirm_card(
        result["proposal_id"], member, selected_item_ids=["light.living"],
        now=created + timedelta(minutes=31))
    assert confirmed["needs_refresh"] is True
