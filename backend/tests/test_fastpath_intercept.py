from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.db.session import SessionFactory
from app.fastpath.emotional import build_emotional_actions, match_emotional
from app.fastpath.engine import FastPathEngine
from app.fastpath.entities import AliasRecord, EntityResolver
from app.fastpath.grammar import parse_intent
from app.fastpath.intercept import detect_negation, detect_time_markers
from app.fastpath.voice import VoiceLexicon, VoiceParser
from app.fastpath.voice_import import load_seed_entries
from app.fastpath.voice_lexicon import LexiconEntry
from app.safety.guard import ActionGuard
from app.safety.whitelist import WhitelistRules

NOW = datetime.now(timezone.utc).isoformat()

ALIASES = [
    AliasRecord("light.living", "客厅灯", "客厅灯", "living", "light", True),
    AliasRecord("light.bedroom", "卧室灯", "卧室灯", "bedroom", "light", True),
    AliasRecord("climate.living", "客厅空调", "客厅空调", "living", "climate", True),
    AliasRecord("cover.living", "客厅窗帘", "客厅窗帘", "living", "cover", True),
    AliasRecord(
        "media_player.living_tv", "客厅电视", "客厅电视", "living", "media_player", True
    ),
]


class Config:
    def global_settings(self) -> dict:
        return {
            "fast_path": {
                "enabled": True,
                "state_max_age_seconds": 300,
                "session_entity_ttl_seconds": 120,
                "max_candidates": 3,
                "member_rate_limit_per_minute": 60,
                "voice_enabled": True,
                "voice_max_group_actions": 50,
                "voice_default_steps": {},
            },
            "proposal_timeout_seconds": 900,
            "proposal_dedupe_seconds": 600,
        }

    def whitelist(self) -> WhitelistRules:
        return WhitelistRules(
            entity_allow=("light.*", "climate.*", "cover.*", "media_player.*", "scene.*"),
            service_allow=(
                "light.turn_on", "light.turn_off",
                "climate.turn_on", "climate.turn_off", "climate.set_temperature",
                "climate.set_hvac_mode", "climate.set_fan_mode",
                "cover.open_cover", "cover.close_cover", "cover.set_cover_position",
                "media_player.turn_on", "media_player.turn_off",
                "media_player.volume_set", "media_player.volume_mute",
                "media_player.volume_up", "media_player.volume_down",
                "media_player.media_play", "media_player.media_pause",
                "media_player.media_stop", "media_player.media_next_track",
                "media_player.media_previous_track",
                "scene.turn_on",
            ),
            param_rules={
                "light.turn_on": {"brightness_pct": [1, 100]},
                "climate.set_temperature": {"temperature": [16, 30]},
            },
        )


class FakeCache:
    def __init__(self, states):
        self.states = states

    async def snapshot(self):
        return dict(self.states)


class FakeRegistry:
    areas = {"living": {"name": "客厅"}, "bedroom": {"name": "卧室"}}
    floors: dict = {}

    def area_of(self, entity_id):
        return {
            "light.living": "living",
            "light.bedroom": "bedroom",
            "climate.living": "living",
            "cover.living": "living",
            "media_player.living_tv": "living",
        }.get(entity_id)

    def area_name(self, area_id):
        return (self.areas.get(area_id) or {}).get("name")

    def floor_of(self, entity_id):
        return None


def make_states():
    return {
        "light.living": {
            "state": "on",
            "attributes": {"friendly_name": "客厅灯", "brightness": 128},
            "last_updated": NOW,
        },
        "light.bedroom": {
            "state": "on",
            "attributes": {"friendly_name": "卧室灯", "brightness": 200},
            "last_updated": NOW,
        },
        "climate.living": {
            "state": "cool",
            "attributes": {
                "friendly_name": "客厅空调",
                "temperature": 26,
                "hvac_mode": "cool",
                "min_temp": 16,
                "max_temp": 30,
                "hvac_modes": ["off", "cool", "heat", "auto"],
            },
            "last_updated": NOW,
        },
        "cover.living": {
            "state": "open",
            "attributes": {"friendly_name": "客厅窗帘", "current_position": 60},
            "last_updated": NOW,
        },
        "media_player.living_tv": {
            "state": "playing",
            "attributes": {
                "friendly_name": "客厅电视",
                "volume_level": 0.3,
                "source_list": ["TV", "HDMI1"],
                "source": "TV",
            },
            "last_updated": NOW,
        },
        "scene.hui_jia": {
            "state": "2026-11-05T06:53:01+00:00",
            "attributes": {"friendly_name": "回家"},
            "last_updated": NOW,
        },
        "scene.shui_mian": {
            "state": "2026-11-05T06:53:01+00:00",
            "attributes": {"friendly_name": "睡眠"},
            "last_updated": NOW,
        },
    }


class FakeAdapter:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.cache = FakeCache(make_states())
        self.registry = FakeRegistry()

    async def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))
        return []


