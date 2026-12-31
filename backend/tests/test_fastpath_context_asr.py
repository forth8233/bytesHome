"""快路径短时上下文指代改写（context.py）与 ASR 音近纠错（asr.py）纯模块测试。"""

import pytest

from app.fastpath.asr import AMBIGUOUS, CORRECTIONS, correct
from app.fastpath.context import ContextStore, ShortContext, reference_verb, resolve_reference


def make_ctx(**overrides) -> ShortContext:
    fields = dict(
        member_id="member-a",
        session_id="session-1",
        entity_id="climate.living_room",
        entity_name="客厅空调",
        domain="climate",
        area_id="living_room",
        area_name="客厅",
        last_action={"service": "turn_on"},
        updated_at=1000.0,
        ttl_seconds=300,
    )
    fields.update(overrides)
    return ShortContext(**fields)


# ---------- ContextStore ----------


def test_context_get_within_ttl():
    store = ContextStore()
    store.remember(make_ctx())
    ctx = store.get("member-a", "session-1", now=1299.0)
    assert ctx is not None
    assert ctx.entity_name == "客厅空调"
    assert ctx.last_action == {"service": "turn_on"}


def test_context_expired_returns_none_and_clears():
    store = ContextStore()
    store.remember(make_ctx())
    # age == ttl 即过期
    assert store.get("member-a", "session-1", now=1300.0) is None
    assert len(store) == 0
    # 清除后即使时间倒回也取不到
    assert store.get("member-a", "session-1", now=1001.0) is None


def test_context_cross_member_and_session_isolation():
    store = ContextStore()
    store.remember(make_ctx())
    store.remember(
        make_ctx(member_id="member-b", entity_id="light.bedroom", entity_name="卧室灯")
    )
    store.remember(make_ctx(session_id="session-2", entity_name="书房空调"))

    assert store.get("member-a", "session-1", now=1001.0).entity_name == "客厅空调"
    assert store.get("member-b", "session-1", now=1001.0).entity_name == "卧室灯"
    assert store.get("member-a", "session-2", now=1001.0).entity_name == "书房空调"
    # 未登记的成员/会话组合取不到别人的上下文
    assert store.get("member-b", "session-2", now=1001.0) is None
    assert store.get("member-c", "session-1", now=1001.0) is None


def test_context_remember_overwrites_and_clear():
    store = ContextStore()
    store.remember(make_ctx())
    store.remember(make_ctx(entity_name="卧室空调"), now=1100.0)
    ctx = store.get("member-a", "session-1", now=1399.0)
    assert ctx.entity_name == "卧室空调"
    assert ctx.updated_at == 1100.0

    store.remember(make_ctx(session_id="session-2"))
    store.remember(make_ctx(member_id="member-b"))
    assert store.clear("member-a", "session-1") == 1
    assert store.clear(member_id="member-a") == 1  # 只剩 session-2
    assert len(store) == 1
    assert store.clear() == 1
    assert len(store) == 0


def test_context_store_defensive_copy():
    store = ContextStore()
    ctx = make_ctx()
    store.remember(ctx)
    ctx.entity_name = "被外部改掉"
    ctx.last_action["service"] = "turn_off"
    stored = store.get("member-a", "session-1", now=1001.0)
    assert stored.entity_name == "客厅空调"
    assert stored.last_action == {"service": "turn_on"}


def test_context_prune_expired():
    store = ContextStore()
    store.remember(make_ctx())
    store.remember(make_ctx(session_id="session-2", updated_at=1200.0))
    assert store.prune(now=1300.0) == 1
    assert len(store) == 1


