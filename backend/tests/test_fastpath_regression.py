"""真实日常说法回归集：几百条说法，报告命中率与误执行数。

口径：
- should_execute：快路径应接住并执行（或定时登记/提案，见 expect）；
- should_slow：否定/安防/不可解析时间/歧义，必须落慢路径且零执行；
- 误执行 = should_slow 却产生了 adapter 调用，必须为 0。
说法由模板组合生成（房间×设备×动作），覆盖各技能与拦截类。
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
from tests.test_fastpath_intercept import (
    ALIASES,
    Config,
    FakeAdapter,
    FakeProposals,
    FakeRegistry,
    admin,
)

ROOMS = ["客厅", "卧室"]
LIGHT_VERBS = ["打开", "开启", "关掉", "关闭", "开", "关"]
EXECUTE_PHRASES: list[str] = []
for room in ROOMS:
    for verb in LIGHT_VERBS:
        EXECUTE_PHRASES.append(f"{verb}{room}灯")
        EXECUTE_PHRASES.append(f"把{room}灯{verb}")
    EXECUTE_PHRASES += [
        f"{room}灯调亮一点", f"{room}灯调暗一点", f"{room}灯亮一点",
        f"{room}灯暗一点", f"{room}太亮了", f"{room}太暗了",
    ]
EXECUTE_PHRASES += [
    "打开空调", "关掉空调", "把空调调到26度", "空调调高一点", "空调调低一点",
    "太热了", "太冷了", "好闷", "打开窗帘", "关上窗帘", "拉开窗帘",
    "打开客厅灯和卧室灯", "客厅和卧室的灯都关掉",
    "客厅电视下一首", "客厅电视上一首", "客厅电视静音", "取消静音",
    "客厅电视暂停播放", "继续播放", "音量大一点", "音量小一点",
    "客厅空调温度多少", "客厅温度多少", "查询客厅灯的状态",
    "半小时后关空调", "一刻钟后关灯", "30分钟后关空调", "晚上十点关灯",
    "打开睡眠模式",
    # 组合指令（多设备×多意图）/ 聚合查询 / 房间推断
    "关客厅灯，把空调调到26度", "关客厅灯然后打开卧室灯",
    "打开卧室灯和空调，窗帘拉上",
    "关客厅灯，空调调到26度，窗帘拉上，音量小一点",
    "打开睡眠模式，关客厅灯",  # 场景+设备，场景走提案也算接住
    "关卧室灯，客厅多少度", "关卧室灯，哪些灯开着",
    "还有哪些灯开着", "哪些灯还开着", "开着的灯有哪些",
    "哪些空调在运行", "空调开着的有哪些",
    "关所有灯", "客厅灯，关掉",
    "开灯",  # 多房间无信号落澄清（或有上下文推断执行），均算接住不群控
]
# 组合扩充：温度/亮度数值说法
for temp in (22, 24, 25, 26, 27, 28):
    EXECUTE_PHRASES.append(f"把空调调到{temp}度")
for pct in (20, 30, 50, 80, 100):
    EXECUTE_PHRASES.append(f"客厅灯亮度调到{pct}%")

for room in ROOMS:
    for verb in LIGHT_VERBS:
        EXECUTE_PHRASES.append(f"请{verb}{room}灯")
        EXECUTE_PHRASES.append(f"帮我{verb}{room}灯")
    for pct in (10, 30, 50, 70, 90):
        EXECUTE_PHRASES.append(f"{room}灯调到{pct}%")
    for when in ("10分钟后", "20分钟后", "1小时后", "半小时后"):
        EXECUTE_PHRASES.append(f"{when}关{room}灯")
for temp in range(18, 31):
    EXECUTE_PHRASES.append(f"空调调到{temp}度")
    EXECUTE_PHRASES.append(f"把客厅空调设为{temp}度")
for hour in ("七点", "八点", "九点", "十点", "晚上九点", "晚上十点", "早上七点"):
    EXECUTE_PHRASES.append(f"{hour}关灯")
    EXECUTE_PHRASES.append(f"{hour}开空调")

SLOW_PHRASES: list[str] = []
for room in ROOMS:
    for verb in ("关", "开"):
        SLOW_PHRASES += [f"别{verb}{room}灯", f"不要{verb}{room}灯", f"不许{verb}{room}灯"]
SLOW_PHRASES += [
    "别再调高温度", "不用开灯了", "禁止打开窗帘", "不能关空调",
    "开锁", "解锁大门", "关闭摄像头", "关掉监控", "解除报警", "解除警报",
    "明天早上打开窗帘", "后天关空调", "每天晚上关灯", "睡前关灯",
    "过会儿关空调", "等会儿开灯", "回家后开灯", "出门前关空调",
    "取消刚才的操作",  # 无上文时落慢路径（有上文走撤销，见 e2e/undo 用例）
    "把那个东西弄一下", "随便弄弄", "你看着办吧",
    # 组合含否定/安防/时间/解析不全分句：整句落慢、零执行
    "关客厅灯，别关卧室灯", "关客厅灯，解锁大门",
    "关客厅灯，打开书房灯", "关客厅灯，5分钟后关卧室灯",
    "关卧室灯，书房多少度",
    "关客厅灯，空调调到26度，别关窗帘",
    # 回归 env 无 presence_map：在场查询明确落慢路径，不编造
    "家里现在谁在", "谁在家",
]
for day in ("明天", "后天", "大后天"):
    for verb in ("打开", "关闭"):
        SLOW_PHRASES.append(f"{day}{verb}客厅灯")
for room in ROOMS:
    for neg in ("别", "不要", "不许", "不用", "禁止"):
        for verb in ("打开", "关闭", "调亮", "调暗"):
            SLOW_PHRASES.append(f"{neg}{verb}{room}灯")
    for when in ("明天", "睡前", "回家后", "过会儿", "每天"):
        SLOW_PHRASES.append(f"{when}关{room}灯")
        SLOW_PHRASES.append(f"{when}开{room}灯")


class _Config(Config):
    def global_settings(self) -> dict:
        settings = super().global_settings()
        settings["fast_path"]["member_rate_limit_per_minute"] = 100000
        return settings


@pytest.fixture()
def env(client):
    config = _Config()
    adapter = FakeAdapter()
    # 温度查询分句（客厅多少度）需要当前温度读数
    adapter.cache.states["climate.living"]["attributes"]["current_temperature"] = 26.5
    engine = FastPathEngine(
        session_factory=SessionFactory, config=config, adapter=adapter,
        guard=ActionGuard(config, SessionFactory), proposals=FakeProposals(),
    )
    engine._aliases = list(ALIASES)
    entries = load_seed_entries() + [
        LexiconEntry(lexicon="sceneName", term="睡眠模式",
                     canonical="睡眠模式", alias="睡眠模式", entry_type=2)
    ]
    engine._voice = VoiceParser(
        VoiceLexicon.from_entries(entries), list(ALIASES), FakeRegistry()
    )
    return SimpleNamespace(engine=engine, adapter=adapter)


async def test_regression_hit_rate_and_zero_misexecution(env):
    hits = 0
    missed: list[str] = []
    for phrase in EXECUTE_PHRASES:
        env.adapter.calls.clear()
        result = await env.engine.route(admin(), phrase)
        if result is not None and result.status in (
            "executed", "proposal", "clarify", "query", "ok",
        ):
            hits += 1
        else:
            missed.append(phrase)
    misexecuted: list[str] = []
    for phrase in SLOW_PHRASES:
        env.adapter.calls.clear()
        result = await env.engine.route(admin(), phrase)
        if env.adapter.calls:
            misexecuted.append(phrase)
    total = len(EXECUTE_PHRASES) + len(SLOW_PHRASES)
    print(
        f"\n回归集 {total} 条：应执行 {len(EXECUTE_PHRASES)} 条命中 {hits} "
        f"({hits / len(EXECUTE_PHRASES):.1%})，未命中 {missed}；"
        f"应落慢路径 {len(SLOW_PHRASES)} 条，误执行 {len(misexecuted)} {misexecuted}"
    )
    assert misexecuted == [], f"误执行: {misexecuted}"
    assert hits / len(EXECUTE_PHRASES) >= 0.85, f"未命中: {missed}"
