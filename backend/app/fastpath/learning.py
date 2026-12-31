"""快路径学习闭环的数据基础（块1）：未命中样本、分流 counters、候选规则。

云端数据分档（守则，改本文件前先读）：
- 本模块存的都是用户原话片段（miss 样本、候选规则 phrase），属对话原文，
  在云端数据分档里是禁止上传区：只存本机文件，永不上传云端，
  也不得拼进云端 LLM 的 prompt 做回流分析。
- 若将来要做云端分析，只能上传本地抽象后的聚合统计（如 counters 计数），
  且习惯类摘要属 L2b，默认不上传、需用户显式授权；本模块不提供任何上传路径。
- counters 只含计数与 reason 标签、不含原话，仍按本地-only 处理（默认最严）。

沉默不是同意：候选规则没有任何自动转正路径。hit_count 再高也只是 pending，
只有用户显式 confirm() 才转正；用户 reject() 后，系统再次 propose 同一说法
也不会把它悄悄改回 pending（显式决定优先于自动学习）。

实现取舍：
- 同步小文件 IO + 每实例一把 threading.Lock。miss 本就要走慢路径（秒级），
  本地追加一行 + stat 的开销可忽略；异步调用方若在意可用 asyncio.to_thread 包一层。
- 锁只保证单进程内安全；多进程同时写同一文件不在本块范围内（单写者假设）。
- 不打日志：原话不进日志，避免样本从日志侧漏出。
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

_MAX_TEXT_CHARS = 200
_MAX_REASON_CHARS = 100

# 连续数字串：手机号 11 位、身份证 15/18 位、银行卡 16~19 位都在此列。
# 家居指令里出现 11 位以上连续数字几乎不可能是正常说法，按疑似敏感处理。
_LONG_DIGITS_RE = re.compile(r"\d{11,}")
# 分组数字串，如银行卡 "6222 0212 3456 7890"、手机号 "138 1234 5678"、
# 身份证 "110101 19900101 1234"。日期 "2026-12-31" 总位数不足，不会误伤。
_GROUPED_DIGITS_RE = re.compile(r"\d+(?:[ \-]\d+)+")
_MOBILE_RE = re.compile(r"1[3-9]\d{9}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_SENSITIVE_KEYWORDS = ("密码", "验证码", "口令", "身份证", "银行卡", "信用卡",
                       "token", "api_key", "apikey", "secret", "手机号")
_CN_DIGIT_RUN_RE = re.compile(r"[零〇一二两三四五六七八九]{6,}")


def contains_sensitive(text: str) -> bool:
    """敏感判定：关键词 + 中文数字串 + 数字串样式。"""
    lowered = (text or "").lower()
    if any(word in lowered for word in _SENSITIVE_KEYWORDS):
        return True
    if _CN_DIGIT_RUN_RE.search(text or ""):
        return True
    return contains_sensitive_digits(text or "")


def actions_contain_sensitive(actions: Any, _depth: int = 0) -> bool:
    """递归扫描 actions 的键与字符串值。"""
    if _depth > 6:
        return True
    if isinstance(actions, dict):
        return any(contains_sensitive(str(k))
                   or actions_contain_sensitive(v, _depth + 1)
                   for k, v in actions.items())
    if isinstance(actions, (list, tuple)):
        return any(actions_contain_sensitive(v, _depth + 1) for v in actions)
    if isinstance(actions, str):
        return contains_sensitive(actions)
    return False


def contains_sensitive_digits(text: str) -> bool:
    """文本是否含疑似手机号/身份证/银行卡号样式的数字串。

    判定从严：宁可丢一条 miss 样本，也不把敏感数字落盘。
    """
    if _LONG_DIGITS_RE.search(text):
        return True
    for match in _GROUPED_DIGITS_RE.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) >= 15:  # 分组身份证/银行卡
            return True
        if len(digits) == 11 and _MOBILE_RE.fullmatch(digits):
            return True
        if len(digits) == 13 and digits.startswith("86") and _MOBILE_RE.fullmatch(digits[2:]):
            return True
    return False


def _atomic_write_text(path: Path, content: str) -> None:
    """同目录 tmp + os.replace 原子写，崩溃不留半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


