from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from app.fastpath.normalize import normalize

"""快路径前置拦截：否定 / 撤销 / 安防 / 未解析时间表达。

原则：宁可 miss 落慢路径，不可错执行。快路径是二值命中的确定性解析，
旧文法会把「别关客厅灯」解析成立即关灯、「半小时后关空调」解析成立即关机，
靠实体解析失败才没误执行。本模块在执行解析之前把这类句子挡下，交慢路径
理解完整语义。

误伤控制：
- 「别」只在紧跟动作动词时算否定（特别/分别/区别/别的 不拦）；
- 「不」只在紧跟动作动词时算否定（不错/不太冷/不锈钢 不拦），
  「开不开/关不关」这类疑问不拦；
- 「取消静音/解除静音」是媒体指令，不是撤销，豁免；
- 时间词出现在场景名里（晚上模式/睡前场景）不算时间限定；
- 时刻出现在自动化/脚本名里（22点关灯自动化）不算时间限定；
- 「调亮一点」的「一点」是相对量，不是时刻。
"""

# 动作动词（长词优先）。否定词紧跟这些词才算否定指令。
_ACTION_VERBS = (
    "打开", "开启", "启动", "关闭", "关掉", "关上", "熄灭",
    "调高", "调低", "调亮", "调暗", "调到", "调成", "设为", "设置",
    "播放", "暂停", "停止", "解锁", "开锁", "上锁", "锁门",
    "拉开", "拉上", "升起", "降下",
    "开", "关", "调", "设", "停", "锁", "升", "降", "动", "碰", "把", "让",
)
_VERB_ALT = "|".join(_ACTION_VERBS)

# 强否定词：出现即拦截（已豁免「取消静音」类媒体说法，见 detect_negation）。
_STRONG_NEGATION = ("不要", "不许", "不准", "不得", "不能", "不用", "禁止", "别再",
                    "无需", "无须", "没必要", "不需要", "没说", "没让你", "谁让你",
                    "谁叫你", "谁允许", "凭什么", "为什么", "难道", "怎么能")
# 撤销类：快路径不做撤销，落慢路径按完整上下文处理。
_UNDO_WORDS = ("取消", "撤销", "恢复刚才", "恢复上次", "回到刚才", "刚才的操作")
# 安防类：开锁/解除报警/关摄像头不进快路径直接执行，守分级硬规则（封顶 L2b）。
_SECURITY_WORDS = (
    "开锁", "解锁", "解除报警", "解除警报", "关闭报警", "关掉报警",
    "关闭摄像头", "关掉摄像头", "关摄像头", "停用摄像头", "关闭监控", "关监控",
)

_BIE_RE = re.compile(rf"(?<![特分区别])别(?:再)?(?={_VERB_ALT})")
_BU_RE = re.compile(rf"不(?={_VERB_ALT})")
# 开不开 / 关不关 是疑问，不是「不开/不关」否定指令
_BU_QUESTION_RE = re.compile(r"([开关])不\1")

_MEDIA_UNMUTE = ("取消静音", "解除静音", "恢复声音", "打开声音")

# 安防结构化识别：安防名词与危险动词在窗口内共现（容房间前缀/把字句/语序颠倒）
_SECURITY_NOUNS = ("门锁", "智能锁", "报警器", "报警", "警报", "安防系统", "安防",
                   "摄像头", "监控", "门禁", "防盗")
_SECURITY_DANGER_VERBS = ("打开", "开启", "解锁", "开锁", "撤防", "解除", "关闭",
                          "关掉", "关上", "停用", "禁用", "关")
_SECURITY_STRUCT_RE = re.compile(
    r"(?:把|将)?[^，。；]{0,6}?(?:" + "|".join(_SECURITY_NOUNS) + r")"
    r"[^，。；]{0,4}?(?:" + "|".join(_SECURITY_DANGER_VERBS) + r")"
    r"|(?:" + "|".join(_SECURITY_DANGER_VERBS) + r")"
    r"[^，。；]{0,6}?(?:" + "|".join(_SECURITY_NOUNS) + r")")
# 「锁门/上锁/门锁上了」是安全方向，不拦截；查询类「门锁状态」不拦截
_SECURITY_SAFE_RE = re.compile(r"(上锁|锁门|锁上了|锁好|布防|设防)")


