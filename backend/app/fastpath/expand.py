"""快路径扩展的纯文本判定：组合指令分句、聚合查询识别。

只做确定性文本判定，不执行、不查状态；规划与执行在 engine 内完成。
原则与 intercept 一致：宁可 miss 落慢路径，不可错执行/编造。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.fastpath.normalize import normalize

# 组合指令分隔符：逗号/分号/句号类标点 + 顺序连接词。
# 「、」是并列分隔（打开客厅灯、卧室灯），不在此切分，交多设备并列层。
# 裸「并」不切（并且才切），避免切碎「并排」类词。
_CLAUSE_SEP_RE = re.compile(r"[，,；;。！？!?]+|然后|同时|顺便|并且")

# 分句只是口语填充/应答时不算一个待解析分句（「关客厅灯，谢谢」仍是单指令）。
_INERT_CLAUSES = {
    "", "了", "好的", "好", "嗯", "嗯嗯", "哦", "行", "可以的",
    "麻烦了", "辛苦了", "收到", "知道了", "没事了",
}


def split_clauses(text: str) -> list[str]:
    """按原文切分组合指令分句（必须在 normalize 去标点之前调用）。"""
    parts = _CLAUSE_SEP_RE.split(text or "")
    return [part.strip() for part in parts if part.strip()]


def is_inert_clause(clause: str) -> bool:
    return normalize(clause) in _INERT_CLAUSES


@dataclass(frozen=True)
class AggregateQuery:
    kind: str  # domain / presence
    domain: str = ""
    word: str = ""  # 设备词（灯/空调…），回复用
    state_on: bool = True  # True 查开着/运行，False 查关着/锁着
    presence_question: bool = False  # 「家里有人吗」类是非问法


# 设备词 -> domain（长词优先，避免「灯光」被「灯」抢先）
_DOMAIN_WORDS: tuple[tuple[str, str], ...] = (
    ("百叶窗", "cover"),
    ("加湿器", "humidifier"),
    ("灯光", "light"),
    ("空调", "climate"),
    ("地暖", "climate"),
    ("暖气", "climate"),
    ("窗帘", "cover"),
    ("卷帘", "cover"),
    ("电视", "media_player"),
    ("音箱", "media_player"),
    ("音响", "media_player"),
    ("风扇", "fan"),
    ("电扇", "fan"),
    ("插座", "switch"),
    ("开关", "switch"),
    ("门锁", "lock"),
    ("灯", "light"),
    ("锁", "lock"),
)
_WORD_ALT = "|".join(word for word, _ in _DOMAIN_WORDS)
_DOMAIN_BY_WORD = dict(_DOMAIN_WORDS)

_ON_STATES = ("开着", "亮着", "打开着", "运行中", "在运行", "运行", "运转", "工作", "没关", "未关")
_OFF_STATES = ("关着", "关闭着", "锁着")
_STATE_ALT = "|".join(sorted(_ON_STATES + _OFF_STATES, key=len, reverse=True))

# 控制动词出现即不是聚合查询（「把开着的灯关掉」是控制句）。
# 「打开着」是状态词，检查前先剔除。
_CONTROL_WORDS = (
    "关掉", "关闭", "打开", "开启", "调到", "调高", "调低", "调亮", "调暗",
    "拉上", "拉开", "关上", "启动", "熄灭",
)

_DOMAIN_PATTERNS = (
    # 还有哪些灯开着 / 哪些灯还开着 / 哪些空调在运行
    re.compile(
        rf"^(?:还有|还)?哪些(?P<word>{_WORD_ALT})(?:还|正在|在)?(?P<state>{_STATE_ALT})$"
    ),
    # 开着的灯有哪些 / 没关的灯有哪些
    re.compile(
        rf"^(?P<state>{_STATE_ALT})的(?P<word>{_WORD_ALT})(?:有)?哪些$"
    ),
    # 空调开着的有哪些 / 灯开着有哪些
    re.compile(
        rf"^(?P<word>{_WORD_ALT})(?P<state>{_STATE_ALT})的?有哪些$"
    ),
    # 灯有哪些开着 / 空调有哪些在运行
    re.compile(
        rf"^(?P<word>{_WORD_ALT})有哪些(?P<state>{_STATE_ALT})$"
    ),
    # 还有灯开着吗 / 有空调在运行吗
    re.compile(
        rf"^(?:还有|有)(?P<word>{_WORD_ALT})(?P<state>{_STATE_ALT})吗$"
    ),
)

_PRESENCE_PHRASES = {
    "谁在", "谁在家", "谁在家里", "家里谁在", "家里谁在家", "家里有谁",
    "家里都有谁", "有谁在家", "在家的都有谁", "都有谁在家", "家里谁在呢",
    "谁在家呢", "家里都有谁在",
}
_PRESENCE_QUESTION_PHRASES = {
    "家里有人吗", "有人在家吗", "家里有人", "有人在家", "家里有没有人",
    "有没有人在家",
}


def detect_aggregate(text: str) -> AggregateQuery | None:
    """识别聚合查询（哪些设备开着 / 谁在家）；普通控制句返回 None。"""
    normalized = normalize(text)
    if not normalized:
        return None
    probe = normalized.replace("打开着", "开着")
    if any(word in probe for word in _CONTROL_WORDS):
        return None

    # 在场查询：去掉现在/当前后整句匹配，避免「谁在客厅」被误答成全屋在场。
    presence_probe = normalized
    for filler in ("现在", "当前", "这会儿", "这会"):
        presence_probe = presence_probe.replace(filler, "")
    presence_probe = presence_probe.rstrip("呢啊呀")
    if presence_probe in _PRESENCE_QUESTION_PHRASES:
        return AggregateQuery(kind="presence", presence_question=True)
    if presence_probe in _PRESENCE_PHRASES:
        return AggregateQuery(kind="presence")

    body = normalized.rstrip("呢啊呀")
    changed = True
    while changed:
        changed = False
        for prefix in ("现在", "当前", "家里", "全屋", "请问"):
            if body.startswith(prefix) and len(body) > len(prefix):
                body = body[len(prefix):]
                changed = True
    for pattern in _DOMAIN_PATTERNS:
        match = pattern.match(body)
        if match:
            word = match.group("word")
            return AggregateQuery(
                kind="domain",
                domain=_DOMAIN_BY_WORD[word],
                word="灯" if word == "灯光" else word,
                state_on=match.group("state") in _ON_STATES,
            )
    return None