class MissStore:
    """快路径未命中样本，本地 JSONL 落盘（一行一条）。

    轮转策略选「保留最近一半」而非 .1 文件：单文件严格封顶在
    max_bytes / max_records 内，不留第二份旧样本在磁盘上，
    recent() 也只需读一个文件。超限时把最旧的一半裁掉（原子重写），
    之后有半个容量的余量，不会每写一条就重写一次。
    """

    def __init__(
        self,
        path: str | Path,
        max_bytes: int = 1024 * 1024,
        max_records: int = 2000,
    ) -> None:
        if max_bytes <= 0 or max_records <= 0:
            raise ValueError("max_bytes / max_records 必须为正数")
        self._path = Path(path)
        self._max_bytes = max_bytes
        self._max_records = max_records
        self._lock = threading.Lock()
        self._count: int | None = None  # 缓存行数，首次 record 时扫描建立

    def record(self, text: str, reason: str, member_id: Any = None) -> bool:
        """记录一条未命中样本。返回是否落盘。

        文本截断 200 字；含疑似敏感数字串时整条丢弃（不脱敏——
        脱敏有残留风险，且这类样本对学习规则价值低），返回 False。
        """
        cleaned = (text or "").strip()[:_MAX_TEXT_CHARS]
        if not cleaned or contains_sensitive(cleaned):
            return False
        entry = {
            "ts": _now_iso(),
            "text": cleaned,
            "reason": str(reason)[:_MAX_REASON_CHARS],
            "member_id": member_id if isinstance(member_id, (int, type(None))) else str(member_id)[:64],
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            if self._count is None:
                self._count = self._scan_count()
            else:
                self._count += 1
            if self._count > self._max_records or self._path.stat().st_size > self._max_bytes:
                self._trim_locked()
        return True

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """读回最近 limit 条，按时间正序（旧→新）。文件不存在返回 []，
        损坏行（崩溃留下的半截行）跳过不抛。"""
        if limit <= 0:
            return []
        with self._lock:
            lines = self._read_lines()
        entries: list[dict[str, Any]] = []
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                entries.append(item)
        return entries[-limit:]

    # -- 内部 -------------------------------------------------------------

    def _read_lines(self) -> list[str]:
        try:
            return self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []

    def _scan_count(self) -> int:
        return len(self._read_lines())

    def _trim_locked(self) -> None:
        """裁到半个容量：从最新往旧保留，直到字节/条数任一触到半限。"""
        lines = self._read_lines()
        byte_budget = self._max_bytes // 2
        record_budget = max(1, self._max_records // 2)
        kept: list[str] = []
        total = 0
        for line in reversed(lines):
            size = len(line.encode("utf-8")) + 1
            if kept and (total + size > byte_budget or len(kept) >= record_budget):
                break
            if not kept and size > self._max_bytes:
                break  # 单条就超硬上限：容量上限优先，整文件清空
            kept.append(line)
            total += size
        kept.reverse()
        _atomic_write_text(self._path, "".join(line + "\n" for line in kept))
        self._count = len(kept)


class CounterStore:
    """分流 counters 持久化（JSON，原子写）。

    load() 返回整个 payload：{"counters": {...}, "fallback_reasons": {...},
    "updated_at": ...}，调用方据此恢复两组计数。
    文件不存在或损坏时返回 {}，不抛——counters 是可重建的统计，
    不能因为一个坏文件拖垮快路径启动。
    """

    def __init__(self, path: str | Path, min_interval_seconds: float = 0.0) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._min_interval = min_interval_seconds
        self._last_save = 0.0
        self._dirty = False

    def load(self) -> dict[str, Any]:
        with self._lock:
            try:
                payload = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
        if not isinstance(payload, dict):
            return {}
        for key in ("counters", "fallback_reasons"):
            if not isinstance(payload.get(key), dict):
                payload[key] = {}
        return payload

    def save(
        self,
        counters: Mapping[str, int],
        fallback_reasons: Mapping[str, int] | None = None,
        *,
        force: bool = False,
    ) -> None:
        # 节流落盘：高频 route 不每条都写文件；force 时立即写
        import time as _time

        now = _time.monotonic()
        if not force and now - self._last_save < self._min_interval:
            self._dirty = True
            return
        self._last_save = now
        self._dirty = False
        payload = {
            "counters": {str(k): int(v) for k, v in counters.items()},
            "fallback_reasons": {str(k): int(v) for k, v in (fallback_reasons or {}).items()},
            "updated_at": _now_iso(),
        }
        with self._lock:
            _atomic_write_json(self._path, payload)


def r_member(rule: dict[str, Any]) -> int | None:
    value = rule.get("member_id")
    return value if isinstance(value, int) else None


class CandidateRuleStore:
    """慢路径成功指令回流的候选规则（JSON，原子写）。

    状态机：pending --confirm()--> confirmed；pending --reject()--> rejected。
    沉默不是同意：没有任何自动转正路径，hit_count 再高也保持 pending，
    只有用户显式 confirm() 才转正。已 confirmed/rejected 的规则，
    再次 propose 只累加 hit_count，不改状态、不改 actions——
    显式决定不被自动学习悄悄推翻；pending 期间再次 propose 则更新
    actions/source 为最新一次（用户审的应是最新版本）。
    """

    _STATUSES = ("pending", "confirmed", "rejected")

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._rules: list[dict[str, Any]] = self._load()

    def propose(
        self,
        phrase: str,
        actions: list[dict[str, Any]],
        source: str = "slow_path",
        member_id: int | None = None,
    ) -> dict[str, Any]:
        """提出/累加一条候选规则，返回规则的副本。

        同 phrase（去首尾空白、合并内部空白后比较）去重，hit_count +1。
        phrase 为空、含疑似敏感数字、actions 非 list[dict] 或不可 JSON
        序列化时抛 ValueError——这类说法不该进学习闭环。
        """
        cleaned = " ".join((phrase or "").split())[:_MAX_TEXT_CHARS]
        if not cleaned:
            raise ValueError("phrase 不能为空")
        if contains_sensitive(cleaned) or actions_contain_sensitive(actions):
            raise ValueError("phrase/actions 含疑似敏感内容，不进候选规则")
        # actions 校验：规范化 + 高风险不进候选（确认后也不能直执行）
        from app.safety.guard import action_risk, normalize_action

        for _action in actions if isinstance(actions, list) else []:
            _norm, _err = normalize_action(_action)
            if _err or _norm is None:
                raise ValueError(f"actions 校验失败：{_err}")
            if action_risk(_norm["domain"], _norm["service"],
                           _norm["entity_id"]) == "high":
                raise ValueError("高风险动作不进候选规则")
        if not isinstance(actions, list) or not actions or not all(
            isinstance(a, dict) for a in actions
        ):
            raise ValueError("actions 必须是非空 list[dict]")
        try:
            json.dumps(actions, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("actions 必须可 JSON 序列化") from exc

        with self._lock:
            rule = self._find_locked(cleaned, member_id)
            if rule is None:
                rule = {
                    "phrase": cleaned,
                    "actions": copy.deepcopy(actions),
                    "source": str(source)[:_MAX_REASON_CHARS],
                    "created_at": _now_iso(),
                    "updated_at": _now_iso(),
                    "hit_count": 1,
                    "status": "pending",
                    "member_id": member_id,
                }
                self._rules.append(rule)
            else:
                rule["hit_count"] = int(rule.get("hit_count", 0)) + 1
                rule["updated_at"] = _now_iso()
                if rule["status"] == "pending":
                    rule["actions"] = copy.deepcopy(actions)
                    rule["source"] = str(source)[:_MAX_REASON_CHARS]
                # confirmed/rejected：状态与 actions 冻结，只累加证据计数。
            if len(self._rules) > 500:
                # 容量上限：先裁最旧 rejected，再裁最旧 pending
                for _status in ("rejected", "pending"):
                    while len(self._rules) > 500:
                        _idx = next((i for i, r in enumerate(self._rules)
                                     if r.get("status") == _status), None)
                        if _idx is None:
                            break
                        self._rules.pop(_idx)
            self._save_locked()
            return copy.deepcopy(rule)

    def list_pending(self) -> list[dict[str, Any]]:
        """待用户审的候选，按 hit_count 降序（最常出现的先审），同数按创建时间。"""
        with self._lock:
            pending = [r for r in self._rules if r["status"] == "pending"]
        pending.sort(key=lambda r: (-int(r.get("hit_count", 0)), r.get("created_at", "")))
        return copy.deepcopy(pending)

    def confirm(self, phrase: str, member_id: int | None = None) -> bool:
        """用户显式确认才转正。找不到返回 False；已 confirmed 幂等返回 True。
        member_id 给定时只确认该成员作用域规则；None 为管理员确认任意一条。"""
        return self._set_status(phrase, "confirmed", member_id)

    def reject(self, phrase: str, member_id: int | None = None) -> bool:
        """用户显式拒绝。找不到返回 False；已 rejected 幂等返回 True。"""
        return self._set_status(phrase, "rejected", member_id)

    def confirmed_rules(self, member_id: int | None = None) -> list[dict[str, Any]]:
        """已确认规则。member 作用域：只返回本人规则 + 历史共享规则
        （member_id=None 的存量规则视为管理员确认的共享规则）。"""
        with self._lock:
            confirmed = [r for r in self._rules if r["status"] == "confirmed"
                         and (member_id is None
                              or r.get("member_id") in (None, member_id))]
        return copy.deepcopy(confirmed)

    # -- 内部 -------------------------------------------------------------

    def _set_status(self, phrase: str, status: str,
                    member_id: int | None = None) -> bool:
        cleaned = " ".join((phrase or "").split())
        with self._lock:
            rule = self._find_locked(cleaned, member_id,
                                     match_any=member_id is None)
            if rule is None:
                return False
            if rule["status"] != status:
                rule["status"] = status
                rule["updated_at"] = _now_iso()
                self._save_locked()
            return True

    def _find_locked(self, phrase: str,
                     member_id: int | None = None,
                     match_any: bool = False) -> dict[str, Any] | None:
        for rule in self._rules:
            if rule.get("phrase") == phrase and \
                    (match_any or r_member(rule) == member_id):
                return rule
        return None

    def _load(self) -> list[dict[str, Any]]:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            # 损坏文件里可能有用户已确认的规则：先改名留证再空启动，
            # 不能静默覆盖掉。留证失败也不阻塞启动。
            try:
                os.replace(self._path, self._path.with_name(self._path.name + ".corrupt"))
            except OSError:
                pass
            return []
        rules = payload.get("rules") if isinstance(payload, dict) else None
        if not isinstance(rules, list):
            return []
        return [
            r
            for r in rules
            if isinstance(r, dict)
            and isinstance(r.get("phrase"), str)
            and isinstance(r.get("actions"), list)
            and r.get("status") in self._STATUSES
        ]

    def _save_locked(self) -> None:
        _atomic_write_json(self._path, {"version": 1, "rules": self._rules})