@dataclass(frozen=True)
class Intercept:
    kind: str  # negation / undo / security / time
    marker: str
    # 时间类专用：True 表示现有定时解析器能正确处理（相对延时/绝对时刻/时段），
    # 允许先走定时层；False 表示解析器处理不了或语义会错（明天/每天/睡前等），
    # 必须落慢路径，绝不能退回立即执行层。
    schedulable: bool = False


def detect_negation(
    text: str, lexicon_words: Mapping[str, str] | None = None
) -> Intercept | None:
    """否定 / 撤销 / 安防拦截。返回 None 表示可继续快路径。

    lexicon_words 为词库「否定与撤销」子库（说法→canonical：
    negation/undo），与代码内规则取并集，词库新增词条即时生效。
    裸「别」不做子串匹配（特别/分别误伤），仍由 _BIE_RE 紧跟动词判定。
    """
    normalized = normalize(text)
    if not normalized:
        return None
    # 媒体说法先豁免：把「取消静音」整体拿掉再查，避免误拦
    probe = normalized
    for phrase in _MEDIA_UNMUTE:
        probe = probe.replace(phrase, "")
    for word in _SECURITY_WORDS:
        if word in probe:
            return Intercept("security", word)
    if "撤防" in probe:
        return Intercept("security", "撤防")
    if not _SECURITY_SAFE_RE.search(probe):
        match = _SECURITY_STRUCT_RE.search(probe)
        if match:
            return Intercept("security", match.group(0))
    # 疑问/反问落慢路径：「开了吗/关了吗」不是指令
    if probe.endswith("了吗") or "了吗" in probe:
        return Intercept("negation", "了吗")
    for word in _UNDO_WORDS:
        if word in probe:
            return Intercept("undo", word)
    for word in _STRONG_NEGATION:
        if word in probe:
            return Intercept("negation", word)
    for word, canonical in sorted(
        (lexicon_words or {}).items(), key=lambda item: -len(item[0])
    ):
        if len(word) < 2 or word not in probe:
            continue
        if canonical == "undo":
            return Intercept("undo", word)
        if canonical == "negation":
            return Intercept("negation", word)
    match = _BIE_RE.search(probe)
    if match:
        return Intercept("negation", match.group(0))
    # 去掉「开不开」疑问成分后再查「不+动词」
    probe = _BU_QUESTION_RE.sub("", probe)
    match = _BU_RE.search(probe)
    if match:
        return Intercept("negation", match.group(0))
    return None


# ---------------------------------------------------------------------------
# 时间表达
# ---------------------------------------------------------------------------

# 定时解析器处理不了 / 语义会错的时间表达：必须落慢路径。
# - 明天/后天：解析器忽略日期偏移，会把「明天早上」定到今天早上；
# - 每天/每周：解析器只定一次，重复语义会丢；
# - 睡前/过会儿/晚点等模糊时点：解析器无此概念，退回立即执行即误触发；
# - 半小时后/三天后：解析器只认「数字+分钟/小时/秒」，这类会漏。
_UNSCHEDULABLE_WORDS = (
    "大后天", "后天", "明天", "明早", "明晚", "明晨",
    "每天", "每晚", "每周", "每月", "工作日", "周末",
    "睡前", "起床后", "起床时", "回家后", "到家后", "出门前", "离家前", "离开后",
    "过会儿", "过一会", "过一会儿", "等会儿", "等一会", "等一下", "等一等",
    "一会儿后", "稍后", "晚点", "晚些", "迟点", "迟些",
    "定时", "延时", "延迟", "预约",
)
_UNSCHEDULABLE_RE = re.compile(
    r"[0-9一二两三四五六七八九十百]+个?(?:天|周|个月)(?:后|之后|以后)"
)
# 相对延时：解析器可处理（数字+分钟/小时/秒+后）
_DELAY_RE = re.compile(
    r"(?:再过|过)?[0-9一二两三四五六七八九十]+个?(?:分钟|小时|秒)(?:后|之后|以后)"
)
# 绝对时刻：X点 / X点X分 / HH:MM，解析器可处理
_CLOCK_RE = re.compile(r"[0-9]{1,2}[:：][0-9]{2}")
_HOUR_RE = re.compile(r"([0-9一二两三四五六七八九十]+)点(?:[0-9一二两三四五六七八九十]+分)?")
# 时段词：解析器可处理（模糊时段）
_PERIOD_WORDS = (
    "凌晨", "清晨", "早晨", "早上", "上午", "中午", "午后",
    "下午", "傍晚", "晚上", "深夜", "夜里", "夜晚",
)
# 相对量形容词后的「一点」不是时刻（调亮一点/高一点）
_RELATIVE_BEFORE_YIDIAN = tuple("亮暗高低大小暖冷热凉快慢强弱")
# 场景名后缀：晚上模式/睡前场景 是名字，不是时间限定
_SCENE_SUFFIXES = ("模式", "场景")


