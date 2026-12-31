"""快路径短时上下文与指代改写（纯模块，无 IO、无全局状态）。

用途：上一条指令命中某实体后，把「把它关掉」「再调高一点」这类承接说法
改写成带实体名的完整指令，再交回快路径语法解析；改写不了的一律返回
None，落慢路径，绝不猜。

约定：
- 时间统一用 monotonic 秒（float）。``updated_at`` 与各函数的 ``now``
  都可注入，便于测试；不注入时取 ``time.monotonic()``。
- 上下文按 (member_id, session_id) 隔离：不同成员、不同会话互不可见。
- ``resolve_reference`` 默认不查过期（假定 ctx 来自 ``ContextStore.get``，
  已做过期检查）；直接传入 ctx 时可同时传 ``now`` 启用过期检查。
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field, replace

DEFAULT_TTL_SECONDS = 300.0

# 指代词，长词优先匹配（刚才那个 > 那个）。「上一个/刚才的」是实测高频说法
# （关上一个/关闭刚才的），必须覆盖，否则整句落慢路径。
PRONOUNS = (
    "刚才的那个",
    "刚才的这个",
    "刚才那个",
    "刚才这个",
    "上一个",
    "前一个",
    "刚才的",
    "这个",
    "那个",
    "上个",
    "它",
)

# 「再来一次」类是重放上一动作，不在此处理（需 last_action 重放逻辑）。
_REPLAY_RE = re.compile(
    r"^(?:再来一次|再来一遍|重复一次|重复一遍|再执行一次|和刚才一样|跟刚才一样|照刚才那样|按刚才的来)$"
)

# 多设备/并列说法不改写，落慢路径。
_MULTI_WORDS = ("和", "、", "然后", "同时", "顺便", "一起")

# 简单开关动词：改写成「动词+实体名」，如 把它关掉 -> 关掉客厅空调。
_ON_OFF_VERBS = ("关掉", "关闭", "关上", "熄灭", "打开", "开启", "启动", "拉开", "关", "开")
# 媒体类确切动作动词：同样「动词+实体名」。
_ACTION_VERBS = ("取消静音", "暂停", "停止", "静音", "播放", "锁上", "上锁", "解锁")
# 了字形/单字开关说法归一到标准动词：把它关了 -> 关掉{entity_name}；
# 单字「关{entity}」会被文法误读成相对调暗，必须归一成「关掉{entity}」。
_VERB_ALIASES = {"关了": "关掉", "开了": "打开", "关": "关掉", "开": "打开"}
# 设值类谓语前缀：改写成「实体名+谓语」，如 客厅空调调到26度。
_SET_PREFIXES = ("设置到", "设置成", "调到", "调至", "设为", "设成", "调成", "改成")
# 属性词 + 设值/相对调节，如 音量调高一点、亮度调到50%。
_ATTRIBUTES = ("温度", "亮度", "音量", "风速")
_MODES = ("制冷", "制热", "除湿", "送风", "自动")
# 状态/温度查询谓语，如 它开着吗 -> 客厅空调开着吗。
_QUERY_PREDICATES = (
    "开着吗",
    "关着吗",
    "开了吗",
    "关了吗",
    "开着没",
    "关着没",
    "多少度",
    "几度",
    "状态怎么样",
    "状态如何",
    "状态",
)
_RELATIVE_RE = re.compile(
    r"^(?:调|开|关)?(?:高|低|亮|暗|大|小|热|冷|暖|凉)(?:一点|一些|点)?$"
    r"|^(?:开|关)(?:一点|一些|点)$"
)
# 无指代词的相对调节（隐含指代上一实体）：再调高一点 / 调高一点 / 再亮一点。
_BARE_RELATIVE_RE = re.compile(
    r"^(?:再调|调)(?:高|低|亮|暗|大|小|热|冷|暖|凉)(?:一点|一些|点)?$"
    r"|^再(?:高|低|亮|暗|大|小|热|冷|暖|凉)(?:一点|一些|点)$"
    r"|^再(?:开|关)(?:大|小)?(?:一点|一些|点)$"
)

# 指代词后可跟的品类词（这个灯关掉），须与 ctx.domain 一致才改写。
_DOMAIN_NOUNS: dict[str, tuple[str, ...]] = {
    "light": ("灯光", "灯"),
    "climate": ("空调", "地暖", "暖气"),
    "cover": ("窗帘", "卷帘", "百叶窗"),
    "media_player": ("电视", "音箱", "音响"),
    "fan": ("风扇", "电扇"),
    "humidifier": ("加湿器",),
    "switch": ("开关", "插座"),
    "lock": ("门锁", "锁"),
    "vacuum": ("扫地机器人",),
}
_ALL_DOMAIN_NOUNS = tuple(
    sorted({noun for nouns in _DOMAIN_NOUNS.values() for noun in nouns}, key=len, reverse=True)
)

_LEADING_FILLERS = ("请帮我", "帮我", "麻烦你", "麻烦", "请")
_TRAILING_FILLERS = ("一下", "吧", "呢", "啊", "呀", "嘛")


@dataclass
class ShortContext:
    """一条短时上下文：某成员在某会话里最近命中的实体与动作。"""

    member_id: str
    session_id: str
    entity_id: str
    entity_name: str
    domain: str | None = None
    area_id: str | None = None
    area_name: str | None = None
    last_action: dict = field(default_factory=dict)
    channel: str = ""
    entity_ids: list = field(default_factory=list)
    updated_at: float = field(default_factory=time.monotonic)
    ttl_seconds: float = DEFAULT_TTL_SECONDS

    @property
    def key(self) -> tuple[str, str]:
        return (self.member_id, self.session_id)

    def is_expired(self, now: float | None = None) -> bool:
        """age >= ttl 即过期；ttl<=0 视为立即过期。"""
        current = time.monotonic() if now is None else now
        return current - self.updated_at >= self.ttl_seconds

    def touch(self, now: float | None = None) -> None:
        self.updated_at = time.monotonic() if now is None else now

    def copy(self) -> "ShortContext":
        return replace(self, last_action=dict(self.last_action))


class ContextStore:
    """按 (member_id, session_id) 隔离的短时上下文存储（进程内、线程安全）。

    remember/get 都做防御性拷贝：外部改动传入/取出的对象不影响库内状态。
    """

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], ShortContext] = {}
        self._lock = threading.Lock()

    def remember(self, ctx: ShortContext, now: float | None = None) -> ShortContext:
        """存入（覆盖同 key 旧值）；传 now 时以 now 为 updated_at。返回存入的拷贝。"""
        stored = ctx.copy()
        if now is not None:
            stored.updated_at = now
        with self._lock:
            self._items[stored.key] = stored
            if len(self._items) > 1000:
                expired = [k for k, v in self._items.items() if v.is_expired()]
                for k in expired:
                    del self._items[k]
                while len(self._items) > 1000:
                    oldest = min(self._items,
                                 key=lambda k: self._items[k].updated_at)
                    del self._items[oldest]
        return stored.copy()

    def get(
        self, member_id: str, session_id: str, now: float | None = None
    ) -> ShortContext | None:
        """取上下文；不存在或已过期返回 None，过期条目同时清除。"""
        key = (member_id, session_id)
        with self._lock:
            ctx = self._items.get(key)
            if ctx is None:
                return None
            if ctx.is_expired(now):
                del self._items[key]
                return None
            return ctx.copy()

    def get_member_latest(
        self, member_id: str, now: float | None = None,
        channel: str | None = None,
    ) -> ShortContext | None:
        """取该成员任意会话里最近一条未过期上下文。

        Web 前端新建对话、渠道切换等会让 session_id 变化，严格按会话隔离
        会导致「刚打开筒灯，关掉它」接不上；同成员跨会话回退到最近一条，
        仍不跨成员。TTL 过期不回退。
        """
        with self._lock:
            candidates = [
                ctx
                for (member, _session), ctx in self._items.items()
                if member == member_id and not ctx.is_expired(now)
                and (channel is None or ctx.channel == channel)
            ]
            if not candidates:
                return None
            return max(candidates, key=lambda ctx: ctx.updated_at).copy()

    def clear(
        self, member_id: str | None = None, session_id: str | None = None
    ) -> int:
        """清除并返回条数：都不传清全部；只传 member 清该成员全部会话；
        只传 session 清各成员的该会话；都传清单条。"""
        with self._lock:
            keys = [
                key
                for key in self._items
                if (member_id is None or key[0] == member_id)
                and (session_id is None or key[1] == session_id)
            ]
            for key in keys:
                del self._items[key]
            return len(keys)

    def prune(self, now: float | None = None) -> int:
        """清除全部过期条目，返回清除条数。"""
        with self._lock:
            keys = [key for key, ctx in self._items.items() if ctx.is_expired(now)]
            for key in keys:
                del self._items[key]
            return len(keys)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def _clean(text: str) -> str:
    """去空白与首尾标点/口语填充词；不做中文数字转换（交给 normalize）。"""
    cleaned = re.sub(r"[\s,，。.!！?？、;；:：\"'“”‘’~～…]+", "", text or "")
    changed = True
    while changed:
        changed = False
        for filler in _LEADING_FILLERS:
            if cleaned.startswith(filler) and len(cleaned) > len(filler):
                cleaned = cleaned[len(filler) :]
                changed = True
        for filler in _TRAILING_FILLERS:
            if cleaned.endswith(filler) and len(cleaned) > len(filler):
                cleaned = cleaned[: -len(filler)]
                changed = True
    return cleaned


def _rewrite_predicate(entity_name: str, predicate: str) -> str | None:
    """把指代词后的谓语拼到实体名上；不认识的谓语返回 None。"""
    if not predicate:
        return None
    if predicate in _VERB_ALIASES:
        return f"{_VERB_ALIASES[predicate]}{entity_name}"
    if predicate in _ON_OFF_VERBS or predicate in _ACTION_VERBS:
        return f"{_VERB_ALIASES.get(predicate, predicate)}{entity_name}"
    if predicate == "继续播放":
        return f"{entity_name}{predicate}"
    for prefix in _SET_PREFIXES:
        if predicate.startswith(prefix) and len(predicate) > len(prefix):
            return f"{entity_name}{predicate}"
    if _RELATIVE_RE.match(predicate):
        return f"{entity_name}{predicate}"
    for attribute in _ATTRIBUTES:
        if predicate.startswith(attribute):
            rest = predicate[len(attribute) :]
            if rest and (
                _RELATIVE_RE.match(rest)
                or any(
                    rest.startswith(prefix) and len(rest) > len(prefix)
                    for prefix in _SET_PREFIXES
                )
            ):
                return f"{entity_name}{predicate}"
            return None
    mode = predicate[: -len("模式")] if predicate.endswith("模式") else predicate
    if mode in _MODES:
        return f"{entity_name}{predicate}"
    query = predicate
    for prefix in ("现在", "当前"):
        if query.startswith(prefix):
            query = query[len(prefix) :]
    if query in _QUERY_PREDICATES:
        return f"{entity_name}{predicate}"
    return None


def _strip_domain_noun(rest: str, ctx: ShortContext) -> str | None:
    """rest 以品类词开头时：与 ctx.domain 一致则剥掉，不一致返回 None（不改写）；
    不以品类词开头则原样返回。"""
    if rest in _ON_OFF_VERBS or rest in _ACTION_VERBS or rest in _VERB_ALIASES:
        return rest
    for noun in _ALL_DOMAIN_NOUNS:
        if rest.startswith(noun):
            if noun in _DOMAIN_NOUNS.get(ctx.domain or "", ()):
                return rest[len(noun) :]
            return None
    return rest


def resolve_reference(
    text: str, ctx: ShortContext | None, now: float | None = None
) -> str | None:
    """把承接说法改写成完整指令；无上下文/无指代/不认识一律 None（落慢路径）。

    支持三类：
    - 把字句：把它关掉 -> 关掉{entity_name}；把它调到26度 -> {entity_name}调到26度
    - 指代词作主语/宾语：那个关掉、关掉它、刚才那个调高一点、这个灯关掉
    - 无指代词的相对调节：再调高一点 -> {entity_name}调高一点；再亮一点同理

    「再来一次」类重放说法不在此处理，返回 None。
    传 now 时额外检查 ctx 是否过期（过期返回 None）；不传则假定 ctx
    已经过 ContextStore.get 的过期检查。
    """
    if ctx is None or not ctx.entity_name:
        return None
    if now is not None and ctx.is_expired(now):
        return None
    cleaned = _clean(text)
    if not cleaned or _REPLAY_RE.match(cleaned):
        return None
    if any(word in cleaned for word in _MULTI_WORDS) or "、" in (text or ""):
        return None
    # 句子里已出现实体名，说明指代对象另有所指，不改写。
    if ctx.entity_name in cleaned:
        return None

    # 无指代词的相对调节：去掉「再」后拼实体名。
    if _BARE_RELATIVE_RE.match(cleaned):
        predicate = cleaned[1:] if cleaned.startswith("再") else cleaned
        return f"{ctx.entity_name}{predicate}"

    body = cleaned
    # 再把它关掉 / 再关掉它：剥掉句首「再」后按指代句处理。
    if body.startswith("再") and any(pronoun in body[1:] for pronoun in PRONOUNS):
        body = body[1:]

    for pronoun in PRONOUNS:
        # 把{指代}[品类词]{谓语}
        if body.startswith(f"把{pronoun}"):
            rest = _strip_domain_noun(body[len(pronoun) + 1 :], ctx)
            return None if rest is None else _rewrite_predicate(ctx.entity_name, rest)
        # {指代}[品类词]{谓语}
        if body.startswith(pronoun):
            rest = _strip_domain_noun(body[len(pronoun) :], ctx)
            return None if rest is None else _rewrite_predicate(ctx.entity_name, rest)
        # {动词}{指代}，如 关掉它 / 打开这个
        if body.endswith(pronoun):
            verb = body[: -len(pronoun)]
            verb = _VERB_ALIASES.get(verb, verb)
            if verb in _ON_OFF_VERBS or verb in _ACTION_VERBS:
                return f"{verb}{ctx.entity_name}"
            return None
    return None


def reference_verb(text: str) -> str | None:
    """提取简单开关指代句的动词（关掉它/关闭刚才那个/把它关掉/那个关掉）。

    供改写文本解析失败时按 entity_id 直达执行的兜底：只认确切的
    开关动词 + 指代词组合，其余（设值/相对调节/查询）返回 None，
    仍走改写解析路径，不在此猜。
    """
    cleaned = _clean(text)
    if not cleaned or _REPLAY_RE.match(cleaned):
        return None
    if any(word in cleaned for word in _MULTI_WORDS):
        return None
    body = cleaned
    if body.startswith("再") and any(pronoun in body[1:] for pronoun in PRONOUNS):
        body = body[1:]
    for pronoun in PRONOUNS:
        if body.startswith(f"把{pronoun}"):
            verb = body[len(pronoun) + 1 :]
            verb = _VERB_ALIASES.get(verb, verb)
            return verb if verb in _ON_OFF_VERBS else None
        if body.startswith(pronoun):
            verb = body[len(pronoun) :]
            verb = _VERB_ALIASES.get(verb, verb)
            return verb if verb in _ON_OFF_VERBS else None
        if body.endswith(pronoun):
            verb = body[: -len(pronoun)]
            verb = _VERB_ALIASES.get(verb, verb)
            return verb if verb in _ON_OFF_VERBS else None
    return None
