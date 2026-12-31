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
        "volume",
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