def _is_scene_name_at(text: str, end: int) -> bool:
    return any(text[end:end + len(suffix)] == suffix for suffix in _SCENE_SUFFIXES)


def detect_time_markers(
    text: str, lexicon_words: Mapping[str, str] | None = None
) -> list[Intercept]:
    """检出时间表达。空列表表示无时间限定，可走立即执行层。

    返回的标记分两类：schedulable=True 的可先交定时解析器，
    解析成功则定时执行（不是立即执行）；只要有一个 schedulable=False，
    整句必须落慢路径。lexicon_words 为词库「时间限定」子库
    （说法→unschedulable/schedulable），与代码内规则取并集。
    """
    normalized = normalize(text)
    if not normalized:
        return []
    markers: list[Intercept] = []
    # 自动化/脚本名里常带时刻（22点关灯自动化），那是名字不是时间限定；
    # 只豁免时刻/时段类标记，明天/每天等日期类标记仍拦截。
    name_context = "自动化" in normalized or "脚本" in normalized

    for word in _UNSCHEDULABLE_WORDS:
        start = normalized.find(word)
        if start >= 0 and not _is_scene_name_at(normalized, start + len(word)):
            markers.append(Intercept("time", word, schedulable=False))
    match = _UNSCHEDULABLE_RE.search(normalized)
    if match:
        markers.append(Intercept("time", match.group(0), schedulable=False))
    seen = {marker.marker for marker in markers}
    for word, canonical in sorted(
        (lexicon_words or {}).items(), key=lambda item: -len(item[0])
    ):
        if len(word) < 2 or word in seen:
            continue
        start = normalized.find(word)
        if start < 0 or _is_scene_name_at(normalized, start + len(word)):
            continue
        # 词库旧标注把半小时后记为 unschedulable，定时层已支持，以代码为准
        if canonical == "unschedulable" and not re.fullmatch(
            r"(半个?小时|一刻钟)(?:后|之后|以后)", word
        ):
            markers.append(Intercept("time", word, schedulable=False))
            seen.add(word)
        elif canonical == "schedulable" and not name_context:
            markers.append(Intercept("time", word, schedulable=True))
            seen.add(word)

    match = _DELAY_RE.search(normalized)
    if match:
        markers.append(Intercept("time", match.group(0), schedulable=True))
    # 拉丁缩写延时（30m后/2h后）与时长（开灯5分钟）同样是时间限定
    match = re.search(r"[0-9]+\s*(?:min|sec|hr|[msh])(?:后|之后|以后)?",
                      normalized)
    if match:
        markers.append(Intercept("time", match.group(0), schedulable=True))
    match = re.search(r"[0-9一二两三四五六七八九十]+个?(?:分钟|小时|秒)",
                      normalized)
    if match and not any(m.marker == match.group(0) for m in markers):
        markers.append(Intercept("time", match.group(0), schedulable=True))
    match = re.search(r"(半个?小时|一刻钟)(?:后|之后|以后)", normalized)
    if match:
        markers.append(Intercept("time", match.group(0), schedulable=True))

    if not name_context:
        match = _CLOCK_RE.search(normalized)
        if match:
            markers.append(Intercept("time", match.group(0), schedulable=True))
        for match in _HOUR_RE.finditer(normalized):
            hour_text = match.group(1)
            if hour_text == "一":
                before = normalized[match.start() - 1] if match.start() > 0 else ""
                if before in _RELATIVE_BEFORE_YIDIAN:
                    continue  # 调亮一点
            markers.append(Intercept("time", match.group(0), schedulable=True))
            break
        for word in _PERIOD_WORDS:
            start = normalized.find(word)
            if start >= 0 and not _is_scene_name_at(normalized, start + len(word)):
                markers.append(Intercept("time", word, schedulable=True))
                break
    return markers
