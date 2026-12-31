"""新增快路径技能端到端回归：说法 → 解析 → 实体 → ActionGuard → 执行/拦截。

覆盖媒体控制、感受词带房间、多设备并列、场景模式、相对数值，
以及词库新子库（否定/时间/感受）被程序真正消费——词库里新增的
词条（代码内规则没有的）必须能改变路由结果，而不是只存不用。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.db.session import SessionFactory
from app.fastpath.engine import FastPathEngine
from app.fastpath.voice import VoiceLexicon, VoiceParser
from app.fastpath.voice_import import load_seed_entries
from app.fastpath.voice_lexicon import LexiconEntry
from app.safety.guard import ActionGuard
from app.services.config_service import DEFAULT_WHITELIST
from tests.test_fastpath_intercept import (
    ALIASES,
    Config,
    FakeAdapter,
    FakeProposals,
    FakeRegistry,
    admin,
)


def _entry(lexicon: str, term: str, canonical: str) -> LexiconEntry:
    return LexiconEntry(
        lexicon=lexicon, term=term, canonical=canonical, alias=term, entry_type=2
    )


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
    # 词库：冷启动种子 + 场景名 + 代码内规则没有的自定义新词，
    # 用来证明新子库词条被拦截/感受层真正消费。
    entries = load_seed_entries() + [
        _entry("sceneName", "睡眠模式", "睡眠模式"),
        _entry("negation", "千万别", "negation"),
        _entry("time", "黎明前", "unschedulable"),
        _entry("feeling", "热得不行", "hot"),
    ]
    engine._voice = VoiceParser(
        VoiceLexicon.from_entries(entries), list(ALIASES), FakeRegistry()
    )
    engine._voice_entries = len(entries)
    return SimpleNamespace(engine=engine, adapter=adapter)


def _services(env) -> list[tuple[str, str]]:
    return [(domain, service) for domain, service, _ in env.adapter.calls]


async def test_media_next_track_end_to_end(env):
    result = await env.engine.route(admin(), "客厅电视下一首")
    assert result is not None and result.status == "executed", result
    assert ("media_player", "media_next_track") in _services(env)


async def test_media_mute_and_unmute_end_to_end(env):
    result = await env.engine.route(admin(), "客厅电视静音")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("media_player", "volume_mute")
    assert env.adapter.calls[-1][2]["is_volume_muted"] is True

    result = await env.engine.route(admin(), "取消静音")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][2]["is_volume_muted"] is False


async def test_media_volume_up_end_to_end(env):
    result = await env.engine.route(admin(), "客厅电视音量大一点")
    assert result is not None and result.status == "executed", result
    assert any(domain == "media_player" for domain, _ in _services(env))


async def test_feeling_with_room_end_to_end(env):
    result = await env.engine.route(admin(), "客厅太亮了")
    assert result is not None and result.status == "executed", result
    # 只作用于客厅设备（调暗/关帘均可），不跨房间猜卧室设备
    entities = [call[2].get("entity_id") for call in env.adapter.calls]
    assert entities and all(entity.endswith(".living") for entity in entities)


async def test_multi_device_end_to_end(env):
    result = await env.engine.route(admin(), "打开客厅灯和卧室灯")
    assert result is not None and result.status == "executed", result
    entities = set()
    for _, _, data in env.adapter.calls:
        value = data.get("entity_id")
        entities.update(value if isinstance(value, list) else [value])
    assert {"light.living", "light.bedroom"} <= entities


async def test_scene_mode_goes_to_proposal_not_direct(env):
    # 场景无法展开实际动作按 high 定级：生成待确认提案，绝不直接执行。
    result = await env.engine.route(admin(), "打开睡眠模式")
    assert result is not None and result.status == "proposal", result
    assert env.adapter.calls == []


async def test_relative_numeric_end_to_end(env):
    result = await env.engine.route(admin(), "客厅灯调亮一点")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("light", "turn_on")


async def test_lexicon_negation_word_is_consumed(env):
    # 「千万别」只在词库里、代码内规则没有，仍必须拦截落慢路径。
    assert await env.engine.route(admin(), "千万别关客厅灯") is None
    assert env.adapter.calls == []
    assert env.engine._counters["intercepted_negation"] >= 1
    assert env.engine._fallback_reasons["intercepted_negation"] >= 1


async def test_lexicon_time_word_is_consumed(env):
    assert await env.engine.route(admin(), "黎明前关空调") is None
    assert env.adapter.calls == []
    assert env.engine._counters["intercepted_time"] >= 1


async def test_lexicon_feeling_word_is_consumed(env):
    # 「热得不行」只在词库感受词子库里，应映射成空调降温动作。
    result = await env.engine.route(admin(), "热得不行")
    assert result is not None and result.status == "executed", result
    assert any(domain == "climate" for domain, _ in _services(env))


def test_default_whitelist_covers_media_services():
    allow = DEFAULT_WHITELIST["services"]["allow"]
    assert "media_player.*" in allow
    # 解除报警/关摄像头不进默认服务白名单；开锁即使在白名单也由
    # ActionGuard 按 high 强制确认，且快路径前置拦截不直接执行。
    assert not any(
        pattern.startswith(("alarm_control_panel", "camera")) for pattern in allow
    )
    from app.safety.guard import SERVICE_RISK_OVERRIDES

    assert SERVICE_RISK_OVERRIDES["lock.unlock"] == "high"
    assert SERVICE_RISK_OVERRIDES["alarm_control_panel.alarm_disarm"] == "high"


async def test_half_hour_delay_schedules_not_immediate(env):
    result = await env.engine.route(admin(), "半小时后关空调")
    assert result is not None and "定时" in result.reply, result
    assert env.adapter.calls == []


async def test_undo_last_fastpath_action(env):
    result = await env.engine.route(admin(), "打开客厅灯")
    assert result is not None and result.status == "executed", result
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), "取消刚才的操作")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("light", "turn_off")
    assert env.adapter.calls[-1][2].get("entity_id") == "light.living"


async def test_undo_without_history_falls_to_slow_path(env):
    assert await env.engine.route(admin(), "取消刚才的操作") is None
    assert env.adapter.calls == []


async def test_context_reference_and_asr_end_to_end(env):
    result = await env.engine.route(admin(), "打开客厅灯")
    assert result is not None and result.status == "executed", result
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), "把它关掉")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("light", "turn_off")
    # ASR 音近纠错：课厅灯 -> 客厅灯
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), "打开课厅灯")
    assert result is not None and result.status == "executed", result


@pytest.mark.parametrize(
    "phrase", ["关上一个", "关掉它", "关闭刚才那个", "关闭刚才的", "把它关掉"]
)
async def test_context_reference_real_world_sequence(env, phrase):
    # 实测回归：打开后指代关闭的各种说法都必须接住（同会话）。
    result = await env.engine.route(admin(), "打开客厅灯", session_id=7)
    assert result is not None and result.status == "executed", result
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), phrase, session_id=7)
    assert result is not None and result.status == "executed", (phrase, result)
    assert env.adapter.calls[-1][0:2] == ("light", "turn_off"), (phrase, env.adapter.calls)
    assert env.adapter.calls[-1][2].get("entity_id") == "light.living"


async def test_context_reference_cross_session_same_member(env):
    # 新建对话 session 变化时，同成员回退最近上下文；跨成员不回退。
    result = await env.engine.route(admin(), "打开客厅灯", session_id=7)
    assert result is not None and result.status == "executed", result
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), "关掉它", session_id=99)
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("light", "turn_off")
    other = SimpleNamespace(id=2, username="other", role="admin")
    env.adapter.calls.clear()
    result = await env.engine.route(other, "关掉它", session_id=100)
    assert result is None or result.status != "executed", result
    assert env.adapter.calls == []


async def test_context_remembered_when_already_satisfied(env):
    # 已达目标状态（本来就是开着的）也要记上下文，下一句指代才接得上。
    result = await env.engine.route(admin(), "打开客厅灯", session_id=7)
    assert result is not None and result.status == "executed", result
    assert env.engine._context.get(1, 7) is not None
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), "关闭刚才那个", session_id=7)
    assert result is not None and result.status == "executed", result


async def test_context_direct_execute_when_name_unparseable(env):
    # 改写出的实体名无法被文法解析时，按 entity_id 直达执行。
    from app.fastpath.context import ShortContext

    env.engine._context.remember(ShortContext(
        member_id=1, session_id=7, entity_id="light.living",
        entity_name="不存在的设备名XYZ", domain="light",
    ))
    result = await env.engine.route(admin(), "关掉它", session_id=7)
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("light", "turn_off")
    assert env.adapter.calls[-1][2].get("entity_id") == "light.living"


async def test_learning_loop_local_stores(env, tmp_path):
    env.engine._settings = lambda: {
        **Config().global_settings()["fast_path"],
        "learning_dir": str(tmp_path),
    }
    # 未命中落盘 + counters 持久化
    assert await env.engine.route(admin(), "把那个东西弄一下") is None
    assert (tmp_path / "misses.jsonl").exists()
    assert (tmp_path / "counters.json").exists()
    # 候选规则：未确认不执行，显式确认后才执行
    env.engine.propose_candidate(
        "晚安模式", [{"domain": "light", "service": "turn_off",
                      "entity_id": "light.living", "data": {}}]
    )
    env.adapter.calls.clear()
    result = await env.engine.route(admin(), "晚安模式")
    assert not env.adapter.calls
    assert env.engine.confirm_candidate("晚安模式")
    result = await env.engine.route(admin(), "晚安模式")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("light", "turn_off")


@pytest.mark.parametrize(
    ("phrase", "expected_position"),
    [
        ("客厅窗帘拉到50%", 50),
        ("窗帘拉到百分之二十", 20),
        ("客厅窗帘开到80%", 80),
    ],
)
async def test_curtain_position_end_to_end(env, phrase, expected_position):
    # 窗帘行程功能名统一为 position，动作对齐 HA set_cover_position。
    result = await env.engine.route(admin(), phrase)
    assert result is not None and result.status == "executed", (phrase, result)
    call = env.adapter.calls[-1]
    assert call[0:2] == ("cover", "set_cover_position"), (phrase, call)
    assert call[2]["position"] == expected_position, (phrase, call)


async def test_close_curtain_with_shang_end_to_end(env):
    # 「关上」的上是补语不是相对调节方向，不能误判 relative。
    result = await env.engine.route(admin(), "关上窗帘")
    assert result is not None and result.status == "executed", result
    assert env.adapter.calls[-1][0:2] == ("cover", "close_cover")


def test_old_course_lexicon_maps_to_position():
    # 旧词库 course 标识导入时映射为 position，不丢功能。
    from app.fastpath.capabilities import build_capability
    from app.fastpath.voice_lexicon import parse_row, split_functions

    assert split_functions("brightness,course,volume") == (
        "brightness",
        "position",
        "volumeLevel",
    )
    entries = parse_row(["功能名称", "行程", None, "course", None, 1])
    assert entries[0].canonical == "position"
    capability = build_capability(
        "cover.living",
        {"state": "open", "attributes": {"current_position": 60}},
    )
    assert capability.supports("position")
    assert capability.supports("course")  # 兼容别名
    assert capability.spec("course").service == "set_cover_position"
    assert capability.spec("course").field == "position"


def test_identifier_audit_renames_and_legacy_aliases():
    # 2026-12-31 标识符审查：不准确旧名导入映射新名，能力查询兼容旧名。
    from app.fastpath.capabilities import (
        build_capability,
        device_type_for,
        normalize_device_type,
        normalize_function,
    )
    from app.fastpath.voice_lexicon import parse_row, split_functions

    assert split_functions("brightness,coolTemp,warmTemp,upDown") == (
        "brightness",
        "coolWhite",
        "warmWhite",
        "track",
    )
    assert parse_row(["功能名称", "冷光", None, "coolTemp", None, 1])[0].canonical == "coolWhite"
    assert parse_row(["功能名称", "故障码", None, "fault", None, 1])[0].canonical == "faultCode"
    assert parse_row(["设备类型", "音箱", None, "media", None, 1])[0].canonical == "speaker"
    assert parse_row(["设备类型", "地暖", None, "heating", None, 1])[0].canonical == "floorHeating"
    assert parse_row(["设备类型", "安防传感", None, "secuSensor", None, 1])[0].canonical == "securitySensor"
    assert parse_row(["枚举值", "除湿", "mode", "dehum", None, 1])[0].canonical == "dry"
    assert parse_row(["枚举值", "睡眠", "mode", "sleepMode", None, 1])[0].canonical == "sleep"
    assert parse_row(["枚举值", "无人移动", None, "static", None, 1])[0].canonical == "noMotion"
    assert parse_row(["单位", "档", "speed", "model", None, 1])[0].canonical == "档"
    assert normalize_function("upDown") == "track"
    assert normalize_device_type("envSensor") == "environmentSensor"

    media = build_capability(
        "media_player.living",
        {"state": "playing", "attributes": {"volume_level": 0.5, "friendly_name": "客厅音箱"}},
    )
    assert media.device_type == "speaker"
    assert media.supports("track")
    assert media.supports("upDown")  # 兼容别名
    fan = build_capability("fan.bedroom", {"state": "on", "attributes": {"percentage": 50}})
    assert fan.device_type == "fan"  # 风扇不再冒充新风 freshAir
    assert device_type_for("climate.floor", {"state": "heat", "attributes": {"friendly_name": "客厅地暖"}}) == "floorHeating"
    sensor = build_capability(
        "binary_sensor.door",
        {"state": "off", "attributes": {"device_class": "door"}},
    )
    assert sensor.device_type == "securitySensor"
    assert sensor.supports("faultCode")
    assert sensor.supports("fault")


def test_identifier_four_groups_renames_and_legacy_aliases():
    # 2026-12-31 四组调整：atomize/内部名对齐/设备类别/厂商枚举，旧名导入兼容。
    from app.fastpath.capabilities import (
        DEVICE_CATEGORIES,
        build_capability,
        device_type_for,
        normalize_device_type,
        normalize_function,
    )
    from app.fastpath.voice_lexicon import parse_row, split_functions

    # 1) atomize→mistLevel
    assert split_functions("atomize") == ("mistLevel",)
    assert normalize_function("atomize") == "mistLevel"
    # 2) 内部名对齐 + 合并 + mode/speed 拆分
    assert split_functions("temperature,colorTemp,volume,stop,systemSwitch") == (
        "targetTemp", "colorTempKelvin", "volumeLevel", "playback", "status",
    )
    assert split_functions("speed") == ("fanSpeed", "fanMode", "presetMode")
    assert split_functions("mode") == ("hvacMode", "fanMode", "presetMode")
    assert parse_row(["功能名称", "风速", None, "speed", None, 1])[0].canonical == "fanSpeed"
    assert parse_row(["功能名称", "模式", None, "mode", None, 1])[0].canonical == "hvacMode"
    assert normalize_function("mode", "climate") == "hvacMode"
    assert normalize_function("mode", "humidifier") == "presetMode"
    assert normalize_function("speed", "climate") == "fanMode"
    assert normalize_function("speed", "fan") == "fanSpeed"
    climate = build_capability("climate.living", {"state": "cool", "attributes": {
        "temperature": 26, "hvac_modes": ["cool", "heat", "fan_only"],
        "fan_modes": ["low", "high"], "friendly_name": "客厅空调"}})
    assert climate.device_type == "AC"  # 空调保留 AC（用户修正）
    assert climate.spec("targetTemp").field == "temperature"
    assert climate.spec("temperature") is climate.spec("targetTemp")
    assert climate.spec("hvacMode").service == "set_hvac_mode"
    assert climate.spec("mode") is climate.spec("hvacMode")
    assert climate.spec("fanMode").service == "set_fan_mode"
    assert climate.spec("speed") is climate.spec("fanMode")
    fan = build_capability("fan.bedroom", {"state": "on", "attributes": {"preset_modes": ["low", "high"]}})
    assert fan.spec("presetMode") is not None
    assert fan.spec("speed") is fan.spec("presetMode")  # 旧 speed 回退
    media = build_capability("media_player.living", {"state": "playing", "attributes": {"volume_level": 0.5}})
    assert media.spec("volumeLevel").field == "volume_level"
    assert media.spec("volume") is media.spec("volumeLevel")
    assert media.spec("playback") is not None and "stop" not in media.functions
    assert media.spec("stop") is media.spec("playback")
    switch = build_capability("switch.plug", {"state": "on", "attributes": {}})
    assert list(switch.functions) == ["status"]
    assert switch.spec("systemSwitch") is switch.spec("status")
    light = build_capability("light.living", {"state": "on", "attributes": {"color_temp_kelvin": 4000}})
    assert light.spec("colorTempKelvin").field == "color_temp_kelvin"
    assert light.spec("colorTemp") is light.spec("colorTempKelvin")
    # 3) 设备类型/类别分层
    assert parse_row(["设备类型", "智能锁", None, "smartLock", None, 1])[0].canonical == "lock"
    assert parse_row(["设备类型", "窗帘", None, "curtain", None, 1])[0].canonical == "coverCurtain"
    assert parse_row(["设备类型", "窗户", None, "window", None, 1])[0].canonical == "coverWindow"
    assert parse_row(["设备类型", "空调", None, "AC", None, 1])[0].canonical == "AC"
    assert normalize_device_type("cleaning") == "categoryCleaning"
    assert "categoryCleaning" in DEVICE_CATEGORIES
    assert device_type_for("cover.living", {"attributes": {"friendly_name": "客厅窗帘"}}) == "coverCurtain"
    assert device_type_for("cover.win", {"attributes": {"friendly_name": "卧室窗户"}}) == "coverWindow"
    assert device_type_for("lock.door", {"attributes": {}}) == "lock"
    assert device_type_for("vacuum.robot", {"attributes": {}}) == "vacuum"
    # 4) 厂商枚举
    assert parse_row(["枚举值", "一档风", "fanSpeed", "speed1", None, 1])[0].canonical == "fanLevel1"
    assert parse_row(["枚举值", "风速关", "fanSpeed", "speedOff", None, 1])[0].canonical == "fanLevelOff"
    assert parse_row(["枚举值", "通风", "hvacMode", "vent", None, 1])[0].canonical == "fan_only"
    assert parse_row(["枚举值", "节能", "presetMode", "energySaving", None, 1])[0].canonical == "eco"
    assert parse_row(["枚举值", "有人存在", None, "presence", None, 1])[0].canonical == "occupied"
    assert parse_row(["枚举值", "无人存在", None, "nobody", None, 1])[0].canonical == "unoccupied"
    assert parse_row(["枚举值", "有人移动", None, "moving", None, 1])[0].canonical == "motion"
    assert parse_row(["感受词", "有异味", None, "stale", None, 2])[0].canonical == "odor"
