"""快路径 ASR 音近纠错（纯模块，无 IO、无全局状态）。

只在能唯一确定时才纠，宁可漏纠（落慢路径）不可错纠（改坏正常句子）：
- CORRECTIONS：错词 -> 正确词的唯一映射。错词本身不是常用词/常用子串。
- AMBIGUOUS：一个错词可对应多个意思（含字面本义），一律不纠、原样返回。
  如「打卡」既可能是「打开」的误识，也可能是真的打卡；「等/登」同理。
- _CONTEXTUAL：映射本身唯一、但错词在正常句子里也可能出现的条目，
  只有相邻上下文是设备指令语境时才纠，如「打开空掉」纠、「把冰箱空掉」不纠。
- known_terms：调用方给出已知词表（实体名/区域名等）时，设备/区域类
  纠错结果必须与词表有包含关系（互为子串）才生效，避免纠出家里不存在
  的设备；打开/温度等通用指令词与家里有什么设备无关，不受此门控。
  known_terms=None 表示不门控；传空集合表示已知词表为空（设备类全不纠）。
- 正确词本身永不被替换：已出现的正确词区段受保护，不参与匹配。
"""

from __future__ import annotations

from collections.abc import Iterable

# 错词 -> 正确词（唯一映射）。至少覆盖常见智能家居 ASR 同音/近音错例。
CORRECTIONS: dict[str, str] = {
    # 空调 / 窗帘 / 电视
    "空条": "空调",
    "空凋": "空调",
    "空掉": "空调",  # 上下文门控，见 _CONTEXTUAL
    "窗连": "窗帘",  # 上下文门控（窗连着…不纠）
    "窗联": "窗帘",
    "点视": "电视",
    # 灯具
    "登光": "灯光",
    "台登": "台灯",
    "吊登": "吊灯",
    "壁登": "壁灯",
    # 区域
    "课厅": "客厅",
    "克厅": "客厅",
    "我室": "卧室",  # 上下文门控（我室友不纠）
    "握室": "卧室",
    "卧是": "卧室",
    "主握": "主卧",
    "次握": "次卧",
    "厨防": "厨房",
    "书防": "书房",
    "儿同房": "儿童房",
    "卫生监": "卫生间",
    "阳抬": "阳台",
    "玄观": "玄关",
    # 设备
    "扫地机气人": "扫地机器人",
    "风散": "风扇",
    "加时器": "加湿器",
    "热水期": "热水器",
    "洗衣鸡": "洗衣机",
    "冰相": "冰箱",
    "门索": "门锁",
    "音相": "音箱",
    "投应仪": "投影仪",
    "净话器": "净化器",
    "窗乎": "窗户",
    "插坐": "插座",
    "凯关": "开关",
    "地男": "地暖",
    "暖汽": "暖气",
    # 动作 / 属性 / 模式
    "打凯": "打开",
    "关比": "关闭",  # 上下文门控（有关比例不纠）
    "温读": "温度",
    "温渡": "温度",
    "量度": "亮度",  # 上下文门控（量度一下尺寸不纠）
    "音亮": "音量",
    "风素": "风速",
    "摸式": "模式",
    "治冷": "制冷",  # 上下文门控
    "治热": "制热",  # 上下文门控
    "厨湿": "除湿",
    "场境": "场景",
}

# 歧义错例：错词 -> 可能的意思（含字面本义）。一律不纠、原样返回。
AMBIGUOUS: dict[str, tuple[str, ...]] = {
    "等": ("等", "灯"),  # 等一下 vs 把灯关掉
    "登": ("登", "灯"),  # 登记/登录/登山 vs 打开灯
    "打卡": ("打卡", "打开"),  # 打卡上班 vs 打开空调
    "关机": ("关机", "关闭"),  # 关机是独立动作，不等同于关闭
    "电是": ("电是", "电视"),  # 电是…是极常见子串，不可乱纠
}

# 通用指令词：纠错结果与家里设备清单无关，known_terms 门控时放行。
_GENERIC_TERMS = frozenset(
    {"打开", "关闭", "温度", "亮度", "音量", "风速", "模式", "制冷", "制热", "除湿", "场景"}
)

_ROOMS = ("客厅", "卧室", "主卧", "次卧", "书房", "儿童房", "厨房", "卫生间", "阳台", "玄关")
_DEVICES = (
    "空调", "窗帘", "电视", "灯光", "灯", "风扇", "加湿器", "热水器", "洗衣机",
    "冰箱", "门锁", "音箱", "投影仪", "净化器", "扫地机器人", "地暖", "暖气", "开关",
)
_COMMAND_PREV = ("打开", "关闭", "关掉", "开启", "启动") + _ROOMS
_COMMAND_NEXT = ("打开", "关闭", "关掉", "开启", "启动", "调到", "调高", "调低", "制冷", "制热")

