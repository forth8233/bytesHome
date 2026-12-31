from __future__ import annotations

import hashlib
import math
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.fastpath.voice_lexicon import LexiconEntry

"""词库治理：加载时隔离垃圾条目 + 词库文件热更新检测。

纯模块，不改用户词库文件、不碰引擎：引擎接线时在加载 entries 后调用
filter_entries，只把 kept 交给解析层，quarantined 供日志/审计展示；
LexiconWatcher 由引擎按自己的节奏轮询 check()，拿到新 entries 再替换。

隔离规则（宁可隔离错一条垃圾，不可让它进快路径错执行）：
- 百分比数值绝对值 > 100（alias 含「百分之」/「%」/「％」）：亮度、音量、
  湿度等百分比量程上限就是 100，「百分之2000」这类相对调节/数值枚举
  垃圾一旦命中会把设备调到荒谬值。适用于一切带 numeric_value 的条目
  （increase/decrease/value/enum 等），不按子库放行。
- value 子库数值枚举异常：numeric_value >= 10000 或 < -100。正常属性
  数值（温度、亮度、档位……）远在此区间内，越界多半是枚举生成溢出。
- alias 为空（去空白后）或超长（> 40 字）：空 alias 无法命中只会污染
  索引，超长 alias 多半是整句误导入，命中即误触发。
- numeric_value 非有限值（NaN/inf）：比较恒假会绕过上面所有数值规则。
"""

MAX_ALIAS_LEN = 40
MAX_PERCENT_VALUE = 100.0
MAX_VALUE_NUMERIC = 10000.0
MIN_VALUE_NUMERIC = -100.0

_PERCENT_MARKERS = ("百分之", "%", "％")


@dataclass(frozen=True)
class QuarantinedEntry:
    """被隔离的条目及原因；可解包为 (entry, reason)。"""

    entry: LexiconEntry
    reason: str

    def __iter__(self) -> Iterator[Any]:
        yield self.entry
        yield self.reason


def _quarantine_reasons(entry: LexiconEntry) -> list[str]:
    reasons: list[str] = []
    alias = (entry.alias or "").strip()
    if not alias:
        reasons.append("alias 为空")
    elif len(alias) > MAX_ALIAS_LEN:
        reasons.append(f"alias 超长（{len(alias)} 字 > {MAX_ALIAS_LEN}）")

    numeric = entry.numeric_value
    if numeric is not None:
        if not math.isfinite(numeric):
            reasons.append(f"numeric_value 非有限值（{numeric}）")
        else:
            if abs(numeric) > MAX_PERCENT_VALUE and any(
                marker in alias for marker in _PERCENT_MARKERS
            ):
                reasons.append(
                    f"百分比数值越界（{numeric:g}，绝对值 > {MAX_PERCENT_VALUE:g}）"
                )
            if entry.lexicon == "value" and (
                numeric >= MAX_VALUE_NUMERIC or numeric < MIN_VALUE_NUMERIC
            ):
                reasons.append(
                    f"value 数值枚举异常（{numeric:g}，应在 "
                    f"[{MIN_VALUE_NUMERIC:g}, {MAX_VALUE_NUMERIC:g}) 内）"
                )
    return reasons


def filter_entries(
    entries: Iterable[LexiconEntry],
) -> tuple[list[LexiconEntry], list[QuarantinedEntry]]:
    """把 entries 分成 (kept, quarantined)，保持各自原有顺序。

    只在加载时过滤，不改词库文件、不改条目本身；一条命中多条规则时
    reason 合并记录，方便审计时一次看清。
    """
    kept: list[LexiconEntry] = []
    quarantined: list[QuarantinedEntry] = []
    for entry in entries:
        reasons = _quarantine_reasons(entry)
        if reasons:
            quarantined.append(QuarantinedEntry(entry, "；".join(reasons)))
        else:
            kept.append(entry)
    return kept, quarantined


# 文件签名：(mtime_ns, size, sha256)。sha 每轮都算，才能发现
# 「同大小、mtime 被还原」的内容替换；词库文件量级下读一遍的成本
# 可接受，轮询间隔由调用方控制。
_Signature = tuple[int, int, str]


class LexiconWatcher:
    """词库文件热更新检测：变了才重载，坏了保留旧版。

    构造时只记录当前文件签名作基线，不调用 loader（引擎已有初始
    entries，可经 initial_entries 交给 watcher 保管）；之后每轮
    check()：

    - 无变化 → 返回 None；
    - 有变化且 loader(path) 成功 → 更新基线与 self.entries，
      清除 last_error，返回新 entries；
    - 有变化但 loader 抛错（或返回 None，违反 loader 契约）→
      保留旧版 self.entries，记录 last_error，返回 None。同一份坏
      文件不重复重试（避免每轮轮询都重解析一遍坏文件），文件再变
      才再试——写入中途的半成品写完后签名会变，自然会重试；
    - 文件不存在（构造时或之后被删）→ 不抛，返回 None；文件重新
      出现算变化，会触发 loader。

    loader 接收 Path，返回 entries（任意序列，原样保管与返回）。
    """

    def __init__(
        self,
        path: str | Path,
        loader: Callable[[Path], Any],
        *,
        initial_entries: Any = None,
    ) -> None:
        self.path = Path(path)
        self._loader = loader
        self.entries = initial_entries
        self.last_error: str | None = None
        self._lock = threading.Lock()
        self._baseline: _Signature | None = self._signature()
        self._failed_signature: _Signature | None = None

    def _signature(self) -> _Signature | None:
        try:
            raw = self.path.read_bytes()
            stat = self.path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, hashlib.sha256(raw).hexdigest())

    def check(self) -> Any | None:
        with self._lock:
            signature = self._signature()
            if signature is None:
                # 文件不存在/不可读：保留旧版，不抛。基线不动，
                # 文件以新内容回来时签名不同，会触发重载。
                if self._baseline is not None:
                    self.last_error = f"词库文件不存在或不可读：{self.path}"
                return None
            if signature == self._baseline:
                self.last_error = None  # 文件已恢复成基线版本
                return None
            if signature == self._failed_signature:
                return None
            try:
                entries = self._loader(self.path)
                if entries is None:
                    raise ValueError("loader 返回 None，应返回 entries")
            except Exception as exc:  # loader 任意失败都保留旧版
                self._failed_signature = signature
                self.last_error = f"{type(exc).__name__}: {exc}"
                return None
            self._baseline = signature
            self._failed_signature = None
            self.entries = entries
            self.last_error = None
            return entries