class FakeProposals:
    async def create(self, **kwargs):
        return ({"id": 1, "status": "pending"}, "created")


def admin():
    return SimpleNamespace(id=1, username="admin", role="admin")


@pytest.fixture()
def env(client):
    config = Config()
    adapter = FakeAdapter()
    engine = FastPathEngine(
        session_factory=SessionFactory,
        config=config,
        adapter=adapter,
        guard=ActionGuard(config, SessionFactory),
        proposals=FakeProposals(),
    )
    engine._aliases = list(ALIASES)
    return SimpleNamespace(engine=engine, adapter=adapter)


# ---------- 否定 / 撤销 / 安防拦截 ----------

@pytest.mark.parametrize(
    "text",
    [
        "别关客厅灯",
        "不要开空调",
        "别再调高温度",
        "不用开灯了",
        "不许关空调",
        "禁止打开窗帘",
        "不要打开空调",
        "取消刚才的操作",
        "撤销刚才的",
        "开锁",
        "解锁大门",
        "关闭摄像头",
        "解除报警",
    ],
)
def test_negation_detected(text):
    assert detect_negation(text) is not None, text


@pytest.mark.parametrize(
    "text",
    [
        "关客厅灯",
        "把空调调到26度",
        "打开回家场景",
        "取消静音",
        "客厅灯开不开",
        "能不能开空调",
        "打开特别模式",
        "调亮一点",
        "客厅太亮了",
    ],
)
def test_negation_not_false_positive(text):
    assert detect_negation(text) is None, text


@pytest.mark.parametrize(
    "text",
    ["别关客厅灯", "不要开空调", "别再调高温度", "取消刚才的操作", "关闭摄像头"],
)
async def test_negation_falls_to_slow_path(env, text):
    assert await env.engine.route(admin(), text) is None
    assert env.adapter.calls == []


# ---------- 时间拦截 ----------

@pytest.mark.parametrize(
    "text",
    ["明天早上打开窗帘", "睡前关灯", "过会儿关空调", "每天晚上关灯"],
)
def test_unschedulable_time_detected(text):
    markers = detect_time_markers(text)
    assert markers and any(not marker.schedulable for marker in markers), text


@pytest.mark.parametrize(
    "text", ["关客厅灯", "调亮一点", "触发22点关灯自动化", "打开晚上模式"]
)
def test_time_not_false_positive(text):
    assert detect_time_markers(text) == [], text


@pytest.mark.parametrize(
    "text", ["明天早上打开窗帘", "睡前关灯"]
)
async def test_time_falls_to_slow_path(env, text):
    assert await env.engine.route(admin(), text) is None
    assert env.adapter.calls == []


async def test_schedulable_time_is_not_immediate(env):
    # 晚上十点关灯：能正确定时的走定时层，绝不立即执行
    result = await env.engine.route(admin(), "晚上十点关客厅灯")
    assert env.adapter.calls == []
    assert result is not None
    assert "定时" in result.reply


async def test_relative_delay_is_not_immediate(env):
    result = await env.engine.route(admin(), "5分钟后关客厅灯")
    assert env.adapter.calls == []
    assert result is not None
    assert "定时" in result.reply


# ---------- 正常指令不误拦 ----------

async def test_normal_commands_still_execute(env):
    result = await env.engine.route(admin(), "关客厅灯")
    assert result is not None and result.status == "executed"
    assert env.adapter.calls == [
        ("light", "turn_off", {"entity_id": "light.living"})
    ]


async def test_set_temperature_still_executes(env):
    result = await env.engine.route(admin(), "把空调调到26度")
    assert result is not None and result.status == "executed"
    assert env.adapter.calls[0][1] == "set_temperature"


# ---------- 多设备并列 ----------

async def test_multi_device_parallel(env):
    result = await env.engine.route(admin(), "关掉客厅灯和卧室灯")
    assert result is not None and result.status == "executed", result
    called = set()
    for call in env.adapter.calls:
        ids = call[2]["entity_id"]
        called.update(ids if isinstance(ids, list) else [ids])
    assert called == {"light.living", "light.bedroom"}


async def test_multi_device_shared_suffix(env):
    result = await env.engine.route(admin(), "客厅和卧室的灯都关掉")
    assert result is not None and result.status == "executed", result
    called = set()
    for call in env.adapter.calls:
        ids = call[2]["entity_id"]
        called.update(ids if isinstance(ids, list) else [ids])
    assert called == {"light.living", "light.bedroom"}


async def test_multi_device_unknown_segment_falls_back(env):
    assert await env.engine.route(admin(), "关掉客厅灯和书房灯") is None
    assert env.adapter.calls == []


# ---------- 媒体控制 ----------

