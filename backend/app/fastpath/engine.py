from __future__ import annotations

import asyncio
import fnmatch
import json
import re
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import select

from app.db.models import (
    EntityAlias,
    IntentRule,
    Member,
    MemberEntityPermission,
    ScheduledTask,
    VoiceDeviceProfile,
    VoiceGroupList,
    VoiceLexiconEntry,
)
from app.fastpath.capabilities import FUNCTION_LABELS, build_capability
from app.fastpath.entities import AliasRecord, EntityRef, EntityResolver, Resolution
from app.fastpath.emotional import (
    EmotionalFeeling,
    build_emotional_actions,
    emotional_hint,
    match_emotional,
)
from app.fastpath.asr import correct as asr_correct
from app.fastpath.context import ContextStore, ShortContext, reference_verb, resolve_reference
from app.fastpath.disambiguation import confidence_for, rank_candidates
from app.fastpath.expand import AggregateQuery, detect_aggregate, is_inert_clause, split_clauses
from app.fastpath.grammar import (
    UNIT_BY_DOMAIN,
    ParsedIntent,
    parse_choice,
    parse_intent,
    strip_domain_words,
)
from app.fastpath.learning import CandidateRuleStore, CounterStore, MissStore
from app.fastpath.lexicon_governance import filter_entries
from app.fastpath.intercept import detect_negation, detect_time_markers
from app.fastpath.normalize import normalize
from app.fastpath.schedule import ScheduleSpec, parse_schedule
from app.fastpath.rules import SceneRule, match_scene, scene_from_row
from app.fastpath.voice import VoiceLexicon, VoiceParser, VoiceResult
from app.fastpath.voice_lexicon import LexiconEntry
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

DEFAULT_FAST_PATH = {
    "enabled": True,
    "state_max_age_seconds": 60,
    "session_entity_ttl_seconds": 120,
    "max_candidates": 3,
    "member_rate_limit_per_minute": 30,
    "voice_enabled": True,
    "voice_max_group_actions": 50,
    "voice_default_steps": {},
    "voice_terminal_floor_id": "",
    "voice_terminal_area_id": "",
}

SESSION_REFS = {"就是它", "这个", "它", "再关一次", "再开一次", "再来一次"}

_STATE_LABELS = {
    "on": "开着",
    "off": "关着",
    "open": "开着",
    "closed": "关着",
    "unavailable": "不可用",
    "unknown": "状态未知",
}

_OFF_SERVICES = {"turn_off", "close_cover", "lock"}
_ON_SERVICES = {"turn_on", "open_cover", "unlock"}


def re_split_multi(body: str) -> list[str]:
    return re.split(r"[和与、]", body)