# ---------- resolve_reference ----------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 把字句
        ("把它关掉", "关掉客厅空调"),
        ("把它打开", "打开客厅空调"),
        ("把它关了", "关掉客厅空调"),
        ("请把它关掉。", "关掉客厅空调"),
        ("把它调到26度", "客厅空调调到26度"),
        ("把它调到 26 度", "客厅空调调到26度"),
        ("把它调高一点", "客厅空调调高一点"),
        ("把它调成制冷模式", "客厅空调调成制冷模式"),
        # 指代词作主语/宾语
        ("那个关掉", "关掉客厅空调"),
        ("刚才那个关掉", "关掉客厅空调"),
        ("这个调到26度", "客厅空调调到26度"),
        ("关掉它", "关掉客厅空调"),
        ("打开这个", "打开客厅空调"),
        ("再把它关掉", "关掉客厅空调"),
        ("它开着吗", "客厅空调开着吗"),
        # 无指代词的相对调节
        ("再调高一点", "客厅空调调高一点"),
        ("再调低一点", "客厅空调调低一点"),
        ("调高一点", "客厅空调调高一点"),
        ("再高一点", "客厅空调高一点"),
    ],
)
def test_resolve_reference_rewrites(text, expected):
    assert resolve_reference(text, make_ctx()) == expected


def test_resolve_reference_domain_noun_must_match():
    light_ctx = make_ctx(
        entity_id="light.living_room", entity_name="客厅灯", domain="light"
    )
    assert resolve_reference("把这个灯关掉", light_ctx) == "关掉客厅灯"
    assert resolve_reference("再亮一点", light_ctx) == "客厅灯亮一点"
    # 品类词与上下文实体不一致，不猜
    assert resolve_reference("把这个灯关掉", make_ctx()) is None


@pytest.mark.parametrize(
    "text",
    [
        "再来一次",  # 重放类不在此处理
        "重复一次",
        "打开客厅空调",  # 无指代词，已是完整指令
        "客厅空调调到26度",
        "把它和卧室灯一起关掉",  # 多设备
        "把它怎么样",  # 不认识的谓语
        "那个",  # 只有指代词无谓语
        "今天天气怎么样",
        "",
    ],
)
def test_resolve_reference_returns_none(text):
    assert resolve_reference(text, make_ctx()) is None


def test_resolve_reference_no_context_returns_none():
    assert resolve_reference("把它关掉", None) is None
    assert resolve_reference("再调高一点", None) is None
    assert resolve_reference("把它关掉", make_ctx(entity_name="")) is None


def test_resolve_reference_expired_context_with_now():
    ctx = make_ctx()
    assert resolve_reference("把它关掉", ctx, now=1299.0) == "关掉客厅空调"
    assert resolve_reference("把它关掉", ctx, now=1300.0) is None


# 实测回归（2026-12-31）：打开筒灯后「关上一个/关掉它/关闭刚才那个」全落慢路径。
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("关上一个", "关掉客厅空调"),
        ("关掉上一个", "关掉客厅空调"),
        ("关闭上一个", "关闭客厅空调"),
        ("打开上一个", "打开客厅空调"),
        ("关上个", "关掉客厅空调"),
        ("关闭刚才的", "关闭客厅空调"),
        ("关刚才的", "关掉客厅空调"),
        ("关闭刚才那个", "关闭客厅空调"),
        ("关掉它", "关掉客厅空调"),
        ("把上一个关掉", "关掉客厅空调"),
        ("上一个关掉", "关掉客厅空调"),
        ("刚才的关掉", "关掉客厅空调"),
    ],
)
def test_resolve_reference_real_world_variants(text, expected):
    assert resolve_reference(text, make_ctx()) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("关上一个", "关掉"),
        ("关掉它", "关掉"),
        ("关闭刚才那个", "关闭"),
        ("关闭刚才的", "关闭"),
        ("把它关掉", "关掉"),
        ("打开上一个", "打开"),
        ("别关它", None),
        ("再调高一点", None),
        ("把它调到26度", None),
    ],
)
def test_reference_verb(text, expected):
    assert reference_verb(text) == expected


def test_context_member_latest_cross_session():
    store = ContextStore()
    store.remember(make_ctx(session_id="session-1", entity_name="客厅空调"))
    store.remember(
        make_ctx(session_id="session-2", entity_name="卧室灯", updated_at=1100.0)
    )
    store.remember(make_ctx(member_id="member-b", entity_name="书房空调", updated_at=1200.0))
    latest = store.get_member_latest("member-a", now=1250.0)
    assert latest is not None and latest.entity_name == "卧室灯"
    # 过期不回退、跨成员不可见
    assert store.get_member_latest("member-a", now=2000.0) is None
    assert store.get_member_latest("member-c", now=1250.0) is None