@pytest.mark.parametrize(
    "text,service",
    [
        ("电视静音", "volume_mute"),
        ("取消静音", "volume_mute"),
        ("下一首", "media_next_track"),
        ("上一首", "media_previous_track"),
        ("暂停播放", "media_pause"),
        ("音量大一点", "volume_up"),
        ("声音小一点", "volume_down"),
    ],
)
def test_media_grammar(text, service):
    intent = parse_intent(text)
    assert intent is not None and intent.service == service, text


async def test_media_mute_executes(env):
    result = await env.engine.route(admin(), "电视静音")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls == [
        (
            "media_player",
            "volume_mute",
            {"is_volume_muted": True, "entity_id": "media_player.living_tv"},
        )
    ]


# ---------- 感受词带房间 ----------

def test_feeling_with_room():
    feeling = match_emotional("客厅太亮了")
    assert feeling is not None
    assert feeling.kind == "bright"
    assert feeling.room == "客厅"


def test_feeling_room_scoped_actions(env):
    feeling = match_emotional("卧室太暗了")
    assert feeling is not None and feeling.room == "卧室"
    resolver = EntityResolver(ALIASES, FakeRegistry())
    actions = build_emotional_actions(
        feeling, make_states(), resolver, None
    )
    assert actions
    assert {action["entity_id"] for action in actions} == {"light.bedroom"}


async def test_feeling_with_room_executes(env):
    result = await env.engine.route(admin(), "客厅太暗了")
    assert result is not None and result.status == "executed", result
    # 白天优先开窗帘、夜晚开灯（既有设计），但只能作用于客厅设备
    assert env.adapter.calls
    assert all(
        call[2]["entity_id"] in ("light.living", "cover.living")
        for call in env.adapter.calls
    )


# ---------- 词库：场景名安放 / 相对数值回收 / 新子库 ----------

def _entry(lexicon, term, canonical="", alias=None, functions=(), numeric=None):
    return LexiconEntry(
        lexicon=lexicon,
        term=term,
        canonical=canonical or term,
        alias=alias or term,
        functions=tuple(functions),
        numeric_value=numeric,
    )


def test_scene_names_stored_and_relative_numeric_recovered():
    lexicon = VoiceLexicon.from_entries(
        [
            _entry("sceneName", "回家场景"),
            _entry("sceneName", "睡眠模式"),
            _entry(
                "increase", "大百分之50", canonical="50",
                functions=("brightness", "volume"), numeric=50,
            ),
            _entry(
                "decrease", "暗百分之30", canonical="30",
                functions=("brightness",), numeric=30,
            ),
            _entry("negation", "不要"),
            _entry("time", "明天"),
            _entry("feeling", "太亮", canonical="bright"),
        ]
    )
    assert lexicon.scenes["回家场景"] == "回家场景"
    assert lexicon.scenes["回家"] == "回家场景"
    assert lexicon.scenes["睡眠"] == "睡眠模式"
    assert lexicon.relative_numeric_recovered == 2
    assert lexicon.stems["大"][0] == 1
    assert lexicon.stems["暗"][0] == -1
    assert "不要" in lexicon.negation_words
    assert "明天" in lexicon.time_words
    assert lexicon.feeling_words["太亮"] == "bright"


def test_seed_only_relative_control():
    # 冷启动：只有 seed 词时「调亮一点」也能组合解析
    lexicon = VoiceLexicon.from_entries(load_seed_entries())
    parser = VoiceParser(lexicon, ALIASES, FakeRegistry())
    states = make_states()
    result = parser.parse(
        "客厅灯调亮一点",
        states=states,
        resolver=EntityResolver(ALIASES, FakeRegistry()),
        member=admin(),
        view_patterns=None,
        settings={"voice_default_steps": {}},
    )
    assert result is not None and result.status == "ok", result
    assert result.actions[0]["service"] == "turn_on"


def test_scene_mode_phrase_executes():
    lexicon = VoiceLexicon.from_entries(
        [_entry("sceneName", "睡眠模式"), _entry("sceneName", "回家场景")]
        + load_seed_entries()
    )
    parser = VoiceParser(lexicon, ALIASES, FakeRegistry())
    result = parser.parse(
        "打开睡眠模式",
        states=make_states(),
        resolver=EntityResolver(ALIASES, FakeRegistry()),
        member=admin(),
        view_patterns=None,
        settings={"voice_default_steps": {}},
    )
    assert result is not None and result.status == "ok", result
    assert result.actions[0]["entity_id"] == "scene.shui_mian"


def test_absurd_percent_relative_falls_back():
    lexicon = VoiceLexicon.from_entries(load_seed_entries())
    parser = VoiceParser(lexicon, ALIASES, FakeRegistry())
    result = parser.parse(
        "客厅灯调亮百分之2000",
        states=make_states(),
        resolver=EntityResolver(ALIASES, FakeRegistry()),
        member=admin(),
        view_patterns=None,
        settings={"voice_default_steps": {}},
    )
    assert result is None