def _json_list(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _json_dict(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass
class RouteResult:
    status: str
    reply: str
    rule_id: int | None = None
    latency_ms: int = 0
    actions: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    proposal: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    hint: dict[str, Any] | None = None
    confidence: float = 0.0
    side_effect: bool = False  # 已产生设备/提案/定时副作用，失败不得回退慢路径重执行

    def as_dict(self) -> dict[str, Any]:
        return {
            "route": "fast_path",
            "route_status": self.status,
            "rule_id": self.rule_id,
            "latency_ms": self.latency_ms,
            "reply": self.reply,
            "tool_results": self.tool_results,
            "proposal": self.proposal,
            "candidates": self.candidates,
            "confidence": self.confidence,
            "side_effect": self.side_effect,
        }


@dataclass
class ClausePlan:
    """组合指令单个分句的规划结果（只规划、不执行）。

    kind 为意图类型标注（开关/数值调节/媒体/场景/感受/查询/多设备），
    summary 为逐项汇总用的一句结果；查询分句 actions 为空、is_query=True。
    """

    clause: str
    kind: str
    summary: str
    actions: list[dict[str, Any]] = field(default_factory=list)
    entities: list[EntityRef] = field(default_factory=list)
    is_query: bool = False
    room_source: str = ""  # 房间推断来源 terminal/occupancy/context
    room_name: str = ""
    op: str = ""


@dataclass
class _ClauseOutcome:
    plan: ClausePlan | None = None
    # blocked=否定/时间/安防拦截 unresolved=解析不全/歧义 inert=口语填充
    # pure_time=纯时间前缀（「5分钟后，关灯」单指令的时间部分）
    failure: str = ""


class FastPathEngine:
    """确定性快路径：规则与别名匹配，不调用 LLM，动作仍经 ActionGuard。"""

    def __init__(
        self,
        *,
        session_factory,
        config,
        adapter,
        guard,
        proposals,
        sse=None,
    ) -> None:
        self._session_factory = session_factory
        self._config = config
        self._adapter = adapter
        self._guard = guard
        self._proposals = proposals
        self._sse = sse
        self._aliases: list[AliasRecord] = []
        self._rules: list[SceneRule] = []
        self._voice: VoiceParser | None = None
        self._voice_entries = 0
        self._pending: dict[tuple[int, int], dict[str, Any]] = {}
        self._last: dict[tuple[int, int], dict[str, Any]] = {}
        self._last_voice: dict[tuple[int, int], dict[str, Any]] = {}
        self._rate: dict[int, deque[float]] = {}
        self._last_executed: dict[tuple[int, int], dict[str, Any]] = {}
        self._counters: Counter[str] = Counter()
        self._latencies: deque[int] = deque(maxlen=200)
        self._rule_hits: Counter[str] = Counter()
        self._fallback_reasons: Counter[str] = Counter()
        self._context = ContextStore()
        self._usage: Counter[str] = Counter()
        self._learning_dir: str | None = None
        self._miss_store: MissStore | None = None
        self._counter_store: CounterStore | None = None
        self._candidate_store: CandidateRuleStore | None = None
        self._quarantined_entries = 0
        self._route_locks: dict[tuple[int, int], asyncio.Lock] = {}
        from app.fastpath.lexicon_governance import LexiconWatcher
        from app.fastpath.voice_import import SEED_PATH, load_seed_entries

        self._lexicon_watcher = LexiconWatcher(
            SEED_PATH, lambda path: load_seed_entries(path))
        self._lexicon_check_at = 0.0

    def _prune_state(self, cap: int = 1000) -> None:
        """状态无界增长防护：过期先清，仍超上限按插入序淘汰最旧。"""
        now = time.monotonic()
        for store in (self._pending, self._last, self._last_voice,
                      self._last_executed):
            expired = [k for k, v in store.items()
                       if isinstance(v, dict) and v.get("expires", now + 1) < now]
            for k in expired:
                store.pop(k, None)
            while len(store) > cap:
                store.pop(next(iter(store)), None)
        while len(self._rate) > cap:
            self._rate.pop(next(iter(self._rate)), None)

    async def _maybe_reload_lexicon(self) -> None:
        """LexiconWatcher 接线：种子词库文件变化时重新 seed + reload（节流）。"""
        now = time.monotonic()
        if now - self._lexicon_check_at < 30:
            return
        self._lexicon_check_at = now
        try:
            changed = await asyncio.to_thread(self._lexicon_watcher.check)
        except Exception:  # noqa: BLE001
            logger.exception("fast_path.lexicon_watch_failed")
            return
        if changed is None:
            return
        try:
            from app.fastpath.voice_import import seed_pdf_entries

            async with self._session_factory() as session:
                await seed_pdf_entries(session)
                await session.commit()
            await self.reload()
        except Exception:  # noqa: BLE001 - 热更新失败保留旧版
            logger.exception("fast_path.lexicon_hot_reload_failed")

    async def reload(self) -> None:
        async with self._session_factory() as session:
            alias_rows = (
                await session.scalars(select(EntityAlias).order_by(EntityAlias.id))
            ).all()
            rule_rows = (
                await session.scalars(
                    select(IntentRule)
                    .where(IntentRule.kind == "scene", IntentRule.enabled.is_(True))
                    .order_by(IntentRule.priority.desc(), IntentRule.id)
                )
            ).all()
            voice_rows = (
                await session.scalars(
                    select(VoiceLexiconEntry)
                    .where(VoiceLexiconEntry.enabled.is_(True))
                    .order_by(VoiceLexiconEntry.id)
                )
            ).all()
            profile_rows = (
                await session.scalars(
                    select(VoiceDeviceProfile).where(
                        VoiceDeviceProfile.enabled.is_(True)
                    )
                )
            ).all()
            group_rows = (
                await session.scalars(
                    select(VoiceGroupList)
                    .where(VoiceGroupList.enabled.is_(True))
                    .order_by(VoiceGroupList.id)
                )
            ).all()
        new_aliases = [
            AliasRecord(
                entity_id=row.entity_id,
                alias=row.alias,
                display_name=row.display_name,
                area_id=row.area_id,
                domain=row.domain or row.entity_id.split(".", 1)[0],
                can_control=row.can_control,
            )
            for row in alias_rows
        ]
        rules: list[SceneRule] = []
        for row in rule_rows:
            rule = scene_from_row(row)
            if rule is not None:
                rules.append(rule)
        # 原子替换：全部构建成功后一次切换，构建失败保留旧快照
        old_aliases = self._aliases
        self._aliases = new_aliases
        try:
            self._reload_voice(voice_rows, profile_rows, group_rows)
        except Exception:
            self._aliases = old_aliases
            raise
        self._rules = rules
        logger.info(
            "fast_path.reloaded",
            aliases=len(self._aliases),
            rules=len(self._rules),
            voice_entries=self._voice_entries,
        )

    def _reload_voice(self, rows, profile_rows, group_rows=()) -> None:
        if not rows:
            self._voice = None
            self._voice_entries = 0
            return
        entries = [
            LexiconEntry(
                lexicon=row.lexicon,
                term=row.term or "",
                canonical=row.canonical or "",
                alias=row.alias,
                functions=tuple(_json_list(row.functions_json)),
                unit=row.unit or "",
                numeric_value=row.numeric_value,
                entry_type=row.entry_type,
                source=row.source or "xlsx",
            )
            for row in rows
        ]
        profiles: dict[str, dict[str, Any]] = {}
        for row in profile_rows:
            profile: dict[str, Any] = {}
            functions = _json_dict(row.functions_json)
            if isinstance(functions, dict):
                profile.update(functions)
            steps = _json_dict(row.steps_json)
            if steps:
                profile["steps"] = steps
            ranges = _json_dict(row.ranges_json)
            if ranges:
                profile["ranges"] = ranges
            if row.device_type:
                profile["device_type"] = row.device_type
            profiles[row.entity_id] = profile
        group_lists = [
            {
                "device_type": row.device_type or "",
                "floor_id": row.floor_id or "",
                "area_id": row.area_id or "",
                "entity_ids": _json_list(row.entity_ids_json),
            }
            for row in group_rows
        ]
        entries, quarantined = filter_entries(entries)
        self._quarantined_entries = len(quarantined)
        try:
            lexicon = VoiceLexicon.from_entries(entries)
            self._seed_lexicon = lexicon
            # 仅种子词库（否定/时间/感受）时不激活 voice parser：
            # 词表不全会误 reject 正常指令；种子词仍供拦截/感受层使用。
            if not any(e.source != "pdf" for e in entries):
                self._voice = None
                self._voice_entries = len(entries)
                return
            parser = VoiceParser(
                lexicon,
                self._aliases,
                getattr(self._adapter, "registry", None),
                profiles,
                group_lists,
            )
        except Exception:  # noqa: BLE001 - 构建失败保留旧快照
            logger.exception("fast_path.voice_reload_failed")
            return
        self._voice = parser
        self._voice_entries = len(entries)

    def _settings(self) -> dict[str, Any]:
        merged = dict(DEFAULT_FAST_PATH)
        value = (self._config.global_settings() or {}).get("fast_path")
        if isinstance(value, dict):
            merged.update(value)
        return merged

    def _strip_entity_names(self, text: str) -> str:
        """拦截检查前剥掉已知实体名：别名含否定/时间词（不要灯/晚上灯）
        是名字的一部分，不触发拦截。"""
        probe = text
        names = sorted(
            {a.alias for a in self._aliases}
            | {a.display_name for a in self._aliases if a.display_name},
            key=len, reverse=True)
        for name in names:
            if name and len(name) >= 2 and name in probe:
                probe = probe.replace(name, "设备")
        return probe

    def _lexicon_words(self, attr: str) -> dict[str, str]:
        """词库新子库词表（negation/time/feeling），供拦截与感受层消费。

        词库未加载（冷启动无种子行）时返回空表，代码内规则仍生效。
        """
        lexicon = getattr(self._voice, "_lexicon", None) or getattr(
            self, "_seed_lexicon", None)
        words = getattr(lexicon, attr, None)
        return dict(words) if isinstance(words, dict) else {}

    @property
    def enabled(self) -> bool:
        return bool(self._settings().get("enabled", True))

    def _ensure_learning(self) -> None:
        """学习闭环本地存储懒初始化（配置 learning_dir 才启用，只存本地）。"""
        settings = self._settings()
        learning_dir = settings.get("learning_dir") or None
        if learning_dir == self._learning_dir:
            return
        self._learning_dir = learning_dir
        if not learning_dir:
            self._miss_store = self._counter_store = self._candidate_store = None
            return
        from pathlib import Path

        base = Path(str(learning_dir))
        self._miss_store = MissStore(base / "misses.jsonl")
        self._counter_store = CounterStore(base / "counters.json",
                                           min_interval_seconds=5.0)
        self._candidate_store = CandidateRuleStore(base / "candidates.json")
        saved = self._counter_store.load()
        for key, value in (saved.get("counters") or {}).items():
            self._counters[key] = max(self._counters[key], int(value))
        for key, value in (saved.get("fallback_reasons") or {}).items():
            self._fallback_reasons[key] = max(self._fallback_reasons[key], int(value))

    def propose_candidate(self, phrase: str, actions: list[dict],
                          source: str = "slow_path",
                          member_id: int | None = None):
        """慢路径成功指令回流候选规则；显式确认前永不自动执行。"""
        self._ensure_learning()
        if self._candidate_store is None:
            return None
        try:
            return self._candidate_store.propose(
                phrase, actions, source, member_id=member_id)
        except ValueError:
            return None

    async def confirm_candidate_checked(self, phrase: str, member=None) -> bool:
        """确认前过 ActionGuard 校验 actions（白名单/权限/风险）。"""
        self._ensure_learning()
        if self._candidate_store is None:
            return False
        pending = [r for r in self._candidate_store.list_pending()
                   if r.get("phrase") == phrase.strip()]
        if not pending:
            # 已确认幂等
            return self._candidate_store.confirm(phrase)
        rule = pending[0]
        guard = await self._guard.check(
            rule.get("actions") or [], member=member,
            source="candidate_confirm")
        if not guard.passed or guard.requires_confirm:
            return False
        ok = self._candidate_store.confirm(
            phrase, member_id=rule.get("member_id"))
        if ok:
            await self._audit(member, "candidate.confirmed", target=phrase[:80],
                              detail={"member_id": rule.get("member_id")})
        return ok

    def confirm_candidate(self, phrase: str) -> bool:
        self._ensure_learning()
        return bool(self._candidate_store
                    and self._candidate_store.confirm(phrase))

    def reject_candidate(self, phrase: str) -> bool:
        self._ensure_learning()
        return bool(self._candidate_store
                    and self._candidate_store.reject(phrase))

    async def reject_candidate_checked(self, phrase: str, member=None) -> bool:
        self._ensure_learning()
        if self._candidate_store is None:
            return False
        ok = self._candidate_store.reject(phrase)
        if ok:
            await self._audit(member, "candidate.rejected", target=phrase[:80],
                              detail={})
        return ok

    def list_candidates(self) -> list[dict[str, Any]]:
        self._ensure_learning()
        return self._candidate_store.list_pending() if self._candidate_store else []

    async def route(
        self,
        member,
        text: str,
        session_id: int | None = None,
        *,
        channel: str = "",
        channel_ref: str = "",
    ) -> RouteResult | None:
        self._ensure_learning()
        self._prune_state()
        await self._maybe_reload_lexicon()
        if getattr(member, "enabled", True) is False:
            return RouteResult(status="denied", reply="该成员已被禁用。")
        original = text
        self._route_channel = channel
        self._route_side_effect = False
        fallback_before = dict(self._fallback_reasons)
        rewritten_ctx: ShortContext | None = None
        if not text.strip().startswith("/"):
            known = {a.alias for a in self._aliases} | {a.display_name for a in self._aliases}
            corrected, applied = asr_correct(text, known or None)
            if applied:
                self._counters["asr_corrected"] += 1
                text = corrected
            # 会话内优先；新建对话/渠道切换导致 session 变化时，同成员回退最近一条。
            ctx = self._context.get(member.id, session_id or 0) or (
                self._context.get_member_latest(member.id, channel=channel)
            )
            if ctx is not None:
                rewritten = resolve_reference(text, ctx)
                if rewritten:
                    self._counters["context_resolved"] += 1
                    rewritten_ctx = ctx
                    text = rewritten
        lock_key = (member.id, session_id or 0)
        lock = self._route_locks.setdefault(lock_key, asyncio.Lock())
        if len(self._route_locks) > 500:
            for stale in [k for k, v in self._route_locks.items()
                          if not v.locked() and k != lock_key][:250]:
                self._route_locks.pop(stale, None)
        try:
            async with lock:
                result = await self._route_inner(
                    member, text, session_id, channel=channel,
                    channel_ref=channel_ref
                )
        except Exception:  # noqa: BLE001
            if getattr(self, "_route_side_effect", False):
                # 已产生副作用后失败：绝不回退慢路径重复执行
                logger.exception("fast_path.failed_after_side_effect")
                return RouteResult(
                    status="error", side_effect=True,
                    reply="操作可能已部分执行，为避免重复执行已停止，请查看设备状态确认。")
            raise
        if result is None and rewritten_ctx is not None:
            # 改写文本（实体名）解析失败时，按上下文 entity_id 直达执行简单
            # 开关指代句，不依赖别名/显示名能否被文法重新解析。
            result = await self._execute_reference(
                member, original, rewritten_ctx, session_id
            )
        if result is None:
            if self._miss_store is not None:
                # miss reason 只用本次新增原因；拦截类不记 miss
                # （clarify/denied 有 result，本就不进 miss）
                new_reasons = [k for k, v in self._fallback_reasons.items()
                               if v > fallback_before.get(k, 0)]
                reason = new_reasons[0] if new_reasons else "no_match"
                if not reason.startswith("intercepted"):
                    self._miss_store.record(original, reason, member_id=member.id)
        else:
            if result.status == "executed" and result.actions:
                entity_id = str(result.actions[0].get("entity_id") or "")
                if entity_id:
                    self._usage[entity_id] += 1
                self._remember_context(
                    (member.id, session_id or 0), result.actions
                )
            if not result.confidence:
                result.confidence = confidence_for(
                    matched="exact" if result.status == "executed" else "alias",
                    ambiguous=result.status == "clarify",
                    residue_ok=True,
                    entity_count=len(result.actions) or 1,
                )
        if self._counter_store is not None:
            self._counter_store.save(dict(self._counters), dict(self._fallback_reasons))
        return result

    def _remember_context(
        self,
        key: tuple[int, int],
        actions: list[dict[str, Any]],
        entities: list[EntityRef] | None = None,
    ) -> None:
        """执行成功后记短时上下文，供「关掉它/关闭刚才那个」指代承接。

        在 _execute 中央调用，覆盖语音/文法/组合/候选等全部执行入口；
        已达目标状态（actions 未真正下发）时由调用方显式补记。
        """
        if not actions:
            return
        first = actions[0]
        entity_id = first.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id:
            return
        # 最近操作房间：全部动作同属一个房间才记，跨房间组合不猜
        areas = {
            area
            for area in (
                self._entity_area(str(action.get("entity_id") or ""))
                for action in actions
            )
            if area
        }
        area_id = areas.pop() if len(areas) == 1 else None
        name = self._name_of(entity_id)
        for ref in entities or []:
            if ref.entity_id == entity_id and ref.name:
                name = ref.name
                break
        self._context.remember(ShortContext(
            member_id=key[0], session_id=key[1],
            entity_id=entity_id,
            entity_name=name,
            domain=str(first.get("domain") or entity_id.split(".")[0]),
            area_id=area_id,
            area_name=self._area_name(area_id) if area_id else None,
            last_action=dict(first),
            channel=getattr(self, "_route_channel", "") or "",
            entity_ids=[str(a.get("entity_id")) for a in actions
                        if a.get("entity_id")],
        ))

    def remember_external(self, member_id: int, session_id: int | None,
                          actions: list[dict[str, Any]],
                          channel: str = "") -> None:
        """慢路径/提案/定时/场景执行后回写上下文，统一指代承接。"""
        if not actions:
            return
        self._route_channel = channel
        self._remember_context((member_id, session_id or 0), actions)

    def clear_context(self, member_id: int, session_id: int) -> None:
        self._context.clear(member_id, session_id)
        key = (member_id, session_id)
        self._pending.pop(key, None)
        self._last.pop(key, None)
        self._last_voice.pop(key, None)
        self._last_executed.pop(key, None)

    _REFERENCE_SERVICES = {
        # verb 类别 -> domain -> service；安防域（lock/alarm/camera）不在此直达。
        "on": {
            "light": "turn_on", "switch": "turn_on", "fan": "turn_on",
            "climate": "turn_on", "media_player": "turn_on",
            "humidifier": "turn_on", "vacuum": "start", "cover": "open_cover",
        },
        "off": {
            "light": "turn_off", "switch": "turn_off", "fan": "turn_off",
            "climate": "turn_off", "media_player": "turn_off",
            "humidifier": "turn_off", "vacuum": "return_to_base",
            "cover": "close_cover",
        },
    }
    _REFERENCE_ON_VERBS = ("打开", "开启", "启动", "拉开", "开")
    _REFERENCE_OFF_VERBS = ("关掉", "关闭", "关上", "熄灭", "关")

    async def _execute_reference(
        self, member, text: str, ctx: ShortContext, session_id: int | None
    ) -> RouteResult | None:
        """简单开关指代句按 ctx.entity_id 直达执行（改写解析失败的兜底）。"""
        verb = reference_verb(text)
        if verb is None or not ctx.entity_id:
            return None
        if detect_negation(text, self._lexicon_words("negation_words")) is not None:
            return None
        category = (
            "on" if verb in self._REFERENCE_ON_VERBS
            else "off" if verb in self._REFERENCE_OFF_VERBS
            else None
        )
        domain = ctx.domain or ctx.entity_id.split(".")[0]
        service = self._REFERENCE_SERVICES.get(category or "", {}).get(domain)
        if not service:
            return None
        actions = [{
            "domain": domain, "service": service,
            "entity_id": ctx.entity_id, "data": {},
        }]
        guard = await self._guard.check(
            actions, member=member, source="chat_fast_path_context"
        )
        if not guard.passed or guard.requires_confirm:
            return None
        self._counters["context_direct"] += 1
        intent = ParsedIntent(kind="control", original=text)
        entities = [EntityRef(
            entity_id=ctx.entity_id, name=ctx.entity_name,
            area_id=ctx.area_id, domain=domain, can_control=True,
        )]
        return await self._execute(
            member, intent, guard.actions, (member.id, session_id or 0), entities
        )

    async def _route_inner(
        self,
        member,
        text: str,
        session_id: int | None = None,
        *,
        channel: str = "",
        channel_ref: str = "",
    ) -> RouteResult | None:
        settings = self._settings()
        if not settings.get("enabled", True):
            self._counters["disabled"] += 1
            return None

        started = time.perf_counter()
        key = (member.id, session_id or 0)
        now = time.monotonic()

        # 前置拦截：否定/撤销/安防指令绝不进执行解析，落慢路径理解完整语义。
        # 斜杠命令是结构化显式指令，不拦截。
        if not text.strip().startswith("/"):
            blocked = detect_negation(self._strip_entity_names(text),
                                      self._lexicon_words("negation_words"))
            if blocked is not None and blocked.kind == "undo":
                undone = await self._try_undo(member, key, started)
                if undone is not None:
                    return undone
            if blocked is not None:
                self._pending.pop(key, None)
                self._counters[f"intercepted_{blocked.kind}"] += 1
                self._fallback_reasons[f"intercepted_{blocked.kind}"] += 1
                logger.info(
                    "fast_path.intercepted",
                    kind=blocked.kind,
                    marker=blocked.marker,
                    text_len=len(text),
                )
                return None

        states = await self._states()
        resolver = EntityResolver(self._aliases, getattr(self._adapter, "registry", None))
        view_patterns = await self._view_patterns(member)

        pending = self._pending.get(key)
        if pending is not None and pending["expires"] < now:
            self._pending.pop(key, None)
            pending = None
        if pending is not None:
            if pending.get("kind") == "voice_function" and self._voice is not None:
                options = list(pending["slots"].function_options)
                chosen = self._select_voice_function(text, options)
                # 选中原子 pop 防重复执行；非选择消息放行按新指令处理不续期
                self._pending.pop(key, None)
                if chosen is not None:
                    voice_result = self._voice.build_with_function(
                        pending["slots"], chosen, states=states
                    )
                    if voice_result is None:
                        return None
                    return self._finish(
                        await self._handle_voice(
                            member, voice_result, states, settings, key
                        ),
                        started,
                    )
            else:
                selected = self._select_candidate(text, pending["candidates"])
                # 无论选中与否都 pop：新完整指令取代旧 pending，不留残留
                self._pending.pop(key, None)
                if selected is not None:
                    if pending.get("kind") == "voice" and self._voice is not None:
                        voice_result = self._voice.build_for_target(
                            pending["slots"], selected, states=states
                        )
                        handled = None
                        if voice_result is not None:
                            handled = await self._handle_voice(
                                member, voice_result, states, settings, key)
                        if handled is not None:
                            return self._finish(handled, started)
                        # voice 构建失败：用原指令文法 + 已选实体兜底
                        original = getattr(pending["slots"], "original", "")
                        intent = parse_intent(original) if original else None
                        if intent is None:
                            return None
                        result = await self._control(
                            member, intent, states, resolver,
                            view_patterns, settings, key,
                            preselected=[selected])
                        return self._finish(result, started)
                    result = await self._control(
                        member,
                        pending["intent"],
                        states,
                        resolver,
                        view_patterns,
                        settings,
                        key,
                        preselected=[selected],
                    )
                    return self._finish(result, started)

        # 已确认候选规则：enabled/拦截/pending 之后、限流之内，member 作用域
        self._ensure_learning()
        if self._candidate_store is not None and not text.strip().startswith("/"):
            for rule in self._candidate_store.confirmed_rules(member.id):
                if rule.get("phrase") == text.strip():
                    if not self._allow_rate(
                            member.id,
                            int(settings.get("member_rate_limit_per_minute", 30))):
                        return self._finish(RouteResult(
                            status="denied", reply="操作太频繁了，请稍后再试。"),
                            started)
                    guard = await self._guard.check(
                        rule.get("actions") or [], member=member,
                        source="chat_fast_path_candidate")
                    if not guard.passed:
                        self._fallback_reasons["candidate_guard_denied"] += 1
                        return None
                    intent = ParsedIntent(kind="control", original=text)
                    if guard.requires_confirm:
                        return self._finish(
                            await self._proposal(member, intent, guard), started)
                    result = await self._execute(
                        member, intent, guard.actions, key)
                    result.confidence = 0.9
                    return self._finish(result, started)

        normalized = normalize(text)
        if normalized in SESSION_REFS:
            last_voice = self._last_voice.get(key)
            if (
                last_voice is not None
                and last_voice["expires"] >= now
                and last_voice["actions"]
            ):
                result = await self._replay_voice(
                    member, last_voice, states, settings, key
                )
                return self._finish(result, started)
            last = self._last.get(key)
            if last is not None and last["expires"] >= now:
                result = await self._control(
                    member,
                    last["intent"],
                    states,
                    resolver,
                    view_patterns,
                    settings,
                    key,
                    preselected=last["entities"],
                )
                return self._finish(result, started)
            self._fallback_reasons["no_session_ref"] += 1
            return None

        rule = match_scene(self._rules, text, exact=True)
        if rule is not None:
            result = await self._scene(
                member, rule, states, resolver, view_patterns, settings, key
            )
            return self._finish(result, started)

        # 聚合查询（哪些灯开着/谁在家）：只读，先于 voice/grammar 防误解析。
        # 组合句（含分隔符）不在此处理，交组合层逐分句规划（含聚合分句）。
        if len(split_clauses(text)) < 2:
            aggregate = detect_aggregate(text)
            if aggregate is not None:
                result = await self._aggregate(
                    member, aggregate, states, resolver, view_patterns
                )
                if result is None:
                    # 在场数据缺失：明确落慢路径，不编造
                    self._counters["aggregate_no_data"] += 1
                    self._fallback_reasons["aggregate_no_data"] += 1
                    return None
                return self._finish(result, started)

        # 组合指令：一句话多件事，逐分句规划、全部成功才一次执行；
        # 任一分句被拦截/解析不全整句落慢路径，绝不部分执行。
        # 返回哨兵 "slow" 表示已判定组合但不合格，绝不退回单句解析。
        composite = await self._try_composite(
            member, text, states, resolver, view_patterns, settings, key
        )
        if composite == "slow":
            self._pending.pop(key, None)
            return None
        if composite is not None:
            self._pending.pop(key, None)
            return self._finish(composite, started)

        # 时间限定：解析器处理不了的时间表达（明天/每天/睡前/半小时后等）
        # 整句落慢路径；能处理的（X分钟后/X点/时段）先走定时层，
        # 定时解析失败也不退回立即执行层，避免「半小时后关空调」被立即关机。
        time_markers = (
            [] if text.strip().startswith("/") else detect_time_markers(
                self._strip_entity_names(text), self._lexicon_words("time_words"))
        )
        if any(not marker.schedulable for marker in time_markers):
            self._counters["intercepted_time"] += 1
            self._fallback_reasons["intercepted_time"] += 1
            logger.info(
                "fast_path.intercepted",
                kind="time",
                marker=",".join(marker.marker for marker in time_markers),
                text_len=len(text),
            )
            return None

        spec = parse_schedule(text)
        if spec is not None:
            logger.info(
                "fast_path.schedule_hit",
                kind=spec.kind,
                summary=spec.summary,
                text_len=len(text),
            )
            result = await self._handle_schedule(
                member, spec, states, resolver, view_patterns, settings, key,
                channel=channel, channel_ref=channel_ref,
            )
            if result is not None:
                return self._finish(result, started)
            self._counters["schedule_unresolved"] += 1
            # parse_schedule 命中但解析失败：永不退回立即执行
            self._fallback_reasons["schedule_unresolved"] += 1
            return None
        if time_markers:
            # 带时间限定但定时层没接住：落慢路径，绝不立即执行
            self._counters["intercepted_time"] += 1
            self._fallback_reasons["intercepted_time"] += 1
            logger.info(
                "fast_path.intercepted",
                kind="time_unresolved",
                marker=",".join(marker.marker for marker in time_markers),
                text_len=len(text),
            )
            return None

        # 多设备并列：打开客厅灯和卧室灯 / 客厅和卧室的灯都关掉
        multi = await self._try_multi_device(
            member, text, states, resolver, view_patterns, settings, key
        )
        if multi is not None:
            return self._finish(multi, started)
        normalized_text = normalize(text)
        if (
            any(sep in normalized_text for sep in ("和", "与", "、"))
            and any(
                verb in normalized_text
                for verb in ("打开", "开启", "关闭", "关掉", "开", "关")
            )
            and not any(
                hint in normalized_text for hint in ("多少", "吗", "状态", "几度")
            )
        ):
            # 并列控制句没解析全：整句落慢路径，绝不让旧文法只执行其中一台
            self._counters["intercepted_multi"] += 1
            self._fallback_reasons["intercepted_multi"] += 1
            return None

        # 裸设备词（开灯/把空调调到26度）多房间候选：先推断当前房间收窄，
        # 推断不出落澄清，不再默认全屋执行；单设备/同房间/显式全屋不受影响。
        bare = await self._try_bare_room(
            member, text, states, resolver, view_patterns, settings, key
        )
        if bare is not None:
            return self._finish(bare, started)

        if self._voice is not None and settings.get("voice_enabled", True):
            try:
                voice_result = self._voice.parse(
                    text,
                    states=states,
                    resolver=resolver,
                    member=member,
                    view_patterns=view_patterns,
                    settings=settings,
                )
            except Exception:  # noqa: BLE001 - 解析异常退回旧快路径
                logger.exception("fast_path.voice_parse_failed")
                self._counters["voice_error"] += 1
                voice_result = None
            if voice_result is not None:
                handled = await self._handle_voice(
                    member, voice_result, states, settings, key)
                if handled is not None:
                    return self._finish(handled, started)
                # voice reject：继续文法路径，文法也接不住才落慢路径
            self._counters["voice_none"] += 1

        intent = parse_intent(text)
        if intent is None:
            rule = match_scene(self._rules, text, exact=False)
            if rule is not None:
                result = await self._scene(
                    member, rule, states, resolver, view_patterns, settings, key
                )
                return self._finish(result, started)
            # 情感类主观感受兜底：无匹配场景时按情感词映射设备动作；
            # 没说房间时先推断当前房间收窄作用域，推断不出保持既有全屋首选。
            feeling = match_emotional(text, self._lexicon_words("feeling_words"))
            if feeling is not None:
                room_note = ""
                inferred = None
                if not feeling.room:
                    inferred = self._infer_room(member, key, states, settings)
                    if inferred is not None:
                        feeling = replace(feeling, room=inferred[1])
                        room_note = f"按{inferred[1]}推断，"
                emotional_actions = build_emotional_actions(
                    feeling, states, resolver, view_patterns
                )
                if emotional_actions:
                    if inferred is not None:
                        self._counters[f"room_inferred_{inferred[2]}"] += 1
                    result = await self._emotional(
                        member, feeling, emotional_actions,
                        states, settings, key, reply_note=room_note,
                    )
                    if result is not None:
                        return self._finish(result, started)
            self._fallback_reasons["no_match"] += 1
            return None

        if intent.kind == "scene":
            rule = self._scene_by_name(intent.scene or "")
            if rule is None:
                self._fallback_reasons["scene_not_found"] += 1
                return None
            return self._finish(
                await self._scene(member, rule, states, resolver, view_patterns, settings, key),
                started,
            )

        if intent.kind == "query":
            result = await self._query(
                member, intent, states, resolver, view_patterns
            )
            return self._finish(result, started) if result is not None else None

        result = await self._control(
            member, intent, states, resolver, view_patterns, settings, key
        )
        return self._finish(result, started) if result is not None else None

    async def test(self, text: str, member) -> dict[str, Any]:
        """预览与 route 同源 dry-run：真实分流，副作用全部 stub 并恢复状态。

        adapter.call_service / 提案创建 / 定时落库 / 审计都替换为记录桩，
        pending/context/counters 等可变状态快照后恢复，预览可信且无副作用。
        """
        import copy as _copy

        saved = {
            "pending": dict(self._pending), "last": dict(self._last),
            "last_voice": dict(self._last_voice),
            "last_executed": dict(self._last_executed),
            "rate": {k: deque(v) for k, v in self._rate.items()},
            "counters": Counter(self._counters),
            "fallback": Counter(self._fallback_reasons),
            "usage": Counter(self._usage),
            "context": dict(self._context._items),
        }
        calls: list[dict[str, Any]] = []

        async def fake_call(domain, service, payload):
            calls.append({"domain": domain, "service": service,
                          "payload": dict(payload or {})})
            return {"dry_run": True}

        async def fake_create(**kwargs):
            return ({"id": 0, "status": "pending",
                     "risk_level": kwargs.get("risk_level", "low"),
                     "actions": kwargs.get("actions") or []}, "created")

        async def fake_persist(*args, **kwargs):
            return 0

        async def fake_audit(*args, **kwargs):
            return None

        adapter = self._adapter
        had_call = "call_service" in vars(adapter)
        orig_call = vars(adapter).get("call_service")
        orig_create = self._proposals.create if self._proposals else None
        orig_persist = self._persist_scheduled_task
        orig_audit = self._audit
        try:
            adapter.call_service = fake_call
            if self._proposals is not None:
                self._proposals.create = fake_create
            self._persist_scheduled_task = fake_persist
            self._audit = fake_audit
            result = await self.route(member, text, session_id=None)
        finally:
            if had_call:
                adapter.call_service = orig_call
            else:
                vars(adapter).pop("call_service", None)
            if self._proposals is not None and orig_create is not None:
                self._proposals.create = orig_create
            self._persist_scheduled_task = orig_persist
            self._audit = orig_audit
            self._pending = saved["pending"]
            self._last = saved["last"]
            self._last_voice = saved["last_voice"]
            self._last_executed = saved["last_executed"]
            self._rate = saved["rate"]
            self._counters = saved["counters"]
            self._fallback_reasons = saved["fallback"]
            self._usage = saved["usage"]
            self._context._items = saved["context"]
        if result is None:
            blocked = detect_negation(text, self._lexicon_words("negation_words"))
            markers = detect_time_markers(text, self._lexicon_words("time_words"))
            intercept = None
            if blocked is not None:
                intercept = {"kind": blocked.kind, "marker": blocked.marker}
            elif markers:
                intercept = {"kind": "time",
                             "marker": ",".join(m.marker for m in markers)}
            return {"text": text, "route": "slow_path", "status": None,
                    "reply": None, "actions": [], "calls": calls,
                    "intercept": intercept, "scene_rule": None,
                    "voice": None,
                    "intent": ({"kind": i.kind, "domain": i.domain,
                                "action": getattr(i, "action", None),
                                "target": getattr(i, "target", None),
                                "explicit_all": getattr(i, "explicit_all", False)}
                               if (i := parse_intent(text)) is not None else None),
                    "candidates": []}
        intent = parse_intent(text)
        intent_out = None
        if intent is not None:
            intent_out = {"kind": intent.kind, "domain": intent.domain,
                          "action": getattr(intent, "action", None),
                          "target": getattr(intent, "target", None),
                          "explicit_all": getattr(intent, "explicit_all", False)}
        elif result.actions:
            first = result.actions[0]
            intent_out = {"kind": "control", "domain": first.get("domain"),
                          "action": first.get("service"),
                          "target": first.get("entity_id"),
                          "explicit_all": False}
        return {"text": text, "route": "fast_path", "status": result.status,
                "reply": result.reply, "actions": result.actions,
                "calls": calls, "intercept": None, "scene_rule": None,
                "voice": None, "intent": intent_out,
                "candidates": result.candidates,
                "proposal": result.proposal,
                "confidence": result.confidence}

    # ---------- 聚合查询 ----------

    async def _aggregate(
        self,
        member,
        query: AggregateQuery,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
    ) -> RouteResult | None:
        """聚合查询只读不执行；presence 无数据返回 None 落慢路径，不编造。"""
        if query.kind == "presence":
            reply = await self._presence_reply(query, states, view_patterns, member)
            if reply is None:
                return None
            self._counters["aggregate_presence_query"] += 1
            return RouteResult(status="executed", reply=reply, confidence=0.95)
        reply = self._aggregate_domain_reply(
            query, states, resolver, view_patterns, member
        )
        self._counters["aggregate_query"] += 1
        return RouteResult(status="executed", reply=reply, confidence=0.95)

    @staticmethod
    def _state_is_on(domain: str, state: dict | None) -> bool:
        value = str((state or {}).get("state") or "").lower()
        if domain == "climate":
            return value not in ("off", "unknown", "unavailable", "")
        if domain == "cover":
            if value in ("open", "opening"):
                return True
            position = ((state or {}).get("attributes") or {}).get("current_position")
            return isinstance(position, (int, float)) and position > 0
        if domain == "media_player":
            return value in ("on", "playing", "paused")
        if domain == "lock":
            return value == "unlocked"
        return value in ("on", "open")

    @staticmethod
    def _state_is_off(domain: str, state: dict | None) -> bool:
        value = str((state or {}).get("state") or "").lower()
        if domain == "cover":
            if value in ("closed", "closing"):
                return True
            position = ((state or {}).get("attributes") or {}).get("current_position")
            return isinstance(position, (int, float)) and position == 0
        if domain == "lock":
            return value == "locked"
        return value in ("off", "closed")

    def _aggregate_domain_reply(
        self,
        query: AggregateQuery,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        member,
    ) -> str:
        refs = resolver.list_refs(
            query.domain, states, member=member,
            view_patterns=view_patterns, want_control=False,
        )
        check = self._state_is_on if query.state_on else self._state_is_off
        max_age = int(self._settings().get("state_max_age_seconds", 60))
        unknown = [ref for ref in refs
                   if str((states.get(ref.entity_id) or {}).get("state") or "")
                   .lower() in ("unknown", "unavailable", "")
                   or not self._fresh(states.get(ref.entity_id) or {}, max_age)]
        known = [ref for ref in refs if ref not in unknown]
        matched = [ref for ref in known if check(query.domain, states.get(ref.entity_id))]
        if query.domain == "climate":
            label = "在运行" if query.state_on else "关着"
        elif query.domain == "lock":
            label = "开着" if query.state_on else "锁着"
        else:
            label = "开着" if query.state_on else "关着"
        if not matched:
            if unknown and not known:
                return f"{query.word}状态未知（{len(unknown)} 个设备无最新状态），无法确认。"
            suffix = f"（另有 {len(unknown)} 个状态未知）" if unknown else ""
            return f"没有{query.word}{label}{suffix}。"
        groups: dict[str, list[str]] = {}
        for ref in matched:
            area_label = (
                self._area_name(ref.area_id) or ref.area_id or "未分区"
            )
            groups.setdefault(area_label, []).append(ref.name)
        unit = {
            "light": "盏", "climate": "台", "cover": "幅", "media_player": "台",
            "fan": "台", "humidifier": "台", "switch": "个", "lock": "把",
        }.get(query.domain, "个")
        detail = "；".join(
            f"{area}：{'、'.join(names)}" for area, names in groups.items()
        )
        suffix = f"；另有 {len(unknown)} 个状态未知" if unknown else ""
        return f"{label}的{query.word}共 {len(matched)} {unit}：{detail}{suffix}。"

    def _presence_map(self) -> dict[str, Any]:
        try:
            global_settings = self._config.global_settings() or {}
        except Exception:  # noqa: BLE001 - 配置异常按未配置处理，落慢路径
            return {}
        value = global_settings.get("presence_map")
        return value if isinstance(value, dict) else {}

    async def _member_names(self, member_ids: list[int]) -> dict[int, str]:
        if not member_ids:
            return {}
        try:
            async with self._session_factory() as session:
                rows = (
                    await session.scalars(
                        select(Member).where(Member.id.in_(member_ids))
                    )
                ).all()
        except Exception:  # noqa: BLE001 - 查不到名字用成员编号兜底，不编造
            logger.exception("fast_path.member_names_failed")
            return {}
        return {
            row.id: (row.display_name or row.username or f"成员{row.id}")
            for row in rows
        }

    async def _presence_reply(
        self,
        query: AggregateQuery,
        states: dict[str, dict],
        view_patterns: list[str] | None,
        member,
    ) -> str | None:
        presence_map = self._presence_map()
        if not presence_map:
            return None
        # member_id -> home/away/unknown（多实体合并：home > away > unknown）
        status_by_member: dict[int, str] = {}
        for entity_id, raw_member in presence_map.items():
            if (
                view_patterns is not None
                and getattr(member, "role", "") != "admin"
                and not any(
                    fnmatch.fnmatchcase(str(entity_id), pattern)
                    for pattern in view_patterns
                )
            ):
                continue
            try:
                member_id = int(raw_member)
            except (TypeError, ValueError):
                continue
            value = str((states.get(str(entity_id)) or {}).get("state") or "").lower()
            if value in ("home", "on"):
                status = "home"
            elif value in ("not_home", "off", "away"):
                status = "away"
            else:
                status = "unknown"
            current = status_by_member.get(member_id)
            rank = {"home": 2, "away": 1, "unknown": 0}
            if current is None or rank[status] > rank[current]:
                status_by_member[member_id] = status
        if not status_by_member or all(
            status == "unknown" for status in status_by_member.values()
        ):
            return None
        names = await self._member_names(sorted(status_by_member))

        def label(member_id: int) -> str:
            return names.get(member_id) or f"成员{member_id}"

        home = [label(mid) for mid, s in sorted(status_by_member.items()) if s == "home"]
        away = [label(mid) for mid, s in sorted(status_by_member.items()) if s == "away"]
        unknown = [
            label(mid) for mid, s in sorted(status_by_member.items()) if s == "unknown"
        ]
        parts: list[str] = []
        if query.presence_question:
            parts.append(
                f"家里有人：{'、'.join(home)}" if home else "家里没人"
            )
        else:
            parts.append(f"在家：{'、'.join(home) if home else '无'}")
        if away:
            parts.append(f"不在家：{'、'.join(away)}")
        if unknown:
            parts.append(f"状态未知：{'、'.join(unknown)}")
        return "；".join(parts) + "。"


    # ---------- 房间推断 ----------

    def _entity_area(self, entity_id: str) -> str | None:
        area_id = self._area_of(entity_id)
        if area_id:
            return area_id
        for alias in self._aliases:
            if alias.entity_id == entity_id and alias.area_id:
                return alias.area_id
        return None

    def _known_areas(self) -> dict[str, str]:
        """area_id -> 区域名（registry 优先，别名区域补 id）。"""
        registry = getattr(self._adapter, "registry", None)
        areas: dict[str, str] = {}
        for area_id, item in (getattr(registry, "areas", {}) or {}).items():
            name = ""
            if isinstance(item, dict):
                name = str(item.get("name") or "")
            areas[str(area_id)] = name or self._area_name(str(area_id)) or str(area_id)
        for alias in self._aliases:
            if alias.area_id and alias.area_id not in areas:
                areas[alias.area_id] = self._area_name(alias.area_id) or alias.area_id
        return areas

    def _resolve_area_value(self, value: str) -> tuple[str | None, str]:
        """把配置/上下文里的区域标识（id 或名字）归一为 (area_id, 区域名)。"""
        value = str(value or "").strip()
        areas = self._known_areas()
        if value in areas:
            return value, areas[value]
        for area_id, name in areas.items():
            if normalize(name) == normalize(value):
                return area_id, name
        return value or None, value

    def _infer_room(
        self,
        member,
        key: tuple[int, int],
        states: dict[str, dict],
        settings: dict[str, Any],
    ) -> tuple[str | None, str, str] | None:
        """推断当前房间：语音终端设置 > 唯一有人房间 > 短时上下文最近操作房间。

        返回 (area_id, 区域名, 来源)；多房间同时有人或无信号返回 None，
        不跨房间猜（多房间有人时也不退回上下文，避免猜错房间）。
        """
        terminal = str(settings.get("voice_terminal_area_id") or "").strip()
        channel = getattr(self, "_route_channel", "") or ""
        # 终端房间仅对终端来源（web/飞书等远程渠道不用终端所在房间）
        if terminal and channel not in ("web", "feishu") and \
                not channel.startswith("feishu"):
            area_id, area_name = self._resolve_area_value(terminal)
            return area_id, area_name, "terminal"

        occupied: dict[str, str] = {}
        known = self._known_areas()
        for entity_id, state in states.items():
            if not entity_id.startswith("binary_sensor."):
                continue
            attributes = (state or {}).get("attributes") or {}
            if attributes.get("device_class") not in ("motion", "occupancy", "presence"):
                continue
            if str((state or {}).get("state") or "").lower() != "on":
                continue
            area_id = self._entity_area(entity_id)
            if area_id:
                occupied[area_id] = known.get(area_id) or self._area_name(area_id) or area_id
                continue
            friendly = str(attributes.get("friendly_name") or "")
            for known_id, known_name in known.items():
                if known_name and known_name in friendly:
                    occupied[known_id] = known_name
                    break
        if len(occupied) > 1:
            return None
        if len(occupied) == 1:
            # occupancy 与成员绑定：presence_map 显示本人不在家时不推断，降澄清
            presence_map = self._presence_map()
            if presence_map:
                member_entities = [eid for eid, mid in presence_map.items()
                                   if str(mid) == str(member.id)]
                if member_entities and not any(
                        str((states.get(eid) or {}).get("state") or "").lower()
                        in ("home", "on") for eid in member_entities):
                    return None
            area_id, area_name = next(iter(occupied.items()))
            return area_id, area_name, "occupancy"

        ctx = self._context.get(key[0], key[1])
        if ctx is not None and (ctx.area_id or ctx.area_name):
            area_id, area_name = self._resolve_area_value(
                ctx.area_id or ctx.area_name or ""
            )
            if ctx.area_name:
                area_name = ctx.area_name
            return area_id, area_name, "context"
        return None

    def _room_key(self, ref: EntityRef) -> str | None:
        if ref.area_id:
            return ref.area_id
        for area_id, name in self._known_areas().items():
            if name and name in ref.name:
                return area_id
        return None

    def _refs_in_room(
        self, refs: list[EntityRef], inferred: tuple[str | None, str, str]
    ) -> list[EntityRef]:
        area_id, area_name, _ = inferred
        result = []
        for ref in refs:
            if area_id and ref.area_id == area_id:
                result.append(ref)
            elif area_name and area_name in ref.name:
                result.append(ref)
            elif area_name and self._area_name(ref.area_id) == area_name:
                result.append(ref)
        return result

    def _bare_scope(
        self,
        intent: ParsedIntent,
        member,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> dict[str, Any] | None:
        """裸设备词多房间候选判定；非裸/单设备/同房间/显式全屋返回 None 走原路径。"""
        if intent.kind != "control" or not intent.domain or intent.explicit_all:
            return None
        if strip_domain_words(intent.target or "") != "":
            return None
        candidates = resolver.list_refs(
            intent.domain, states, member=member,
            view_patterns=view_patterns, want_control=True,
        )
        if len(candidates) <= 1:
            return None
        if len({self._room_key(ref) for ref in candidates}) <= 1:
            return None
        inferred = self._infer_room(member, key, states, settings)
        inferred_refs = self._refs_in_room(candidates, inferred) if inferred else []
        return {
            "candidates": candidates,
            "inferred": inferred,
            "inferred_refs": inferred_refs,
        }

    async def _try_bare_room(
        self,
        member,
        text: str,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult | None:
        """「开灯」类裸设备词：推断出房间只动该房间，推断不出落澄清。"""
        intent = parse_intent(text)
        if intent is None or not intent.service:
            return None
        scope = self._bare_scope(
            intent, member, states, resolver, view_patterns, settings, key
        )
        if scope is None:
            return None
        inferred = scope["inferred"]
        if scope["inferred_refs"]:
            self._counters[f"room_inferred_{inferred[2]}"] += 1
            return await self._control(
                member, intent, states, resolver, view_patterns, settings, key,
                preselected=scope["inferred_refs"],
                reply_note=f"按{inferred[1]}推断，",
            )
        if inferred is not None:
            self._counters["room_inferred_no_device"] += 1
        else:
            self._counters["room_inference_none"] += 1
        self._counters["room_bare_clarify"] += 1
        return self._clarify(member, intent, scope["candidates"], settings, key)


    # ---------- 组合指令（多设备 × 多意图） ----------

    async def _try_composite(
        self,
        member,
        text: str,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult | str | None:
        """一句话多件事：逐分句规划，全部成功才合并一次执行。

        返回 None = 不是组合句，走原路径（如「客厅灯，关掉」单指令带逗号）；
        返回 "slow" = 已判定组合但有分句被拦截/解析不全/歧义，整句落慢
        路径且零执行，绝不退回单句解析只执行其中一句（含查询也不答）。
        """
        if text.strip().startswith("/"):
            return None
        clauses = split_clauses(text)
        if len(clauses) < 2:
            return None
        if len(clauses) > 8:
            self._counters["composite_fallback_too_many"] += 1
            self._fallback_reasons["composite_too_many"] += 1
            return "slow"
        outcomes = [
            await self._plan_clause(
                clause, member, states, resolver, view_patterns, settings, key
            )
            for clause in clauses
        ]
        plans = [outcome.plan for outcome in outcomes if outcome.plan is not None]
        failures = [
            outcome
            for outcome in outcomes
            if outcome.plan is None and outcome.failure != "inert"
        ]
        if not plans:
            # 没有一个分句可行动：不是组合句（如「客厅灯，关掉」），走原路径
            return None
        if failures:
            # 纯时间前缀 + 单个可行动分句（「5分钟后，关客厅灯」）是单指令
            if (
                len(plans) == 1
                and all(failure.failure == "pure_time" for failure in failures)
                and outcomes[0].failure == "pure_time"
            ):
                return None
            reason = failures[0].failure or "unresolved"
            self._counters[f"composite_fallback_{reason}"] += 1
            self._fallback_reasons[f"composite_{reason}"] += 1
            logger.info(
                "fast_path.composite_fallback",
                reason=reason,
                text_len=len(text),
            )
            return "slow"
        if len(plans) < 2:
            # 只有一个可行动分句、其余是口语填充：单指令，走原路径
            return None
        return await self._execute_composite(member, plans, settings, key, text)

    async def _execute_composite(
        self,
        member,
        plans: list[ClausePlan],
        settings: dict[str, Any],
        key: tuple[int, int],
        original: str,
    ) -> RouteResult:
        """合并分句动作（去重）、guard 一次校验、限流只计一次、执行一次。

        执行顺序按分句顺序（_execute 只合并相邻同服务调用）；回复逐项汇总
        并标注分句原文与意图类型。控制+查询混合时查询只读、结果分开汇总。
        """
        actions: list[dict[str, Any]] = []
        prev_signatures: set[str] = set()
        for plan in plans:
            # 去重只跨相邻分句：关→开→关 的第二个关不能被吞
            current: set[str] = set()
            for action in plan.actions:
                signature = json.dumps(action, sort_keys=True, ensure_ascii=False)
                if signature in prev_signatures or signature in current:
                    continue
                current.add(signature)
                actions.append(dict(action))
            prev_signatures = current
        entities: list[EntityRef] = []
        seen_entities: set[str] = set()
        for plan in plans:
            for ref in plan.entities:
                if ref.entity_id not in seen_entities:
                    seen_entities.add(ref.entity_id)
                    entities.append(ref)
            if plan.room_source:
                self._counters[f"room_inferred_{plan.room_source}"] += 1
        summary = "\n".join(
            f"{index + 1}. {plan.clause}（{plan.kind}）：{plan.summary}"
            for index, plan in enumerate(plans)
        )
        if not actions:
            self._counters["composite_query"] += 1
            self._counters["composite_clauses"] += len(plans)
            return RouteResult(
                status="executed", reply=summary, actions=[], confidence=0.92
            )
        if not self._allow_rate(
            member.id, int(settings["member_rate_limit_per_minute"])
        ):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")
        guard = await self._guard.check(
            actions, member=member, source="chat_fast_path"
        )
        intent = ParsedIntent(kind="control", original=original)
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "fast_path.denied",
                target=original[:80],
                detail={"reasons": guard.reasons, "actions": actions},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"该操作被安全策略拦截：{reason}",
                actions=actions,
            )
        if guard.requires_confirm:
            result = await self._proposal(member, intent, guard)
            query_lines = [
                f"{plan.clause}（{plan.kind}）：{plan.summary}"
                for plan in plans
                if plan.is_query
            ]
            if query_lines:
                result.reply = result.reply + "\n查询结果：" + "；".join(query_lines)
            self._counters["composite_proposal"] += 1
            return result
        result = await self._execute(
            member, intent, guard.actions, key, entities, reply=summary
        )
        if result.status == "executed":
            self._counters["composite_executed"] += 1
            self._counters["composite_clauses"] += len(plans)
            result.confidence = 0.92
        return result

    def _is_pure_time_clause(self, clause: str) -> bool:
        """分句只是时间表达本身（「5分钟后」），不含动作。"""
        markers = detect_time_markers(clause, self._lexicon_words("time_words"))
        if not markers:
            return False
        residual = normalize(clause)
        for marker in markers:
            residual = residual.replace(marker.marker, "")
        return len(residual.strip("再过后左右")) <= 1

    async def _plan_clause(
        self,
        clause: str,
        member,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> _ClauseOutcome:
        """单个分句只规划不执行；意图类型逐分句判定。

        顺序：聚合查询 → 场景精确 → 多设备并列 → grammar（开关/数值/媒体/
        查询）→ voice parser（相对调节/场景名等 grammar 覆盖不了的）→ 感受词。
        grammar 优先于 voice：种子词库会把「关客厅灯」解析成调暗，文法更确定。
        """
        if is_inert_clause(clause):
            return _ClauseOutcome(failure="inert")
        if detect_negation(clause, self._lexicon_words("negation_words")) is not None:
            return _ClauseOutcome(failure="blocked")
        time_markers = detect_time_markers(
            clause, self._lexicon_words("time_words")
        )
        if time_markers:
            if self._is_pure_time_clause(clause):
                return _ClauseOutcome(failure="pure_time")
            return _ClauseOutcome(failure="blocked")

        aggregate = detect_aggregate(clause)
        if aggregate is not None:
            if aggregate.kind == "presence":
                reply = await self._presence_reply(
                    aggregate, states, view_patterns, member
                )
                if reply is None:
                    return _ClauseOutcome(failure="unresolved")
            else:
                reply = self._aggregate_domain_reply(
                    aggregate, states, resolver, view_patterns, member
                )
            return _ClauseOutcome(
                plan=ClausePlan(
                    clause=clause, kind="查询", summary=reply, is_query=True
                )
            )

        rule = match_scene(self._rules, clause, exact=True)
        if rule is not None:
            return self._plan_scene(rule, clause, states, resolver, view_patterns)

        multi = self._plan_multi_device(
            clause, member, states, resolver, view_patterns
        )
        if multi is not None:
            return _ClauseOutcome(plan=multi)

        intent = parse_intent(clause)
        if intent is not None:
            outcome = self._plan_grammar(
                intent, clause, member, states, resolver, view_patterns,
                settings, key,
            )
            if outcome.plan is not None or outcome.failure == "ambiguous":
                return outcome

        voice_plan = self._plan_voice(
            clause, member, states, resolver, view_patterns, settings
        )
        if voice_plan is not None:
            return _ClauseOutcome(plan=voice_plan)

        feeling = match_emotional(clause, self._lexicon_words("feeling_words"))
        if feeling is not None:
            room_source = ""
            room_name = ""
            if not feeling.room:
                inferred = self._infer_room(member, key, states, settings)
                if inferred is not None:
                    feeling = replace(feeling, room=inferred[1])
                    room_source, room_name = inferred[2], inferred[1]
            actions = build_emotional_actions(
                feeling, states, resolver, view_patterns
            )
            if actions:
                summary = self._emotional_reply(feeling, actions)
                if room_name:
                    summary = f"按{room_name}推断，{summary}"
                return _ClauseOutcome(
                    plan=ClausePlan(
                        clause=clause,
                        kind="感受",
                        summary=summary,
                        actions=actions,
                        entities=self._refs_for_actions(actions),
                        room_source=room_source,
                        room_name=room_name,
                    )
                )
        return _ClauseOutcome(failure="unresolved")

    def _refs_for_actions(self, actions: list[dict[str, Any]]) -> list[EntityRef]:
        refs: list[EntityRef] = []
        seen: set[str] = set()
        for action in actions:
            entity_id = str(action.get("entity_id") or "")
            if not entity_id or entity_id in seen:
                continue
            seen.add(entity_id)
            refs.append(
                EntityRef(
                    entity_id=entity_id,
                    name=self._name_of(entity_id),
                    area_id=self._entity_area(entity_id),
                    domain=str(action.get("domain") or entity_id.split(".", 1)[0]),
                    can_control=True,
                )
            )
        return refs

    def _plan_scene(
        self,
        rule: SceneRule,
        clause: str,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
    ) -> _ClauseOutcome:
        actions: list[dict[str, Any]] = []
        for template in rule.actions:
            expanded = self._expand_action(template, states, resolver, view_patterns)
            if expanded is None:
                return _ClauseOutcome(failure="unresolved")
            actions.extend(expanded)
        if not actions:
            return _ClauseOutcome(failure="unresolved")
        return _ClauseOutcome(
            plan=ClausePlan(
                clause=clause,
                kind="场景",
                summary=f"已执行场景「{rule.name}」。",
                actions=actions,
                entities=self._refs_for_actions(actions),
            )
        )

    def _plan_grammar(
        self,
        intent: ParsedIntent,
        clause: str,
        member,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> _ClauseOutcome:
        if intent.kind == "query":
            reply = self._query_reply(intent, states, resolver, view_patterns, member)
            if reply is None:
                return _ClauseOutcome(failure="unresolved")
            return _ClauseOutcome(
                plan=ClausePlan(
                    clause=clause, kind="查询", summary=reply, is_query=True
                )
            )
        if intent.kind == "scene":
            rule = self._scene_by_name(intent.scene or "")
            if rule is None:
                return _ClauseOutcome(failure="unresolved")
            return self._plan_scene(rule, clause, states, resolver, view_patterns)
        if intent.kind != "control" or not intent.service:
            return _ClauseOutcome(failure="unresolved")

        room_source = ""
        room_name = ""
        scope = self._bare_scope(
            intent, member, states, resolver, view_patterns, settings, key
        )
        if scope is not None:
            # 裸设备词多房间：推断不出不退回 voice 群控，整句落慢路径
            if not scope["inferred_refs"]:
                return _ClauseOutcome(failure="ambiguous")
            entities = scope["inferred_refs"]
            room_source, room_name = scope["inferred"][2], scope["inferred"][1]
        else:
            resolution = resolver.resolve(
                intent.target,
                intent.domain,
                states,
                explicit_all=intent.explicit_all,
                member=member,
                view_patterns=view_patterns,
                want_control=True,
            )
            if resolution.status != "ok" or not resolution.entities:
                return _ClauseOutcome(failure="unresolved")
            entities = resolution.entities

        executable = self._filter_already_satisfied(intent, entities, states, settings)
        if executable:
            actions = self._build_actions(intent, executable)
            summary = self._success_reply(intent, actions, executable)
        else:
            actions = []
            names = "、".join(ref.name for ref in entities[:3])
            suffix = "等设备" if len(entities) > 3 else ""
            summary = f"{names}{suffix}本来就是{self._target_label(intent)}。"
        if room_name:
            summary = f"按{room_name}推断，{summary}"
        if intent.domain == "media_player":
            kind = "媒体"
        elif str(intent.service).startswith("set_"):
            kind = "数值调节"
        elif intent.domain == "lock":
            kind = "门锁"
        else:
            kind = "开关"
        return _ClauseOutcome(
            plan=ClausePlan(
                clause=clause,
                kind=kind,
                summary=summary,
                actions=actions,
                entities=entities,
                room_source=room_source,
                room_name=room_name,
                op=intent.op or "",
            )
        )

    def _plan_voice(
        self,
        clause: str,
        member,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
    ) -> ClausePlan | None:
        """voice parser 分句规划：status ok 才取 actions，query 取回复；
        clarify/reject/None 一律视为该分句解析不全（整句落慢路径）。"""
        if self._voice is None or not settings.get("voice_enabled", True):
            return None
        try:
            result = self._voice.parse(
                clause,
                states=states,
                resolver=resolver,
                member=member,
                view_patterns=view_patterns,
                settings=settings,
            )
        except Exception:  # noqa: BLE001 - 解析异常按解析不全处理
            logger.exception("fast_path.composite_voice_failed")
            self._counters["voice_error"] += 1
            return None
        if result is None:
            return None
        if result.status == "query":
            return ClausePlan(
                clause=clause, kind="查询", summary=result.reply, is_query=True
            )
        if result.status != "ok":
            return None
        domains = {str(action.get("domain") or "") for action in result.actions}
        services = {str(action.get("service") or "") for action in result.actions}
        if domains & {"scene", "script"}:
            kind = "场景"
        elif domains == {"media_player"}:
            kind = "媒体"
        elif any(service.startswith("set_") for service in services):
            kind = "数值调节"
        else:
            kind = "开关"
        entities = [
            EntityRef(
                entity_id=target.entity_id,
                name=target.name,
                area_id=target.area_id,
                domain=target.domain,
                can_control=True,
            )
            for target in result.targets
        ]
        return ClausePlan(
            clause=clause,
            kind=kind,
            summary=result.reply,
            actions=[dict(action) for action in result.actions],
            entities=entities or self._refs_for_actions(result.actions),
        )


    # ---------- 定时 ----------

    async def _handle_schedule(
        self,
        member,
        spec: ScheduleSpec,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
        *,
        channel: str = "",
        channel_ref: str = "",
    ) -> RouteResult | None:
        """快路径命中定时：把剥离时间后的动作解析为规范化动作落库，由调度器到时触发。"""
        if not self._allow_rate(member.id, int(settings["member_rate_limit_per_minute"])):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")

        actions = await self._resolve_schedule_actions(
            spec, states, resolver, view_patterns, member
        )
        if not actions:
            self._fallback_reasons["schedule_no_action"] += 1
            logger.warning(
                "fast_path.schedule_no_action",
                text_len=len(spec.title),
            )
            return None

        # 定时动作无人工确认：命中即是「定时预约」，先过一遍安全策略，高风险直接不放行预约
        guard = await self._guard.check(
            actions, member=member, source="scheduled_task_book"
        )
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "scheduled_task.denied",
                target=spec.title,
                detail={"reasons": guard.reasons, "actions": actions},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"该定时被安全策略拦截：{reason}。可以换一个说法试试。",
            )
        if guard.requires_confirm:
            await self._audit(
                member,
                "scheduled_task.denied",
                target=spec.title,
                detail={"reasons": guard.reasons, "actions": actions},
            )
            return RouteResult(
                status="denied",
                reply="该动作需要人工确认，暂不能设为定时。",
            )

        if spec.kind == "duration":
            # 时长语义：立即执行动作 + 落一条到时自动关
            intent = ParsedIntent(kind="control", original=spec.title)
            inverse = self._inverse_actions(guard.actions)
            reply = (f"已开始，{spec.summary}。" if inverse else
                     "已开始，但该动作没有安全的自动关闭方式，到时不会自动关闭。")
            executed = await self._execute(
                member, intent, guard.actions, key, reply=reply
            )
            if executed.status != "executed":
                return executed
            if inverse:
                await self._persist_scheduled_task(
                    member, spec, inverse, status_note="发起时已立即执行",
                    channel=channel, channel_ref=channel_ref,
                )
            return executed

        task_id = await self._persist_scheduled_task(
            member, spec, guard.actions, channel=channel, channel_ref=channel_ref,
        )
        self._counters["scheduled"] += 1
        return RouteResult(
            status="executed",
            reply=self._schedule_reply(spec, task_id),
            actions=[],
        )

    async def _resolve_schedule_actions(
        self,
        spec: ScheduleSpec,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        member,
    ) -> list[dict[str, Any]]:
        """把剥离时间后的动作文本解析为规范化动作。先快路径，再回退语音解析。"""
        intent = parse_intent(spec.action_text)
        if intent is not None and intent.service:
            if intent.kind == "control":
                resolution = resolver.resolve(
                    intent.target,
                    intent.domain,
                    states,
                    explicit_all=intent.explicit_all,
                    member=member,
                    view_patterns=view_patterns,
                    want_control=True,
                )
                # 预约时不做 already-satisfied 过滤：到时状态可能已变
                entities = resolution.entities
                if resolution.status == "ok" and entities:
                    return self._build_actions(intent, entities)
        if self._voice is not None and self._settings().get("voice_enabled", True):
            try:
                vr = self._voice.parse(
                    spec.action_text,
                    states=states,
                    resolver=resolver,
                    member=member,
                    view_patterns=view_patterns,
                    settings=self._settings(),
                )
            except Exception:  # noqa: BLE001 - 语音解析失败即放弃定时化
                logger.exception("fast_path.schedule_voice_failed")
                vr = None
            if vr is not None and vr.actions:
                return vr.actions
        return []

    def _inverse_actions(
        self, actions: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """同一实体的开/关反转，用于时长定时到时自动回切。取其 domain/service 反转。"""
        inverse = []
        for action in actions:
            service = str(action["service"])
            domain = str(action["domain"])
            if domain in ("lock", "alarm_control_panel", "camera", "scene",
                          "script", "automation"):
                continue
            flipped = (
                {"turn_on": "turn_off", "open_cover": "close_cover"}.get(service)
            )
            if flipped:
                inverse.append(
                    {
                        "domain": domain,
                        "service": flipped,
                        "entity_id": action.get("entity_id"),
                        "data": {},
                    }
                )
        return inverse

    async def _persist_scheduled_task(
        self,
        member,
        spec: ScheduleSpec,
        actions: list[dict[str, Any]],
        *,
        status_note: str = "",
        channel: str = "",
        channel_ref: str = "",
    ) -> int:
        summary = spec.summary
        run_at = spec.run_at or spec.auto_run_at
        if status_note:
            summary = f"{summary}（{status_note}）"
        async with self._session_factory() as session:
            task = ScheduledTask(
                member_id=member.id,
                kind=spec.kind,
                text=spec.title,
                summary=summary or spec.title,
                actions_json=json.dumps(actions, ensure_ascii=False),
                source_channel=channel or "",
                source_ref=channel_ref or "",
                run_at=run_at,
                status="pending",
            )
            session.add(task)
            await session.commit()
            task_id = task.id
        await self._audit(
            member,
            "scheduled_task.create",
            target=spec.title,
            detail={"task_id": task_id, "kind": spec.kind, "summary": summary},
        )
        return task_id

    def _schedule_reply(self, spec: ScheduleSpec, task_id: int) -> str:
        if spec.kind == "relative":
            return f"已设置定时：{spec.summary}后{spec.action_text or '执行'}。"
        return f"已设置定时：{spec.summary} {spec.action_text or '执行'}。"

    # ---------- 多设备并列 ----------

    def _plan_multi_device(
        self,
        text: str,
        member,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
    ) -> ClausePlan | None:
        """「打开客厅灯和卧室灯」「客厅和卧室的灯都关掉」类同动作并列规划。

        每个分段必须唯一解析，任一分段拿不准返回 None（整句落慢路径，
        不部分执行）。不同动作的复合句不在此处理，交组合层分句规划。
        """
        from app.fastpath.grammar import DOMAIN_WORDS, service_for

        normalized = normalize(text)
        if not any(sep in normalized for sep in ("和", "与", "、")):
            return None
        if any(word in normalized for word in ("然后", "同时", "顺便", "并且")):
            return None

        verbs = (
            ("打开", "on"), ("开启", "on"), ("启动", "on"), ("拉开", "on"),
            ("关闭", "off"), ("关掉", "off"), ("关上", "off"), ("熄灭", "off"),
            ("拉上", "off"), ("合上", "off"),
            ("开", "on"), ("关", "off"),
        )
        op: str | None = None
        body = normalized
        for verb, verb_op in verbs:
            if body.startswith(verb):
                op, body = verb_op, body[len(verb):]
                break
            if body.endswith(verb) and len(body) > len(verb):
                op, body = verb_op, body[: -len(verb)]
                break
        if op is None:
            return None
        body = body.removesuffix("都").removesuffix("一起").removesuffix("全部")
        body = body.replace("都", "") if body.endswith("都") else body

        segments = [
            segment.strip().removesuffix("的")
            for segment in re_split_multi(body)
            if segment.strip()
        ]
        if len(segments) < 2 or len(segments) > 6:
            return None
        # 共享后缀：「客厅和卧室的灯」→ 客厅 / 卧室灯，给缺域词的分段补上
        domain_word = ""
        for _, words in DOMAIN_WORDS:
            for word in words:
                if segments[-1].endswith(word):
                    domain_word = word
        entities: list[EntityRef] = []
        seen: set[str] = set()
        for segment in segments:
            candidate = segment
            if domain_word and not candidate.endswith(domain_word):
                candidate = candidate + domain_word
            resolution = resolver.resolve(
                candidate,
                None,
                states,
                member=member,
                view_patterns=view_patterns,
                want_control=True,
            )
            if resolution.status != "ok" or len(resolution.entities) != 1:
                return None
            ref = resolution.entities[0]
            if ref.entity_id in seen:
                continue
            seen.add(ref.entity_id)
            entities.append(ref)
        if len(entities) < 2:
            return None

        actions: list[dict[str, Any]] = []
        for ref in entities:
            _, service = service_for(op, ref.domain)
            if not service:
                return None
            actions.append(
                {
                    "domain": ref.domain,
                    "service": service,
                    "entity_id": ref.entity_id,
                    "data": {},
                }
            )
        names = "、".join(ref.name for ref in entities)
        return ClausePlan(
            clause=text,
            kind="多设备",
            summary=f"已{'打开' if op == 'on' else '关闭'}{names}。",
            actions=actions,
            entities=entities,
            op=op,
        )

    async def _try_multi_device(
        self,
        member,
        text: str,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult | None:
        plan = self._plan_multi_device(text, member, states, resolver, view_patterns)
        if plan is None:
            return None
        if not self._allow_rate(
            member.id, int(settings["member_rate_limit_per_minute"])
        ):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")
        guard = await self._guard.check(
            plan.actions, member=member, source="chat_fast_path"
        )
        intent = ParsedIntent(kind="control", op=plan.op, original=text)
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "fast_path.denied",
                target=text[:80],
                detail={"reasons": guard.reasons, "actions": plan.actions},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"该操作被安全策略拦截：{reason}",
                actions=plan.actions,
            )
        if guard.requires_confirm:
            return await self._proposal(member, intent, guard)
        self._counters["multi_device"] += 1
        return await self._execute(
            member, intent, guard.actions, key, plan.entities, reply=plan.summary
        )

    # ---------- 控制 ----------

    async def _control(
        self,
        member,
        intent: ParsedIntent,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int],
        preselected: list[EntityRef] | None = None,
        reply_note: str = "",
    ) -> RouteResult | None:
        if not self._allow_rate(member.id, int(settings["member_rate_limit_per_minute"])):
            self._counters["rate_limited"] += 1
            return RouteResult(
                status="denied",
                reply="操作太频繁了，请稍后再试。",
            )

        if intent.domain is None and not intent.target:
            last = self._last.get(key)
            if last is not None and last["expires"] >= time.monotonic():
                intent.domain = last["intent"].domain
                intent.service = last["intent"].service

        service = intent.service
        if service is None and intent.domain is not None and intent.op in ("on", "off"):
            from app.fastpath.grammar import service_for

            _, service = service_for(intent.op, intent.domain)
            intent.service = service
        if not service:
            self._fallback_reasons["no_service"] += 1
            return None

        entities = preselected
        if entities is None:
            resolution = resolver.resolve(
                intent.target,
                intent.domain,
                states,
                explicit_all=intent.explicit_all,
                member=member,
                view_patterns=view_patterns,
                want_control=True,
            )
            if resolution.status == "none":
                self._fallback_reasons[resolution.reason or "no_entity"] += 1
                return None
            if resolution.status == "ambiguous":
                return self._clarify(member, intent, resolution.entities, settings, key)
            entities = resolution.entities

        executable = self._filter_already_satisfied(intent, entities, states, settings)
        if not executable:
            self._remember_context(
                key, self._build_actions(intent, entities), entities)
            names = "、".join(ref.name for ref in entities[:3])
            suffix = "等设备" if len(entities) > 3 else ""
            return RouteResult(
                status="executed",
                reply=f"{reply_note}{names}{suffix}本来就是{self._target_label(intent)}。",
                actions=[],
            )

        actions = self._build_actions(intent, executable)
        guard = await self._guard.check(actions, member=member, source="chat_fast_path")
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "fast_path.denied",
                target=intent.target or intent.domain or "",
                detail={"reasons": guard.reasons, "actions": actions},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"该操作被安全策略拦截：{reason}",
                actions=actions,
            )

        if guard.requires_confirm:
            return await self._proposal(member, intent, guard)

        result = await self._execute(member, intent, guard.actions, key, executable)
        if reply_note and result.status == "executed":
            result.reply = reply_note + result.reply
        return result

    async def _handle_voice(
        self,
        member,
        result: VoiceResult,
        states: dict[str, dict],
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult:
        if result.status == "clarify":
            expires = time.monotonic() + int(
                settings.get("session_entity_ttl_seconds", 120)
            )
            if result.slots.function_options:
                self._pending[key] = {
                    "kind": "voice_function",
                    "slots": result.slots,
                    "reply": result.reply,
                    "candidates": [],
                    "expires": expires,
                }
                self._counters["voice_function_clarify"] += 1
            else:
                self._pending[key] = {
                    "kind": "voice",
                    "slots": result.slots,
                    "candidates": result.candidates,
                    "expires": expires,
                }
            self._counters["voice_clarify"] += 1
            return RouteResult(
                status="clarify",
                reply=result.reply,
                candidates=[
                    {
                        "entity_id": ref.entity_id,
                        "name": ref.name,
                        "area_id": ref.area_id,
                    }
                    for ref in result.candidates
                ],
            )
        if result.status == "reject":
            self._counters["voice_rejected"] += 1
            await self._audit(
                member,
                "fast_path.voice_rejected",
                target=result.slots.original,
                detail={
                    "reply": result.reply,
                    "slots": result.slots.as_dict(),
                    "targets": [item.name for item in result.targets],
                },
            )
            self._fallback_reasons["voice_rejected"] += 1
            return None  # voice reject 允许落慢路径理解完整语义
        if result.status == "query":
            self._counters["voice_query"] += 1
            return RouteResult(status="executed", reply=result.reply)
        if result.status != "ok":
            return RouteResult(
                status="error", reply=result.reply or "语音指令无法执行。"
            )
        if not result.actions:
            return RouteResult(status="executed", reply=result.reply)
        return await self._run_voice_actions(member, result, states, settings, key)

    async def _run_voice_actions(
        self,
        member,
        result: VoiceResult,
        states: dict[str, dict],
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult:
        if not self._allow_rate(member.id, int(settings["member_rate_limit_per_minute"])):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")

        if result.slots.op == "state" and self._all_voice_satisfied(
            result, states, settings
        ):
            names = "、".join(item.name for item in result.targets[:3])
            suffix = "等设备" if len(result.targets) > 3 else ""
            # 已达目标状态也要记上下文，否则下一句「关掉它」接不上。
            self._remember_context(key, result.actions, self._voice_refs(result, result.actions))
            services = {a.get("service") for a in result.actions}
            state_word = ("关着的" if services == {"turn_off"}
                          else "开着的" if services == {"turn_on"}
                          else "这个状态")
            return RouteResult(
                status="executed",
                reply=f"{names}{suffix}本来就是{state_word}。")


        guard = await self._guard.check(
            result.actions, member=member, source="chat_fast_path"
        )
        intent = ParsedIntent(kind="control", original=result.slots.original)
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "fast_path.denied",
                target=result.slots.original,
                detail={"reasons": guard.reasons, "actions": result.actions},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"该操作被安全策略拦截：{reason}",
                actions=result.actions,
            )
        if guard.requires_confirm:
            return await self._proposal(member, intent, guard)

        entities = self._voice_refs(result, guard.actions)
        reply = result.reply
        if result.group and len(guard.actions) > 1:
            unit = "盏灯" if all(a.get("domain") == "light"
                                 for a in guard.actions) else "个设备"
            reply = f"{reply.rstrip('。')}，共 {len(guard.actions)} {unit}。"
        executed = await self._execute(
            member,
            intent,
            guard.actions,
            key,
            entities,
            reply=reply,
        )
        if executed.status == "executed":
            self._counters["voice_hit"] += 1
            if result.group:
                self._counters["voice_group_actions"] += len(guard.actions)
            self._remember_voice(key, result, guard.actions)
        return executed

    async def _replay_voice(
        self,
        member,
        last: dict[str, Any],
        states: dict[str, dict],
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult:
        if not self._allow_rate(member.id, int(settings["member_rate_limit_per_minute"])):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")
        result: VoiceResult = last["result"]
        actions = last["actions"]
        guard = await self._guard.check(
            actions, member=member, source="chat_fast_path"
        )
        intent = ParsedIntent(kind="control", original=result.slots.original)
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"该操作被安全策略拦截：{reason}",
                actions=actions,
            )
        if guard.requires_confirm:
            return await self._proposal(member, intent, guard)
        executed = await self._execute(
            member,
            intent,
            guard.actions,
            key,
            self._voice_refs(result, guard.actions),
            reply=last["reply"],
        )
        if executed.status == "executed":
            self._counters["voice_hit"] += 1
            self._remember_voice(key, result, guard.actions)
        return executed

    def _all_voice_satisfied(
        self,
        result: VoiceResult,
        states: dict[str, dict],
        settings: dict[str, Any],
    ) -> bool:
        max_age = int(settings.get("state_max_age_seconds", 60))
        for action in result.actions:
            service = str(action.get("service") or "")
            if service not in _OFF_SERVICES | _ON_SERVICES:
                return False
            state = states.get(str(action.get("entity_id") or ""))
            if state is None or not self._fresh(state, max_age):
                return False
            current = str(state.get("state"))
            achieved = (
                current in ("off", "closed")
                if service in _OFF_SERVICES
                else current in ("on", "open")
            )
            if not achieved:
                return False
        return True

    @staticmethod
    def _voice_refs(
        result: VoiceResult, actions: list[dict[str, Any]]
    ) -> list[EntityRef]:
        wanted = {str(action.get("entity_id")) for action in actions}
        return [
            EntityRef(
                entity_id=target.entity_id,
                name=target.name,
                area_id=target.area_id,
                domain=target.domain,
                can_control=True,
            )
            for target in result.targets
            if target.entity_id in wanted
        ]

    def _remember_voice(
        self, key: tuple[int, int], result: VoiceResult, actions: list[dict[str, Any]]
    ) -> None:
        ttl = int(self._settings().get("session_entity_ttl_seconds", 120))
        self._last_voice[key] = {
            "result": result,
            "actions": actions,
            "reply": result.reply,
            "expires": time.monotonic() + ttl,
        }

    _REVERSE_SERVICES = {
        "turn_on": "turn_off", "turn_off": "turn_on",
        "open_cover": "close_cover", "close_cover": "open_cover",
        "media_play": "media_pause", "media_pause": "media_play",
    }

    async def _try_undo(self, member, key, started) -> RouteResult | None:
        """撤销快路径自己刚执行的可逆动作；不可逆/安防/过期落慢路径。"""
        record = self._last_executed.get(key)
        if record is None or record["expires"] < time.monotonic():
            return None
        reverse: list[dict[str, Any]] = []
        for action in record["actions"]:
            domain, service = action.get("domain"), action.get("service")
            if domain in ("lock", "alarm_control_panel", "camera", "scene", "script"):
                return None
            if service == "volume_mute":
                data = dict(action.get("data") or {})
                data["is_volume_muted"] = not data.get("is_volume_muted", True)
                reverse.append({**action, "data": data})
            elif service in self._REVERSE_SERVICES:
                reverse.append(
                    {**action, "service": self._REVERSE_SERVICES[service], "data": {}}
                )
            else:
                return None
        if not reverse:
            return None
        guard = await self._guard.check(
            reverse, member=member, source="chat_fast_path_undo"
        )
        if not guard.passed or guard.requires_confirm:
            return None
        self._last_executed.pop(key, None)
        intent = ParsedIntent(kind="control", original="撤销刚才的操作")
        result = await self._execute(
            member, intent, guard.actions, key, reply="已撤销刚才的操作。"
        )
        self._counters["undo_executed"] += 1
        return self._finish(result, started)

    async def _execute(
        self,
        member,
        intent: ParsedIntent,
        actions: list[dict[str, Any]],
        key: tuple[int, int],
        entities: list[EntityRef] | None = None,
        reply: str | None = None,
    ) -> RouteResult:
        results: list[dict[str, Any]] = []
        succeeded = 0
        failure = ""
        self._route_side_effect = True

        # 相邻的同一服务、同一参数动作合并成一次 HA 调用，减少往返；
        # 只合并相邻项，保住组合指令的分句执行顺序（关→开→关不被重排）。
        groups: list[dict[str, Any]] = []
        for action in actions:
            data = action.get("data") or {}
            group_key = (
                str(action["domain"]),
                str(action["service"]),
                json.dumps(data, sort_keys=True, ensure_ascii=False),
            )
            if groups and groups[-1]["key"] == group_key:
                group = groups[-1]
            else:
                group = {
                    "key": group_key,
                    "domain": action["domain"],
                    "service": action["service"],
                    "data": data,
                    "entity_ids": [],
                    "actions": [],
                }
                groups.append(group)
            group["entity_ids"].append(action.get("entity_id"))
            group["actions"].append(action)

        for group in groups:
            payload = dict(group["data"])
            entity_ids = [entity_id for entity_id in group["entity_ids"] if entity_id]
            if len(entity_ids) == 1:
                payload["entity_id"] = entity_ids[0]
            elif entity_ids:
                payload["entity_id"] = entity_ids
            try:
                output = await self._adapter.call_service(
                    group["domain"], group["service"], payload
                )
                succeeded += len(group["actions"])
                results.extend(
                    {
                        "tool": "call_service",
                        "args": action,
                        "result": {"ok": True, "result": output},
                    }
                    for action in group["actions"]
                )
            except Exception as exc:  # noqa: BLE001 - 如实返回，不自动重试
                failure = str(exc)[:200]
                results.extend(
                    {
                        "tool": "call_service",
                        "args": action,
                        "result": {"ok": False, "error": failure},
                    }
                    for action in group["actions"]
                )
        await self._audit(
            member,
            "fast_path.execute",
            target=actions[0].get("entity_id") if actions else "",
            detail={
                "route": "fast_path",
                "intent": intent.original,
                "actions": actions,
                "succeeded": succeeded,
                "failed": len(actions) - succeeded,
            },
        )
        if succeeded < len(actions):
            self._counters["error"] += 1
            ok_names = [str(r["args"].get("entity_id") or "") for r in results
                        if r["result"].get("ok")]
            bad_names = [str(r["args"].get("entity_id") or "") for r in results
                         if not r["result"].get("ok")]
            parts = []
            if ok_names:
                parts.append("已成功：" + "、".join(ok_names))
            if bad_names:
                parts.append("未成功：" + "、".join(bad_names))
            return RouteResult(
                status="error", side_effect=succeeded > 0,
                reply=("操作没有全部成功（" + "；".join(parts) + "）："
                       f"{failure or '设备未响应'}。请检查设备连接后重试。"),
                actions=actions,
                tool_results=results,
            )
        self._counters["executed"] += 1
        self._last_executed[key] = {
            "actions": [dict(action) for action in actions],
            "expires": time.monotonic() + 300,
        }
        if entities is None:
            entities = [
                EntityRef(
                    entity_id=str(action["entity_id"]),
                    name=self._name_of(str(action["entity_id"])),
                    area_id=None,
                    domain=str(action["domain"]),
                    can_control=True,
                )
                for action in actions
                if action.get("entity_id")
            ]
        self._remember(key, intent, entities)
        self._remember_context(key, actions, entities)
        return RouteResult(
            status="executed", side_effect=True,
            reply=reply or self._success_reply(intent, actions, entities),
            actions=actions,
            tool_results=results,
        )

    async def _proposal(self, member, intent: ParsedIntent, guard) -> RouteResult:
        self._route_side_effect = True
        first = guard.actions[0] if guard.actions else {}
        entity_id = str(first.get("entity_id") or intent.domain or "fast_path")
        record, outcome = await self._proposals.create(
            entity_id=entity_id,
            event_type="chat",
            actions=guard.actions,
            thought=f"快路径请求控制 {intent.target or intent.domain or intent.original or ''}".strip(),
            suggestion=(
                f"快路径识别到 {len(guard.actions)} 个动作，风险等级 {guard.risk_level}，"
                "确认后才会执行"
            ),
            risk_level=guard.risk_level,
            risk_source="code",
            trace_id=uuid.uuid4().hex,
            member_id=member.id,
            source="chat_fast_path",
        )
        self._counters["proposal"] += 1
        if record is None:
            return RouteResult(
                status="proposal",
                reply="相同操作已在待确认中或刚被处理，请到提案页查看。",
                actions=guard.actions,
            )
        return RouteResult(
            status="proposal",
            reply=(
                f"该操作风险较高，已转为待确认提案 #{record['id']}，"
                "确认后才会执行。"
            ),
            actions=guard.actions,
            proposal=record,
        )

    def _clarify(
        self,
        member,
        intent: ParsedIntent,
        candidates: list[EntityRef],
        settings: dict[str, Any],
        key: tuple[int, int],
    ) -> RouteResult:
        limit = max(1, int(settings.get("max_candidates", 3)))
        ranked = rank_candidates(
            candidates, room_hint=intent.target or "",
            usage_counts=dict(self._usage),
        )
        options = ranked[:limit]
        lines = [
            f"{index + 1} {ref.name}"
            for index, ref in enumerate(options)
        ]
        self._pending[key] = {
            "kind": "entity",
            "intent": intent,
            "candidates": options,
            "expires": time.monotonic()
            + int(settings.get("session_entity_ttl_seconds", 120)),
        }
        self._counters["clarify"] += 1
        return RouteResult(
            status="clarify",
            reply="找到多个设备：" + "、".join(lines) + "。请回复序号或完整名称。",
            candidates=[
                {
                    "entity_id": ref.entity_id,
                    "name": ref.name,
                    "area_id": ref.area_id,
                }
                for ref in options
            ],
        )

    def _select_candidate(
        self, text: str, candidates: list[EntityRef]
    ) -> EntityRef | None:
        choice = parse_choice(text)
        if choice is not None:
            return candidates[choice] if 0 <= choice < len(candidates) else None
        normalized = normalize(text)
        if not normalized:
            return None
        for ref in candidates:
            if normalized in (normalize(ref.name), normalize(ref.entity_id)):
                return ref
        # 不认子串：回复「灯」不能猜中某个候选
        return None

    @staticmethod
    def _select_voice_function(text: str, options: list[str]) -> str | None:
        normalized = normalize(text)
        if not normalized:
            return None
        bare = normalized.strip("第号。，,. ")
        if bare.isdigit():
            index = int(bare) - 1
            return options[index] if 0 <= index < len(options) else None
        for name in options:
            label = FUNCTION_LABELS.get(name, name)
            if label and normalized == normalize(label):
                return name
        lowered = normalized.lower()
        for name in options:
            if name.lower() == lowered:
                return name
        return None

    # ---------- 查询 ----------

    async def _query(
        self,
        member,
        intent: ParsedIntent,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
    ) -> RouteResult | None:
        reply = self._query_reply(intent, states, resolver, view_patterns, member)
        if reply is None:
            reason = "no_metric" if intent.query in ("temperature", "humidity") else "no_query_entity"
            self._fallback_reasons[reason] += 1
            return None
        self._counters["query"] += 1
        return RouteResult(status="executed", reply=reply)

    def _query_reply(
        self,
        intent: ParsedIntent,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        member,
    ) -> str | None:
        """只读查询回复（单句查询与组合查询分句共用）；答不了返回 None。"""
        if intent.query in ("temperature", "humidity"):
            return self._metric_reply(intent, states)
        if intent.query != "state":
            return None
        resolution = resolver.resolve(
            intent.target,
            intent.domain,
            states,
            explicit_all=intent.explicit_all,
            member=member,
            view_patterns=view_patterns,
            want_control=False,
        )
        if resolution.status not in ("ok", "ambiguous") or not resolution.entities:
            return None
        refs = resolution.entities
        if len(refs) == 1:
            ref = refs[0]
            state = states.get(ref.entity_id) or {}
            label = _STATE_LABELS.get(str(state.get("state")), str(state.get("state") or "未知"))
            stamp = self._updated_label(state)
            suffix = f"（状态更新于 {stamp}）" if stamp else ""
            return f"{ref.name}当前是{label}{suffix}。"
        on = [
            ref.name
            for ref in refs
            if str((states.get(ref.entity_id) or {}).get("state")) in ("on", "open")
        ]
        unit = UNIT_BY_DOMAIN.get(refs[0].domain, "台设备")
        reply = f"共有 {len(refs)} {unit}，{len(on)} 个开着。"
        if on:
            reply = f"共有 {len(refs)} {unit}，{len(on)} 个开着：" + "、".join(on[:5]) + "。"
        return reply

    def _metric_reply(self, intent: ParsedIntent, states: dict[str, dict]) -> str | None:
        candidates = self._metric_candidates(intent, states)
        if not candidates:
            return None
        entity_id, number, area_id = candidates[0]
        place = self._area_name(area_id) if area_id else "家里"
        unit = "度" if intent.query == "temperature" else "%"
        return f"{place}当前{('温度' if intent.query == 'temperature' else '湿度')}是 {number:g} {unit}。"

    def _metric_candidates(
        self, intent: ParsedIntent, states: dict[str, dict]
    ) -> list[tuple[str, float, str | None]]:
        target = normalize(intent.target)
        metric = intent.query
        candidates: list[tuple[str, float, str | None]] = []
        for entity_id, state in states.items():
            attributes = (state or {}).get("attributes") or {}
            value = None
            if metric == "temperature":
                if attributes.get("device_class") == "temperature" and state.get("state") not in (
                    "unknown",
                    "unavailable",
                ):
                    value = state.get("state")
                elif entity_id.startswith("climate.") and attributes.get("current_temperature") is not None:
                    value = attributes.get("current_temperature")
            else:
                if attributes.get("device_class") == "humidity" and state.get("state") not in (
                    "unknown",
                    "unavailable",
                ):
                    value = state.get("state")
                elif entity_id.startswith("climate.") and attributes.get("current_humidity") is not None:
                    value = attributes.get("current_humidity")
            if value is None:
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if metric == "temperature":
                unit = str(attributes.get("unit_of_measurement") or "").strip()
                if unit in ("°F", "℉", "F"):
                    number = round((number - 32.0) * 5.0 / 9.0, 1)
            area_id = self._area_of(entity_id)
            candidates.append((entity_id, number, area_id))
        if target and target not in {"家", "家里", "全屋", "全宅", "整个家"}:
            filtered = []
            for entity_id, number, area_id in candidates:
                area_name = self._area_name(area_id) if area_id else ""
                if target in normalize(area_name or "") or target == normalize(area_id or ""):
                    filtered.append((entity_id, number, area_id))
            if not filtered:
                return []
            candidates = filtered
        return candidates

    # ---------- 场景 ----------

    def _scene_by_name(self, name: str) -> SceneRule | None:
        target = normalize(name)
        for rule in self._rules:
            if normalize(rule.name) == target:
                return rule
        return None

    async def _scene(
        self,
        member,
        rule: SceneRule,
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
        settings: dict[str, Any],
        key: tuple[int, int] | None = None,
    ) -> RouteResult:
        if not self._allow_rate(member.id, int(settings["member_rate_limit_per_minute"])):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")

        actions: list[dict[str, Any]] = []
        for template in rule.actions:
            expanded = self._expand_action(template, states, resolver, view_patterns)
            if expanded is None:
                self._counters["error"] += 1
                return RouteResult(
                    status="error",
                    rule_id=rule.id,
                    reply=f"场景「{rule.name}」中有设备未找到，未执行任何动作。",
                )
            actions.extend(expanded)
        if not actions:
            self._counters["error"] += 1
            return RouteResult(
                status="error",
                rule_id=rule.id,
                reply=f"场景「{rule.name}」没有可执行的设备。",
            )

        guard = await self._guard.check(actions, member=member, source="chat_fast_path")
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "fast_path.denied",
                target=rule.name,
                detail={"rule_id": rule.id, "reasons": guard.reasons},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                rule_id=rule.id,
                reply=f"场景「{rule.name}」被安全策略拦截：{reason}",
            )
        if guard.requires_confirm:
            result = await self._proposal(
                member,
                ParsedIntent(kind="control", original=rule.name),
                guard,
            )
            result.rule_id = rule.id
            return result

        result = await self._execute(
            member,
            ParsedIntent(kind="control", original=rule.name),
            guard.actions,
            key or (member.id, 0),
        )
        result.rule_id = rule.id
        if result.status == "executed":
            template = rule.reply_template or f"已执行场景「{rule.name}」。"
            try:
                result.reply = template.format(count=len(guard.actions), name=rule.name)
            except (KeyError, IndexError, ValueError):
                result.reply = f"已执行场景「{rule.name}」。"
            self._rule_hits[f"scene:{rule.id}"] += 1
        await self._audit(
            member,
            "fast_path.scene",
            target=rule.name,
            detail={
                "rule_id": rule.id,
                "version": rule.version,
                "actions": actions,
                "status": result.status,
            },
        )
        return result

    # ---------- 情感类主观感受兜底 ----------

    async def _emotional(
        self,
        member,
        feeling: EmotionalFeeling,
        actions: list[dict[str, Any]],
        states: dict[str, dict],
        settings: dict[str, Any],
        key: tuple[int, int],
        reply_note: str = "",
    ) -> RouteResult | None:
        """按情感词映射出的动作执行；走与场景一致的安全策略与执行流程。"""
        if not self._allow_rate(member.id, int(settings["member_rate_limit_per_minute"])):
            self._counters["rate_limited"] += 1
            return RouteResult(status="denied", reply="操作太频繁了，请稍后再试。")

        guard = await self._guard.check(actions, member=member, source="chat_fast_path")
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:300]
            await self._audit(
                member,
                "fast_path.denied",
                target=feeling.matched_word,
                detail={"kind": feeling.kind, "reasons": guard.reasons},
            )
            self._counters["denied"] += 1
            return RouteResult(
                status="denied",
                reply=f"针对「{feeling.matched_word}」的调整被安全策略拦截：{reason}",
            )

        intent = ParsedIntent(kind="control", original=feeling.matched_word)
        if guard.requires_confirm:
            return await self._proposal(member, intent, guard)

        result = await self._execute(
            member, intent, guard.actions, key,
            reply=reply_note + self._emotional_reply(feeling, guard.actions),
        )
        if result.status == "executed":
            self._counters["emotional_executed"] += 1
        return result

    def _emotional_reply(
        self, feeling: EmotionalFeeling, actions: list[dict[str, Any]]
    ) -> str:
        """按感受给出一句贴合依据的完成语，避免复用通用"已打开/已关闭"。"""
        action = actions[0] if actions else {}
        service = action.get("service")
        data = action.get("data") or {}
        name = self._name_of(str(action.get("entity_id") or ""))

        if service == "set_temperature" and data.get("temperature") is not None:
            return f"觉得{feeling.matched_word}，已把{name}调到 {data['temperature']:g} 度。"
        if service == "set_hvac_mode":
            mode_label = {
                "heat": "制热", "cool": "制冷", "dry": "除湿", "fan_only": "换气",
            }.get(data.get("hvac_mode"), "对应模式")
            return f"觉得{feeling.matched_word}，已把{name}切到{mode_label}。"

        verb = "打开"
        if service in _OFF_SERVICES:
            verb = "关闭"
        elif service in _ON_SERVICES:
            verb = "打开"
        return f"针对「{feeling.matched_word}」，已{verb} {name}。"

    def _expand_action(
        self,
        template: dict[str, Any],
        states: dict[str, dict],
        resolver: EntityResolver,
        view_patterns: list[str] | None,
    ) -> list[dict[str, Any]] | None:
        domain = str(template.get("domain") or "").strip()
        service = str(template.get("service") or "").strip()
        if not domain or not service:
            return None
        data = dict(template.get("data") or {})
        target = template.get("target") or {"type": "domain_all", "domain": domain}
        target_type = target.get("type")

        if target_type == "entity":
            entity_id = str(target.get("entity_id") or "")
            if not entity_id:
                return None
            return [
                {"domain": domain, "service": service, "entity_id": entity_id, "data": data}
            ]
        if target_type == "domain_all":
            resolution = resolver.resolve(
                "",
                domain,
                states,
                explicit_all=True,
                view_patterns=view_patterns,
                want_control=True,
            )
            if not resolution.entities:
                return None
            return [
                {
                    "domain": domain,
                    "service": service,
                    "entity_id": ref.entity_id,
                    "data": data,
                }
                for ref in resolution.entities
            ]
        if target_type == "area":
            area_text = str(target.get("area") or "")
            resolution = resolver.resolve_in_area(
                area_text,
                domain,
                states,
                view_patterns=view_patterns,
                want_control=True,
            )
            if not resolution.entities:
                return None
            return [
                {
                    "domain": domain,
                    "service": service,
                    "entity_id": ref.entity_id,
                    "data": data,
                }
                for ref in resolution.entities
            ]
        return None

    # ---------- 工具 ----------

    def _build_actions(
        self, intent: ParsedIntent, entities: list[EntityRef]
    ) -> list[dict[str, Any]]:
        if not intent.service:
            return []
        data = dict(intent.data or {})
        return [
            {
                "domain": ref.domain,
                "service": intent.service,
                "entity_id": ref.entity_id,
                "data": dict(data),
            }
            for ref in entities
        ]

    def _filter_already_satisfied(
        self,
        intent: ParsedIntent,
        entities: list[EntityRef],
        states: dict[str, dict],
        settings: dict[str, Any],
    ) -> list[EntityRef]:
        if intent.service not in _OFF_SERVICES | _ON_SERVICES:
            return entities
        max_age = int(settings.get("state_max_age_seconds", 60))
        desired = "off" if intent.service in _OFF_SERVICES else "on"
        result = []
        for ref in entities:
            state = states.get(ref.entity_id)
            if state is None or not self._fresh(state, max_age):
                result.append(ref)
                continue
            current = str(state.get("state"))
            achieved = (
                current in ("off", "closed")
                if desired == "off"
                else current in ("on", "open")
            )
            if not achieved:
                result.append(ref)
        return result

    def _success_reply(
        self,
        intent: ParsedIntent,
        actions: list[dict[str, Any]],
        entities: list[EntityRef] | None = None,
    ) -> str:
        if not actions:
            return "已处理。"
        name = (
            entities[0].name
            if entities
            else self._name_of(str(actions[0].get("entity_id") or ""))
        )
        domain = str(actions[0].get("domain") or "")
        unit = UNIT_BY_DOMAIN.get(domain, "台设备")
        target = name if len(actions) == 1 else f"{len(actions)} {unit}"
        service = intent.service or str(actions[0].get("service") or "")
        data = intent.data or actions[0].get("data") or {}
        if service == "set_temperature" and data.get("temperature") is not None:
            return f"已把{target}调到 {data['temperature']:g} 度。"
        if service == "set_hvac_mode":
            mode_label = {
                "heat": "制热", "cool": "制冷", "dry": "除湿",
                "fan_only": "送风", "auto": "自动",
            }.get(data.get("hvac_mode"), "对应")
            return f"已把{target}切到{mode_label}模式。"
        if service == "turn_on" and data.get("brightness_pct") is not None:
            return f"已把{target}亮度调到 {data['brightness_pct']}%。"
        media_labels = {
            "volume_up": "音量调大", "volume_down": "音量调小",
            "media_play": "开始播放", "media_pause": "暂停播放",
            "media_next_track": "切到下一首", "media_previous_track": "切到上一首",
        }
        if service in media_labels:
            return f"已把{target}{media_labels[service]}。"
        if service == "volume_mute":
            return f"已把{target}{'静音' if data.get('is_volume_muted') else '取消静音'}。"
        verb = "关闭" if service in _OFF_SERVICES else "打开"
        if len(actions) == 1:
            return f"已{verb}{name}。"
        return f"已{verb} {len(actions)} {unit}。"

    def _name_of(self, entity_id: str) -> str:
        for alias in self._aliases:
            if alias.entity_id == entity_id:
                return alias.display_name or alias.alias
        return entity_id

    def _friendly(self, entity_id: str, states: dict[str, dict]) -> str:
        attributes = (states.get(entity_id) or {}).get("attributes") or {}
        return (
            attributes.get("friendly_name")
            or self._name_of(entity_id)
        )

    def _target_label(self, intent: ParsedIntent) -> str:
        if intent.service in _OFF_SERVICES:
            return "关着的"
        if intent.service in _ON_SERVICES:
            return "开着的"
        return "满足条件的"

    def _remember(
        self, key: tuple[int, int], intent: ParsedIntent, entities: list[EntityRef]
    ) -> None:
        ttl = int(self._settings().get("session_entity_ttl_seconds", 120))
        self._last[key] = {
            "intent": intent,
            "entities": entities,
            "expires": time.monotonic() + ttl,
        }

    def _allow_rate(self, member_id: int, limit: int) -> bool:
        now = time.monotonic()
        bucket = self._rate.setdefault(member_id, deque())
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    async def _states(self) -> dict[str, dict]:
        cache = getattr(self._adapter, "cache", None)
        if cache is None:
            return {}
        try:
            return await cache.snapshot()
        except Exception:  # noqa: BLE001 - 缓存异常按空状态处理，后续走慢路径
            logger.exception("fast_path.state_snapshot_failed")
            return {}

    async def _view_patterns(self, member) -> list[str] | None:
        if member.role == "admin":
            return None
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(MemberEntityPermission).where(
                        MemberEntityPermission.member_id == member.id,
                        MemberEntityPermission.can_view.is_(True),
                    )
                )
            ).all()
        return [row.entity_pattern for row in rows]

    def _area_of(self, entity_id: str) -> str | None:
        registry = getattr(self._adapter, "registry", None)
        area_of = getattr(registry, "area_of", None)
        return area_of(entity_id) if callable(area_of) else None

    def _area_name(self, area_id: str | None) -> str | None:
        if not area_id:
            return None
        registry = getattr(self._adapter, "registry", None)
        area_name = getattr(registry, "area_name", None)
        return area_name(area_id) if callable(area_name) else None

    @staticmethod
    def _fresh(state: dict, max_age: int) -> bool:
        raw = state.get("last_updated") or state.get("last_changed")
        if not raw:
            return True
        try:
            moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return True
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - moment).total_seconds()
        return 0 <= age <= max_age

    @staticmethod
    def _updated_label(state: dict) -> str:
        raw = state.get("last_updated") or state.get("last_changed")
        if not raw:
            return ""
        try:
            moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return ""
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone().strftime("%H:%M:%S")

    def _finish(self, result, started: float):
        if result is None:
            return None
        result.latency_ms = int((time.perf_counter() - started) * 1000)
        self._latencies.append(result.latency_ms)
        if result.rule_id is not None:
            self._rule_hits[f"scene:{result.rule_id}"] += 1
        return result

    async def _audit(
        self, member, action: str, *, target: str, detail: dict[str, Any]
    ) -> None:
        try:
            async with self._session_factory() as session:
                add_audit(
                    session,
                    member_id=getattr(member, "id", None),
                    action=action,
                    target=str(target)[:255],
                    detail=detail,
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - 审计失败不影响执行结果返回
            logger.exception("fast_path.audit_failed", action=action)

    async def _publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._sse is None:
            return
        try:
            await self._sse.publish(event_type, payload)
        except Exception:  # noqa: BLE001 - 推送失败不影响执行
            logger.exception("fast_path.sse_failed")

    def stats(self) -> dict[str, Any]:
        latencies = sorted(self._latencies)
        p50 = latencies[len(latencies) // 2] if latencies else 0
        p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0
        return {
            "enabled": self.enabled,
            "counters": dict(self._counters),
            "requests": sum(self._counters.values()),
            "latency_ms": {"p50": p50, "p95": p95, "samples": len(latencies)},
            "rule_hits": dict(self._rule_hits.most_common(20)),
            "fallback_reasons": dict(self._fallback_reasons.most_common(20)),
            "rules_loaded": len(self._rules),
            "aliases_loaded": len(self._aliases),
            "voice_loaded": self._voice is not None,
            "voice_entries": self._voice_entries,
            "quarantined_entries": self._quarantined_entries,
        }

    async def voice_directory(self) -> dict[str, Any]:
        registry = getattr(self._adapter, "registry", None)
        states = await self._states()
        floors = [
            {"id": floor_id, "name": item.get("name") or floor_id}
            for floor_id, item in (getattr(registry, "floors", {}) or {}).items()
        ]
        areas = [
            {
                "id": area_id,
                "name": item.get("name") or area_id,
                "floor_id": item.get("floor_id") or "",
            }
            for area_id, item in (getattr(registry, "areas", {}) or {}).items()
        ]
        floor_of = getattr(registry, "floor_of", None)
        area_of = getattr(registry, "area_of", None)
        aliases = {record.entity_id: record for record in self._aliases}

        def entry(entity_id: str, name: str, area_id: str, device_type: str) -> dict[str, Any]:
            return {
                "entity_id": entity_id,
                "name": name,
                "device_type": device_type,
                "area_id": area_id or "",
                "floor_id": (floor_of(entity_id) if callable(floor_of) else "") or "",
            }

        entities: dict[str, dict[str, Any]] = {}
        for entity_id, state in states.items():
            capability = build_capability(entity_id, state or {})
            if not capability.device_type or not capability.controllable:
                continue
            record = aliases.get(entity_id)
            name = (record.display_name or record.alias) if record else capability.name
            area_id = (
                (record.area_id if record else "")
                or (area_of(entity_id) if callable(area_of) else "")
                or capability.area_id
                or ""
            )
            entities[entity_id] = entry(entity_id, name, area_id, capability.device_type)
        for record in self._aliases:
            if record.entity_id in entities:
                continue
            name = record.display_name or record.alias
            capability = build_capability(
                record.entity_id,
                states.get(record.entity_id) or {},
                name=name,
                area_id=record.area_id,
            )
            entities[record.entity_id] = entry(
                record.entity_id,
                name,
                record.area_id
                or (area_of(record.entity_id) if callable(area_of) else "")
                or "",
                capability.device_type,
            )
        listed = sorted(entities.values(), key=lambda item: (item["area_id"], item["name"]))
        return {"floors": floors, "areas": areas, "entities": listed}
