"""快路径三项扩展回归：组合指令（多设备×多意图）、聚合查询、房间推断。

复用 test_fastpath_intercept 脚手架，在本文件内自建 env 变体（卧室空调、
人体感应、person 实体、presence_map、语音终端），不改既有 ALIASES/make_states。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.db.models import Member
from app.db.session import SessionFactory
from app.fastpath.engine import FastPathEngine
from app.fastpath.entities import AliasRecord
from app.fastpath.expand import detect_aggregate, split_clauses
from app.fastpath.rules import SceneRule
from app.fastpath.voice import VoiceLexicon, VoiceParser
from app.fastpath.voice_import import load_seed_entries
from app.fastpath.voice_lexicon import LexiconEntry
from app.safety.guard import ActionGuard
from app.safety.whitelist import WhitelistRules
from tests.test_fastpath_intercept import (
    ALIASES,
    NOW,
    Config,
    FakeAdapter,
    FakeProposals,
    FakeRegistry,
    admin,
    make_states,
)

BEDROOM_AC = AliasRecord(
    "climate.bedroom", "卧室空调", "卧室空调", "bedroom", "climate", True
)


class ExpandConfig(Config):
    def __init__(self, *, fast_path=None, presence_map=None, entity_allow=None):
        self._fast_path = fast_path or {}
        self._presence_map = presence_map
        self._entity_allow = entity_allow

    def global_settings(self) -> dict:
        settings = super().global_settings()
        settings["fast_path"].update(self._fast_path)
        if self._presence_map is not None:
            settings["presence_map"] = self._presence_map
        return settings

    def whitelist(self) -> WhitelistRules:
        base = super().whitelist()
        if self._entity_allow is None:
            return base
        return WhitelistRules(
            entity_allow=tuple(self._entity_allow),
            service_allow=base.service_allow,
            param_rules=base.param_rules,
        )


class ExpandRegistry(FakeRegistry):
    def area_of(self, entity_id):
        extra = {
            "climate.bedroom": "bedroom",
            "binary_sensor.living_occupancy": "living",
            "binary_sensor.bedroom_occupancy": "bedroom",
        }
        return extra.get(entity_id) or super().area_of(entity_id)


def expand_states(*, bedroom_ac="off", occupancy=(), persons=None):
    states = make_states()
    states["climate.living"]["attributes"]["current_temperature"] = 26.5
    states["climate.bedroom"] = {
        "state": bedroom_ac,
        "attributes": {
            "friendly_name": "卧室空调",
            "temperature": 25,
            "current_temperature": 28.0,
            "hvac_modes": ["off", "cool", "heat", "auto"],
        },
        "last_updated": NOW,
    }
    for room in ("living", "bedroom"):
        states[f"binary_sensor.{room}_occupancy"] = {
            "state": "on" if room in occupancy else "off",
            "attributes": {
                "friendly_name": f"{'客厅' if room == 'living' else '卧室'}人体感应",
                "device_class": "occupancy",
            },
            "last_updated": NOW,
        }
    for entity_id, state in (persons or {}).items():
        states[entity_id] = {
            "state": state,
            "attributes": {"friendly_name": entity_id},
            "last_updated": NOW,
        }
    return states


def make_env(
    *,
    config=None,
    aliases=None,
    states=None,
    voice=False,
    registry=None,
):
    config = config or ExpandConfig()
    adapter = FakeAdapter()
    adapter.registry = registry or ExpandRegistry()
    if states is not None:
        adapter.cache.states = states
    engine = FastPathEngine(
        session_factory=SessionFactory,
        config=config,
        adapter=adapter,
        guard=ActionGuard(config, SessionFactory),
        proposals=FakeProposals(),
    )
    engine._aliases = list(aliases if aliases is not None else ALIASES)
    if voice:
        entries = load_seed_entries() + [
            LexiconEntry(
                lexicon="sceneName", term="睡眠模式",
                canonical="睡眠模式", alias="睡眠模式", entry_type=2,
            )
        ]
        engine._voice = VoiceParser(
            VoiceLexicon.from_entries(entries),
            list(engine._aliases),
            adapter.registry,
        )
    return SimpleNamespace(engine=engine, adapter=adapter, config=config)


@pytest.fixture()
def env(client):
    return make_env()


@pytest.fixture()
def env_ac(client):
    """带卧室空调的变体（两台空调、两盏灯分属两房间）。"""
    return make_env(aliases=[*ALIASES, BEDROOM_AC], states=expand_states())


def called_entities(adapter):
    entities = []
    for _domain, _service, data in adapter.calls:
        ids = data.get("entity_id")
        entities.extend(ids if isinstance(ids, list) else [ids])
    return entities


# ---------- 纯文本判定 ----------

def test_split_clauses_keeps_parallel_separator():
    assert split_clauses("打开客厅灯、卧室灯，关窗帘") == [
        "打开客厅灯、卧室灯", "关窗帘",
    ]
    assert split_clauses("关客厅灯然后打开卧室灯") == ["关客厅灯", "打开卧室灯"]
    assert split_clauses("关客厅灯；打开卧室灯") == ["关客厅灯", "打开卧室灯"]


@pytest.mark.parametrize(
    "text,kind,domain",
    [
        ("还有哪些灯开着", "domain", "light"),
        ("哪些灯还开着", "domain", "light"),
        ("开着的灯有哪些", "domain", "light"),
        ("哪些空调在运行", "domain", "climate"),
        ("空调开着的有哪些", "domain", "climate"),
        ("家里现在谁在", "presence", ""),
        ("谁在家", "presence", ""),
        ("家里有人吗", "presence", ""),
    ],
)
def test_detect_aggregate(text, kind, domain):
    query = detect_aggregate(text)
    assert query is not None and query.kind == kind and query.domain == domain


@pytest.mark.parametrize(
    "text", ["把开着的灯关掉", "关客厅灯", "客厅灯开着吗", "谁在客厅", "打开空调"]
)
def test_detect_aggregate_not_control(text):
    assert detect_aggregate(text) is None


# ---------- 组合指令 ----------

async def test_composite_comma_two_clauses(env):
    result = await env.engine.route(admin(), "关客厅灯，把空调调到26度")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_off", {"entity_id": "light.living"}),
        ("climate", "set_temperature", {"temperature": 26.0, "entity_id": "climate.living"}),
    ]
    assert "关客厅灯（开关）" in result.reply
    assert "把空调调到26度（数值调节）" in result.reply


async def test_composite_then_connector(env):
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "关客厅灯然后打开卧室灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_off", {"entity_id": "light.living"}),
        ("light", "turn_on", {"entity_id": "light.bedroom"}),
    ]


async def test_composite_multi_device_clause_plus_cover(env):
    result = await env.engine.route(admin(), "打开卧室灯和空调，窗帘拉上")
    assert result is not None and result.status == "executed", result
    assert set(called_entities(env.adapter)) == {
        "light.bedroom", "climate.living", "cover.living",
    }
    assert ("cover", "close_cover", {"entity_id": "cover.living"}) in env.adapter.calls


async def test_composite_multi_device_multi_intent(env):
    """四类混合：开关 + 数值调节 + 窗帘 + 媒体，按分句顺序执行、逐项汇总。"""
    result = await env.engine.route(
        admin(), "关客厅灯，空调调到26度，窗帘拉上，音量小一点"
    )
    assert result is not None and result.status == "executed", result
    assert [call[1] for call in env.adapter.calls] == [
        "turn_off", "set_temperature", "close_cover", "volume_down",
    ]
    for label in ("（开关）", "（数值调节）", "（媒体）"):
        assert label in result.reply


async def test_composite_scene_rule_plus_device(env):
    env.engine._rules = [
        SceneRule(
            id=1, name="睡眠模式", priority=10,
            phrases=("打开睡眠模式",),
            actions=(
                {"domain": "light", "service": "turn_off",
                 "target": {"type": "domain_all", "domain": "light"}},
            ),
            reply_template="", version=1,
        )
    ]
    result = await env.engine.route(admin(), "打开睡眠模式，关客厅灯")
    assert result is not None and result.status == "executed", result
    # 场景关全屋灯 + 关客厅灯去重后只执行两盏
    assert set(called_entities(env.adapter)) == {"light.living", "light.bedroom"}
    assert len(env.adapter.calls) == 1
    assert "（场景）" in result.reply


async def test_composite_voice_scene_requires_confirm(client):
    env = make_env(voice=True)
    result = await env.engine.route(admin(), "打开睡眠模式，关客厅灯")
    assert result is not None and result.status == "proposal", result
    assert env.adapter.calls == []
    assert {action["entity_id"] for action in result.actions} == {
        "scene.shui_mian", "light.living",
    }


async def test_composite_control_plus_query(client):
    env = make_env(states=expand_states())
    result = await env.engine.route(admin(), "关卧室灯，客厅多少度")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_off", {"entity_id": "light.bedroom"})
    ]
    assert "关卧室灯（开关）" in result.reply
    assert "客厅多少度（查询）" in result.reply
    assert "26.5 度" in result.reply


async def test_composite_query_plus_aggregate_clause(env):
    result = await env.engine.route(admin(), "关卧室灯，哪些灯开着")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_off", {"entity_id": "light.bedroom"})
    ]
    assert "开着的灯共 2 盏" in result.reply
    assert "客厅：客厅灯" in result.reply


async def test_composite_feeling_clause(env):
    result = await env.engine.route(admin(), "太热了，关卧室灯")
    assert result is not None and result.status == "executed", result
    assert "climate.living" in called_entities(env.adapter)
    assert "light.bedroom" in called_entities(env.adapter)
    assert "（感受）" in result.reply


@pytest.mark.parametrize(
    "text",
    [
        "关客厅灯，别关卧室灯",          # 否定分句
        "关客厅灯，解锁大门",            # 安防分句
        "关客厅灯，打开书房灯",          # 解析不全分句
        "关客厅灯，5分钟后关卧室灯",     # 时间分句
        "关卧室灯，书房多少度",          # 查询分句解析不了
        "关客厅灯，空调调到26度，别关窗帘",  # 混合中含否定
        "关客厅灯，家里现在谁在",        # 在场无数据分句
    ],
)
async def test_composite_bad_clause_falls_to_slow_zero_execute(env, text):
    assert await env.engine.route(admin(), text) is None
    assert env.adapter.calls == []


async def test_composite_single_command_with_comma_not_hurt(env):
    result = await env.engine.route(admin(), "客厅灯，关掉")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_off", {"entity_id": "light.living"})
    ]


async def test_composite_dedupe_and_rate_limit_once(client):
    env = make_env(config=ExpandConfig(fast_path={"member_rate_limit_per_minute": 1}))
    result = await env.engine.route(admin(), "关客厅灯，关客厅灯，关卧室灯")
    assert result is not None and result.status == "executed", result
    assert len(env.engine._rate[1]) == 1
    assert set(called_entities(env.adapter)) == {"light.living", "light.bedroom"}


async def test_composite_guard_denied_zero_execute(client):
    env = make_env(config=ExpandConfig(entity_allow=("light.*",)))
    result = await env.engine.route(admin(), "关客厅灯，把空调调到26度")
    assert result is not None and result.status == "denied", result
    assert env.adapter.calls == []


async def test_composite_ambiguous_bare_clause_falls_to_slow(env):
    # 「开灯」多房间无推断信号：组合里不澄清、不群控，整句落慢路径
    assert await env.engine.route(admin(), "开灯，关客厅灯") is None
    assert env.adapter.calls == []


# ---------- 聚合查询 ----------

@pytest.mark.parametrize(
    "text", ["还有哪些灯开着", "哪些灯还开着", "开着的灯有哪些", "哪些灯开着"]
)
async def test_aggregate_lights_grouped_by_room(env, text):
    result = await env.engine.route(admin(), text)
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == []
    assert "开着的灯共 2 盏" in result.reply
    assert "客厅：客厅灯" in result.reply
    assert "卧室：卧室灯" in result.reply


@pytest.mark.parametrize("text", ["哪些空调在运行", "空调开着的有哪些"])
async def test_aggregate_climate_running(env_ac, text):
    result = await env_ac.engine.route(admin(), text)
    assert result is not None and result.status == "executed", result
    assert env_ac.adapter.calls == []
    assert "客厅：客厅空调" in result.reply
    assert "卧室空调" not in result.reply  # 卧室空调关着，不在运行名单


async def test_aggregate_off_state(env):
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "哪些灯关着")
    assert result is not None and result.status == "executed", result
    assert "关着的灯共 1 盏" in result.reply
    assert "卧室：卧室灯" in result.reply


async def test_aggregate_respects_view_patterns(env):
    async def view_patterns(member):
        return ["light.living"]

    env.engine._view_patterns = view_patterns
    member = SimpleNamespace(id=2, username="member", role="member")
    result = await env.engine.route(member, "哪些灯开着")
    assert result is not None and result.status == "executed", result
    assert "客厅灯" in result.reply
    assert "卧室灯" not in result.reply


async def test_aggregate_not_misparsed_control(env):
    result = await env.engine.route(admin(), "把开着的灯关掉")
    assert result is not None and result.status == "executed", result
    assert set(called_entities(env.adapter)) == {"light.living", "light.bedroom"}
    assert all(call[1] == "turn_off" for call in env.adapter.calls)


@pytest.fixture()
async def presence_members(client):
    """真实 DB 成员行验证名字来源（display_name/username），用后清理。"""
    async with SessionFactory() as session:
        await session.execute(
            delete(Member).where(Member.username.like("expand-%"))
        )
        rows = [
            Member(username="expand-zhang", display_name="张三",
                   password_hash="x", role="member"),
            Member(username="expand-li", display_name="",
                   password_hash="x", role="member"),
            Member(username="expand-wang", display_name="王五",
                   password_hash="x", role="member"),
        ]
        session.add_all(rows)
        await session.commit()
        ids = {row.username: row.id for row in rows}
    yield ids
    async with SessionFactory() as session:
        await session.execute(
            delete(Member).where(Member.username.like("expand-%"))
        )
        await session.commit()


def presence_env(ids, persons):
    return make_env(
        config=ExpandConfig(presence_map={
            "person.zhang": ids["expand-zhang"],
            "person.li": ids["expand-li"],
            "person.wang": ids["expand-wang"],
        }),
        states=expand_states(persons=persons),
    )


async def test_aggregate_presence_names_from_db(presence_members):
    env = presence_env(presence_members, {
        "person.zhang": "home",
        "person.li": "not_home",
        "person.wang": "home",
    })
    result = await env.engine.route(admin(), "家里现在谁在")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == []
    assert "在家：张三、王五" in result.reply
    assert "不在家：expand-li" in result.reply  # 无 display_name 用 username


async def test_aggregate_presence_question_and_unknown(presence_members):
    env = presence_env(presence_members, {
        "person.zhang": "home",
        "person.li": "unknown",
        "person.wang": "not_home",
    })
    result = await env.engine.route(admin(), "家里有人吗")
    assert result is not None and result.status == "executed", result
    assert "家里有人：张三" in result.reply
    assert "状态未知：expand-li" in result.reply


async def test_aggregate_presence_no_map_falls_to_slow(env):
    assert await env.engine.route(admin(), "家里现在谁在") is None
    assert env.adapter.calls == []
    assert env.engine._counters["aggregate_no_data"] == 1


async def test_aggregate_presence_all_unknown_falls_to_slow(presence_members):
    env = presence_env(presence_members, {
        "person.zhang": "unknown",
        "person.li": "unavailable",
    })
    assert await env.engine.route(admin(), "谁在家") is None
    assert env.adapter.calls == []


# ---------- 房间推断 ----------

async def test_room_infer_terminal(client):
    env = make_env(
        config=ExpandConfig(fast_path={"voice_terminal_area_id": "bedroom"}),
        states=expand_states(),
    )
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_on", {"entity_id": "light.bedroom"})
    ]
    assert "按卧室推断" in result.reply
    assert env.engine._counters["room_inferred_terminal"] == 1


async def test_room_infer_unique_occupancy(client):
    env = make_env(states=expand_states(occupancy=("bedroom",)))
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_on", {"entity_id": "light.bedroom"})
    ]
    assert env.engine._counters["room_inferred_occupancy"] == 1


async def test_room_infer_multi_occupancy_clarifies(client):
    env = make_env(states=expand_states(occupancy=("living", "bedroom")))
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "clarify", result
    assert env.adapter.calls == []
    assert {c["entity_id"] for c in result.candidates} == {
        "light.living", "light.bedroom",
    }


async def test_room_bare_no_signal_clarify_then_select(env):
    env.adapter.cache.states["light.living"]["state"] = "off"
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "clarify", result
    assert env.adapter.calls == []
    assert env.engine._counters["room_bare_clarify"] == 1
    selected = await env.engine.route(admin(), "1")
    assert selected is not None and selected.status == "executed", selected
    assert len(called_entities(env.adapter)) == 1


async def test_room_infer_from_context(env):
    first = await env.engine.route(admin(), "关卧室灯")
    assert first is not None and first.status == "executed", first
    env.adapter.calls.clear()
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_on", {"entity_id": "light.bedroom"})
    ]
    assert env.engine._counters["room_inferred_context"] == 1


async def test_room_terminal_beats_occupancy(client):
    env = make_env(
        config=ExpandConfig(fast_path={"voice_terminal_area_id": "living"}),
        states=expand_states(occupancy=("bedroom",)),
    )
    env.adapter.cache.states["light.living"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_on", {"entity_id": "light.living"})
    ]


async def test_room_occupancy_beats_context(client):
    env = make_env(states=expand_states(occupancy=("living",)))
    first = await env.engine.route(admin(), "关卧室灯")
    assert first is not None and first.status == "executed", first
    env.adapter.calls.clear()
    env.adapter.cache.states["light.living"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_on", {"entity_id": "light.living"})
    ]


async def test_bare_single_device_still_executes(env):
    result = await env.engine.route(admin(), "打开空调")
    assert result is not None and result.status == "executed", result
    assert called_entities(env.adapter) == ["climate.living"]


async def test_explicit_all_not_narrowed(env):
    result = await env.engine.route(admin(), "关所有灯")
    assert result is not None and result.status == "executed", result
    assert set(called_entities(env.adapter)) == {"light.living", "light.bedroom"}
    assert all(call[1] == "turn_off" for call in env.adapter.calls)


async def test_bare_numeric_multi_ac_clarify_and_infer(client):
    env = make_env(aliases=[*ALIASES, BEDROOM_AC], states=expand_states())
    result = await env.engine.route(admin(), "把空调调到26度")
    assert result is not None and result.status == "clarify", result
    assert env.adapter.calls == []

    env2 = make_env(
        aliases=[*ALIASES, BEDROOM_AC],
        states=expand_states(occupancy=("bedroom",)),
    )
    result2 = await env2.engine.route(admin(), "把空调调到26度")
    assert result2 is not None and result2.status == "executed", result2
    assert env2.adapter.calls == [
        ("climate", "set_temperature",
         {"temperature": 26.0, "entity_id": "climate.bedroom"})
    ]


async def test_feeling_room_inferred_occupancy(client):
    env = make_env(
        aliases=[*ALIASES, BEDROOM_AC],
        states=expand_states(occupancy=("bedroom",)),
    )
    result = await env.engine.route(admin(), "太热了")
    assert result is not None and result.status == "executed", result
    assert set(called_entities(env.adapter)) == {"climate.bedroom"}
    assert "按卧室推断" in result.reply
    assert env.engine._counters["room_inferred_occupancy"] == 1


async def test_feeling_no_signal_keeps_existing(env_ac):
    # 无推断信号时感受词保持既有行为：作用于全屋首选设备（排序首台），不落澄清
    result = await env_ac.engine.route(admin(), "太热了")
    assert result is not None and result.status == "executed", result
    assert len(set(called_entities(env_ac.adapter))) == 1


async def test_composite_bare_clause_with_terminal(client):
    env = make_env(
        config=ExpandConfig(fast_path={"voice_terminal_area_id": "bedroom"}),
        states=expand_states(),
    )
    env.adapter.cache.states["light.bedroom"]["state"] = "off"
    result = await env.engine.route(admin(), "开灯，关客厅灯")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        ("light", "turn_on", {"entity_id": "light.bedroom"}),
        ("light", "turn_off", {"entity_id": "light.living"}),
    ]
    assert "按卧室推断" in result.reply


async def test_composite_shunbian_connector_and_voice_relative_clause(client):
    env = make_env(voice=True)
    result = await env.engine.route(admin(), "客厅灯调亮一点顺便关卧室灯")
    assert result is not None and result.status == "executed", result
    assert "light.living" in called_entities(env.adapter)
    assert ("light", "turn_off", {"entity_id": "light.bedroom"}) in env.adapter.calls


async def test_composite_query_only(env):
    result = await env.engine.route(admin(), "哪些灯开着，哪些空调在运行")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == []
    assert "开着的灯共 2 盏" in result.reply
    assert "在运行的空调共 1 台" in result.reply


async def test_aggregate_unzoned_group(env):
    env.adapter.cache.states["light.hall"] = {
        "state": "on",
        "attributes": {"friendly_name": "玄关灯"},
        "last_updated": NOW,
    }
    result = await env.engine.route(admin(), "哪些灯开着")
    assert result is not None and result.status == "executed", result
    assert "未分区：玄关灯" in result.reply


async def test_aggregate_presence_unknown_member_id_fallback(client):
    env = make_env(
        config=ExpandConfig(presence_map={"person.guest": 9999}),
        states=expand_states(persons={"person.guest": "home"}),
    )
    result = await env.engine.route(admin(), "谁在家")
    assert result is not None and result.status == "executed", result
    assert "成员9999" in result.reply