# 错词 -> 门控规则：prev_any/next_any 至少命中一个（都未配置则只看 next_not）；
# next_not 命中则不纠。prev 看已纠正的前文，next 看原文后文。
_CONTEXTUAL: dict[str, dict[str, tuple[str, ...]]] = {
    # 打开空掉 / 客厅空掉 / 空掉调到26度 纠；把冰箱空掉 不纠
    "空掉": {"prev_any": _COMMAND_PREV, "next_any": _COMMAND_NEXT},
    # 窗连着阳台 不纠
    "窗连": {"next_not": ("着", "接", "通")},
    # 我室友 不纠
    "我室": {"next_not": ("友",)},
    # 把量度调高 / 量度调到50% / 调一下量度 纠；量度一下尺寸 不纠
    "量度": {"prev_any": ("调", "一下"), "next_any": ("调",)},
    # 关比空调 / 把空调关比 纠；有关比例 不纠
    "关比": {"prev_any": _DEVICES + _ROOMS, "next_any": _DEVICES + _ROOMS},
    # 空调治冷 / 治冷模式 纠
    "治冷": {"prev_any": ("空调", "地暖"), "next_any": ("模式",)},
    "治热": {"prev_any": ("空调", "地暖"), "next_any": ("模式",)},
}

_MAX_WRONG_LEN = max(len(wrong) for wrong in (*CORRECTIONS, *AMBIGUOUS))
_CORRECT_TERMS = frozenset(CORRECTIONS.values())


def _protected_spans(text: str) -> list[tuple[int, int]]:
    """已正确出现的词的区段，匹配时跳过，保证正确词不被替换。"""
    spans: list[tuple[int, int]] = []
    for term in _CORRECT_TERMS:
        start = text.find(term)
        while start != -1:
            spans.append((start, start + len(term)))
            start = text.find(term, start + 1)
    return spans


def _overlaps(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(start < span_end and span_start < end for span_start, span_end in spans)


def _context_ok(wrong: str, prev: str, next_text: str) -> bool:
    rule = _CONTEXTUAL.get(wrong)
    if rule is None:
        return True
    if any(next_text.startswith(word) for word in rule.get("next_not", ())):
        return False
    prev_any = rule.get("prev_any", ())
    next_any = rule.get("next_any", ())
    if not prev_any and not next_any:
        return True
    return any(prev.endswith(word) for word in prev_any) or any(
        next_text.startswith(word) for word in next_any
    )


def _known_ok(correct_word: str, known_terms: list[str] | None) -> bool:
    if known_terms is None or correct_word in _GENERIC_TERMS:
        return True
    # 「在已知词表附近」= 与某个已知词互为子串，如 空调⊂客厅空调、客厅⊂客厅空调。
    return any(correct_word in term or term in correct_word for term in known_terms)


def correct(
    text: str, known_terms: Iterable[str] | None = None
) -> tuple[str, list[tuple[str, str]]]:
    """纠正 ASR 音近错词，返回 (纠正后文本, applied)。

    applied 为按出现顺序的 (错词, 正确词) 列表，每处纠正一条；
    无纠正时原样返回文本与空列表。歧义错例（AMBIGUOUS）不纠。
    known_terms 语义见模块 docstring。
    """
    if not text:
        return text or "", []
    terms = None if known_terms is None else [term for term in known_terms if term]
    protected = _protected_spans(text)

    output: list[str] = []
    applied: list[tuple[str, str]] = []
    index = 0
    while index < len(text):
        # 最长优先匹配错词（含歧义表，避免歧义词内部被子串误纠）。
        matched: str | None = None
        for length in range(min(_MAX_WRONG_LEN, len(text) - index), 0, -1):
            candidate = text[index : index + length]
            if candidate in CORRECTIONS or candidate in AMBIGUOUS:
                matched = candidate
                break
        if matched is None or _overlaps(protected, index, index + len(matched)):
            output.append(text[index])
            index += 1
            continue
        if matched in AMBIGUOUS:
            output.append(matched)
            index += len(matched)
            continue
        correct_word = CORRECTIONS[matched]
        prev = "".join(output)
        next_text = text[index + len(matched) :]
        if _context_ok(matched, prev, next_text) and _known_ok(correct_word, terms):
            output.append(correct_word)
            applied.append((matched, correct_word))
        else:
            output.append(matched)
        index += len(matched)
    return "".join(output), applied