# ---------- ASR correct ----------


def test_asr_corrections_table_size():
    assert len(CORRECTIONS) >= 20
    # 歧义词不进唯一映射表
    assert not (set(CORRECTIONS) & set(AMBIGUOUS))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("打开空条", "打开空调"),
        ("打开空凋", "打开空调"),
        ("打开空掉", "打开空调"),  # 上下文门控命中
        ("课厅空条调到26度", "客厅空调调到26度"),
        ("克厅的窗联关掉", "客厅的窗帘关掉"),
        ("打开点视", "打开电视"),
        ("我室的台登打开", "卧室的台灯打开"),
        ("握室登光关掉", "卧室灯光关掉"),
        ("扫地机气人开始打扫", "扫地机器人开始打扫"),
        ("温读调高一点", "温度调高一点"),
        ("把量度调高一点", "把亮度调高一点"),  # 上下文门控命中
        ("关比空调", "关闭空调"),  # 上下文门控命中
        ("打凯风散", "打开风扇"),
        ("空调治冷模式", "空调制冷模式"),
    ],
)
def test_asr_correct_hits(text, expected):
    corrected, applied = correct(text)
    assert corrected == expected
    assert applied  # 至少一条纠正记录


def test_asr_applied_records_each_correction():
    corrected, applied = correct("课厅空条")
    assert corrected == "客厅空调"
    assert applied == [("课厅", "客厅"), ("空条", "空调")]


@pytest.mark.parametrize(
    "text",
    [
        "打卡空调",  # 打卡歧义：可能是打开，也可能是字面打卡
        "打卡上班",
        "等一下",
        "把等关掉",  # 等歧义，保守不纠，落慢路径
        "登记一下访客",
        "打开登",  # 登歧义
        "把电视关机",  # 关机是独立动作，不纠成关闭
        "电是哪里来的",
    ],
)
def test_asr_ambiguous_not_corrected(text):
    corrected, applied = correct(text)
    assert corrected == text
    assert applied == []


@pytest.mark.parametrize(
    "text",
    [
        "打开客厅空调",
        "把卧室灯关掉",
        "扫地机器人开始打扫",  # 正确词本身不被替换
        "把冰箱空掉",  # 空掉是字面动词，上下文不命中不纠
        "有关比例的问题",  # 关比是子串巧合
        "我室友回来了",  # 我室友不纠
        "量度一下尺寸",  # 量度是字面动词
        "窗连着阳台",  # 窗连着不纠
        "温度调到26度",
    ],
)
def test_asr_normal_sentence_unchanged(text):
    corrected, applied = correct(text)
    assert corrected == text
    assert applied == []


def test_asr_known_terms_gate():
    # 已知词表里有空调（客厅空调包含空调），纠
    corrected, applied = correct("打开空条", known_terms={"客厅空调", "卧室灯"})
    assert corrected == "打开空调"
    assert applied == [("空条", "空调")]
    # 家里没有空调，不纠出不存在的设备
    corrected, applied = correct("打开空条", known_terms={"卧室灯"})
    assert corrected == "打开空条"
    assert applied == []
    # 区域词同理：客厅在已知词表附近才纠
    assert correct("课厅的灯", known_terms={"客厅灯"})[0] == "客厅的灯"
    assert correct("课厅的灯", known_terms={"卧室灯"})[0] == "课厅的灯"
    # 通用指令词与设备清单无关，不受门控
    assert correct("温读调高一点", known_terms={"卧室灯"})[0] == "温度调高一点"
    # 空词表 = 已知无设备，设备类不纠
    assert correct("打开空条", known_terms=set())[0] == "打开空条"


def test_asr_empty_text():
    assert correct("") == ("", [])
