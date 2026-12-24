"""V1.8 接线层三期：上下文组装、看护快照、预算处置、scope 仲裁。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.wiring import build_care_snapshots, build_trigger_context, run_wiring_cycle
from app.db.base import Base
from app.db.models import AuditLog, Member, MemberPreference, ReasoningTrace, Space
from app.memory.service import resolve_preference
from app.services.cost import apply_budget_guard, slow_path_settings_hook


class FakeConfig:
    def __init__(self, settings=None, fallback=None):
        self._settings = settings or {}
        self._fallback = fallback or {}

    def global_settings(self):
        return self._settings

    def llm_settings(self, which="primary"):
        return self._fallback if which == "fallback" else {"model_name": "main"}


@pytest.fixture()
async def factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, expire_on_commit=False)
    yield f
    await engine.dispose()


async def _seed(factory):
    async with factory() as s:
        dad = Member(username="dad", password_hash="x", relation="father", role="admin")
        kid = Member(username="kid", password_hash="x", relation="son", age_group="child")
        gran = Member(username="gran", password_hash="x", relation="mother", age_group="elderly")
        s.add_all([dad, kid, gran])
        await s.flush()
        living = Space(name="客厅", entity_prefix="living", primary_member_id=dad.id)
        kid_room = Space(name="儿童房", room_type="child", entity_prefix="kidroom",
                         primary_member_id=kid.id)
        gran_room = Space(name="老人房", room_type="elderly", entity_prefix="granroom",
                          primary_member_id=gran.id)
        s.add_all([living, kid_room, gran_room])
        await s.flush()
        kid.home_room_id, gran.home_room_id = kid_room.id, gran_room.id
        await s.commit()
        return dad, kid, gran, living, kid_room, gran_room


def _motion(entity, state, changed):
    return {"entity_id": entity, "state": state,
            "attributes": {"device_class": "motion"},
            "last_changed": changed.astimezone().isoformat()}


async def test_trigger_context_presence_and_vacancy(factory):
    dad, kid, gran, living, *_ = await _seed(factory)
    now = datetime(2026, 12, 24, 20, 0)  # 周四晚
    states = {
        "person.dad": {"entity_id": "person.dad", "state": "home", "attributes": {}},
        "person.kid": {"entity_id": "person.kid", "state": "not_home", "attributes": {}},
        "binary_sensor.living_motion": _motion(
            "binary_sensor.living_motion", "off", now - timedelta(minutes=45)),
        "sensor.living_temp": {"entity_id": "sensor.living_temp", "state": "24",
                               "attributes": {}},
    }
    config = FakeConfig({"presence_map": {"person.dad": dad.id, "person.kid": kid.id}})
    async with factory() as s:
        ctx = await build_trigger_context(
            s, states, config, now=now, prev_presence={dad.id: False, kid.id: False})
    assert ctx["arrived_member_ids"] == [dad.id]
    assert ctx["any_home"] and not ctx["all_away"]
    assert ctx["spaces"][living.id]["vacant_minutes"] == 45
    assert ctx["sensors"][living.id]["sensor.living_temp"] == "24"
    # 无在场信号保守：不误判离家
    async with factory() as s:
        ctx2 = await build_trigger_context(s, {}, FakeConfig(), now=now)
    assert ctx2["any_home"] is True and ctx2["all_away"] is False


async def test_care_snapshots_and_audiences(factory):
    dad, kid, gran, *_ = await _seed(factory)
    now = datetime(2026, 12, 24, 18, 20)
    states = {
        "person.kid": {"entity_id": "person.kid", "state": "not_home", "attributes": {}},
        "binary_sensor.granroom_motion": _motion(
            "binary_sensor.granroom_motion", "off", now - timedelta(hours=6)),
    }
    config = FakeConfig({"presence_map": {"person.kid": kid.id}})
    async with factory() as s:
        child, elder, audiences = await build_care_snapshots(s, states, config, now=now)
    assert child["arrived"] is False
    assert elder["last_activity_at"] == now - timedelta(hours=6)
    assert elder["last_space"] == "老人房" and elder["away"] is False
    assert [m.id for m in audiences["parents"]] == [dad.id]
    assert audiences["elder_voice"][0].id == gran.id


async def test_wiring_cycle_dispatches_and_dedupes(factory):
    dad, kid, gran, *_ = await _seed(factory)
    now = datetime(2026, 12, 24, 18, 20)  # 超放学窗 20 分钟 -> level1
    states = {"person.kid": {"entity_id": "person.kid", "state": "not_home", "attributes": {}}}

    class Cache:
        async def snapshot(self):
            return states

    class Adapter:
        cache = Cache()

    sent = []

    class Notifier:
        async def notify_alert(self, member, *, entity_id, suggestion, risk_level="high"):
            sent.append((member.id, suggestion))
            return True

    # D3 默认：影子验证只记录判定，不发升级（旧直发行为已按 V2.0 15 D3 变更）
    shadow_config = FakeConfig({"presence_map": {"person.kid": kid.id},
                                "care": {"elder": {"enabled": False}}})
    r0 = await run_wiring_cycle(factory, Adapter(), shadow_config,
                                notifier=Notifier(), now=now)
    assert r0["reminders_sent"] == 0 and sent == []
    assert r0["care"]["mode"] == "shadow"
    # 显式关影子+开自动升级+声明独立通道后，经独立通道（不经 HA）送达
    config = FakeConfig({"presence_map": {"person.kid": kid.id},
                         "care": {"elder": {"enabled": False},
                                  "shadow_validation": False,
                                  "auto_escalation_enabled": True,
                                  "independent_channel_configured": True}})
    r1 = await run_wiring_cycle(factory, Adapter(), config,
                                independent_channel=Notifier(), now=now)
    r2 = await run_wiring_cycle(factory, Adapter(), config,
                                independent_channel=Notifier(),
                                now=now + timedelta(minutes=5))
    assert r1["reminders_sent"] == 1 and sent[0][0] == dad.id
    assert r2["reminders_sent"] == 0  # 活跃事件不重复发送


async def test_budget_guard_transitions_and_fallback_hook(factory):
    async with factory() as s:
        s.add(ReasoningTrace(trace_id="t1", kind="chat", provider="p", model="m",
                             input_tokens=900, output_tokens=200))
        await s.commit()
    config = FakeConfig({"daily_token_budget": 1000}, fallback={"model_name": "small"})
    # check_budget 读 DB global 配置；此处直接种配置行
    from app.db.models import SystemConfig
    async with factory() as s:
        s.add(SystemConfig(key="global", value='{"daily_token_budget": 1000}'))
        await s.commit()
    async with factory() as s:
        state = await apply_budget_guard(s, config)
        again = await apply_budget_guard(s, config)
    assert state["exceeded"] and state["throttled"] and state["transition"] == "budget.exceeded"
    assert state["slow_path_model"] == "small"
    assert again["transition"] is None  # 不重复告警
    assert slow_path_settings_hook(config, state)["model_name"] == "small"
    assert slow_path_settings_hook(FakeConfig(), state) is None  # 无备用只告警不切换
    async with factory() as s:  # 预算调高 -> 恢复解除
        row = await s.get(SystemConfig, "global")
        row.value = '{"daily_token_budget": 99999}'
        await s.commit()
        recovered = await apply_budget_guard(s, config)
        actions = (await s.scalars(select(AuditLog.action))).all()
    assert recovered["transition"] == "budget.recovered" and not recovered["throttled"]
    assert actions.count("budget.exceeded") == 1 and "budget.recovered" in actions


async def test_resolve_preference_arbitration(factory):
    dad, kid, gran, living, *_ = await _seed(factory)
    async with factory() as s:
        s.add_all([
            MemberPreference(member_id=dad.id, key="home.routine.bedtime", value="23:00",
                             scope="home", source="rule"),
            MemberPreference(member_id=dad.id, key="routine.bedtime", value="22:00",
                             scope="member", source="rule"),
            MemberPreference(member_id=dad.id, key=f"space.{living.id}.evening.routine.bedtime",
                             value="21:30", scope="space", source="rule"),
        ])
        await s.commit()
        r = await resolve_preference(s, member_id=dad.id, space_id=living.id,
                                     key="routine.bedtime", default="22:30")
        assert (r["value"], r["source_layer"]) == ("22:00", "member")  # 个人 > 空间 > 家庭
        s.add(MemberPreference(member_id=dad.id, key="routine.wake_time", value="06:30",
                               scope="member", source="manual"))
        await s.commit()
        r2 = await resolve_preference(s, member_id=dad.id, space_id=living.id,
                                      key="routine.wake_time", default="07:00")
        assert (r2["value"], r2["source_layer"]) == ("06:30", "manual")
        r3 = await resolve_preference(s, member_id=None, space_id=living.id,
                                      key="routine.bedtime", default="22:30")
        assert r3["source_layer"] == "space"  # 无个人时空间胜家庭
        r4 = await resolve_preference(s, member_id=dad.id, space_id=None,
                                      key="no.such", default="d")
        assert (r4["value"], r4["source_layer"]) == ("d", "default")
