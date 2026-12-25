"""RagAccumulationService：常识库自动积累（对话 + 执行反馈双闭环）。

候选池口径（高置信事实型，不直接入库）：
- 对话通道 record_from_chat：LLM 抽取的偏好，confidence >= chat_min_confidence 且为 declare 才进候选；
- 反馈通道 _maybe_feedback_candidate：同一动作被用户确认 >= feedback_accumulate_threshold 次进候选；
- 每天到点 aggregate_daily 把 pending 候选聚合成一条用户确认提案；
- 用户 approve 后 apply_approved 才真正写入向量常识库（RagService.upsert）；
- 用户 reject 后候选置 dismissed，不再提议。

安全：本服务只写 rag_candidate / rag_knowledge，绝不直接执行设备动作。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.chat.schema import MemoryExtractionItem
from app.db.models import Member, Proposal, RagCandidate, RagKnowledge, UserFeedback
from app.fastpath.schedule import _next_moment

logger = structlog.get_logger(__name__)

RAG_ACCUMULATION_SOURCE = "rag_accumulation"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


def _candidate_dedupe_key(title: str, content: str, source: str) -> str:
    """同一实质内容（标题+正文，归一化）同来源只保留一条候选；再次出现即频次累加。"""
    blob = f"{_norm(title)}|{_norm(content)}|{source}"
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _feedback_dedupe_key(signature: str) -> str:
    return hashlib.sha1(f"feedback:{signature}".encode("utf-8")).hexdigest()


class RagAccumulationService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        config,
        proposal_service,
        rag_service,
        notify_fn: Callable[[Member, dict[str, Any]], Any] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._config = config
        self._proposals = proposal_service
        self._rag = rag_service
        self._notify_fn = notify_fn
        self.next_run_at: datetime | None = None

    # ---------- 配置 ----------

    def _settings(self) -> dict[str, Any]:
        return self._config.rag_accumulation_settings()

    def enabled(self) -> bool:
        return bool(self._settings().get("enabled"))

    # ---------- 候选写入（对话通道） ----------

    async def record_from_chat(self, member_id: int | None, item: MemoryExtractionItem) -> None:
        """对话慢路径的候选入口：达标的高置信事实型 declare 才进候选池。

        不达标（confidence < chat_min_confidence）或 withdraw 静默跳过；
        重复出现同 key 的候选只做频次累加，不重复建行。
        """
        if not self.enabled():
            return
        if item.intent != "declare":
            return
        settings = self._settings()
        min_conf = float(settings.get("chat_min_confidence", 0.85))
        if item.confidence < min_conf:
            logger.info(
                "rag.accumulate.chat_skipped_low_conf",
                key=item.key,
                confidence=item.confidence,
                min_conf=min_conf,
            )
            return
        title = item.key
        content = (item.value or "").strip() or item.key
        candidate_member_id = member_id if item.scope == "member" else None
        try:
            await self._upsert_candidate(
                dedupe_key=_candidate_dedupe_key(title, content, "chat"),
                title=title,
                content=content,
                tags=str(item.key.split(".")[0]) if "." in item.key else "",
                member_id=candidate_member_id,
                source="chat",
                confidence=item.confidence,
            )
        except Exception:  # noqa: BLE001 - 候选写入绝不能影响对话
            logger.exception("rag.accumulate.chat_failed", key=item.key)

    # ---------- 候选写入（执行反馈通道） ----------

    async def maybe_feedback_candidate(self, proposal_id: int, member: Member) -> None:
        """approve 成功路径调用：同一动作被确认达阈值才进候选（成员私有）。"""
        if not self.enabled():
            return
        settings = self._settings()
        threshold = int(settings.get("feedback_accumulate_threshold", 3))
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None or proposal.source == RAG_ACCUMULATION_SOURCE:
                return
            signatures = self._signatures_of(proposal)
            if not signatures:
                return
            rows = {
                row.action_signature: row
                for row in (
                    await session.execute(
                        select(UserFeedback).where(
                            UserFeedback.member_id == member.id,
                            UserFeedback.event_type == "proposal",
                        )
                    )
                )
                .scalars()
                .all()
            }
        entity_id = proposal.entity_id or ""
        for signature in signatures:
            row = rows.get(signature)
            if row is None or row.decision != "approved" or row.count < threshold:
                continue
            title = entity_id or f"{proposal.event_type or '动作'}"
            content = (proposal.suggestion or "").strip() or f"{entity_id} {proposal.event_type or 'proposal'}"
            domain = entity_id.split(".")[0] if entity_id else ""
            try:
                await self._upsert_candidate(
                    dedupe_key=_feedback_dedupe_key(signature),
                    title=title,
                    content=content,
                    tags=domain or "feedback",
                    member_id=member.id,
                    source="feedback",
                    confidence=1.0,
                )
            except Exception:  # noqa: BLE001
                logger.exception("rag.accumulate.feedback_failed", signature=signature)

    # ---------- 候选 upsert（频次累加 / 状态护栏） ----------

    async def _upsert_candidate(
        self,
        *,
        dedupe_key: str,
        title: str,
        content: str,
        tags: str,
        member_id: int | None,
        source: str,
        confidence: float,
    ) -> None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(RagCandidate).where(RagCandidate.dedupe_key == dedupe_key)
                )
            ).scalars().first()
            now = _utcnow()
            if row is None:
                session.add(
                    RagCandidate(
                        title=title,
                        content=content,
                        tags=tags,
                        member_id=member_id,
                        source=source,
                        confidence=confidence,
                        frequency=1,
                        dedupe_key=dedupe_key,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.commit()
                logger.info("rag.accumulate.candidate_new", dedupe_key=dedupe_key, source=source)
            elif row.status == "pending":
                # 同源同内容再出现 = 更稳定的事实：频次累加、置信度取最大
                row.frequency += 1
                row.confidence = max(row.confidence, confidence)
                row.updated_at = now
                await session.commit()
                logger.info("rag.accumulate.candidate_bump", dedupe_key=dedupe_key, frequency=row.frequency)
            # approved（已入库）/ dismissed（用户驳回）：护栏，不再重复累积

    # ---------- 每日聚合 ----------

    async def aggregate_daily(self) -> bool:
        """把 pending 候选汇成一条「常识积累」确认提案。无内容返回 False 不建提案。"""
        if not self.enabled():
            return False
        settings = self._settings()
        cap = max(1, int(settings.get("proposal_cap", 10)))
        expire_hours = max(1, int(settings.get("expire_hours", 24)))
        confirm_member_id = settings.get("confirm_member_id") or ""

        async with self._session_factory() as session:
            candidates = (
                (await session.execute(select(RagCandidate).where(RagCandidate.status == "pending")))
                .scalars()
                .all()
            )
            if not candidates:
                logger.info("rag.accumulate.empty")
                return False

            # 在库排除：任何库内条目与候选内容归一化相同即视为已下沉
            lib_pairs = {
                (_norm(r.title), _norm(r.content))
                for r in (
                    await session.execute(select(RagKnowledge.title, RagKnowledge.content))
                ).all()
            }
            # 重复提案排除：已有活跃（pending）常识提案里包含的候选不再重复提议
            active_ids: set[int] = set()
            active = (
                (
                    await session.execute(
                        select(Proposal).where(
                            Proposal.source == RAG_ACCUMULATION_SOURCE,
                            Proposal.status == "pending",
                        )
                    )
                )
                .scalars()
                .all()
            )
            for proposal in active:
                for action in self._loads(proposal.actions_json):
                    cid = action.get("id") if isinstance(action, dict) else None
                    if isinstance(cid, int):
                        active_ids.add(cid)

        picked: list[RagCandidate] = []
        excluded_lib = 0
        excluded_dup = 0
        for candidate in candidates:
            if candidate.id in active_ids:
                excluded_dup += 1
                continue
            if (_norm(candidate.title), _norm(candidate.content)) in lib_pairs:
                excluded_lib += 1
                continue
            picked.append(candidate)

        if not picked:
            logger.info(
                "rag.accumulate.no_new",
                total=len(candidates),
                excluded_lib=excluded_lib,
                excluded_dup=excluded_dup,
            )
            return False

        picked.sort(key=lambda c: (c.frequency, c.confidence), reverse=True)
        picked = picked[:cap]

        actions: list[dict[str, Any]] = [
            {
                "kind": "rag_entry",
                "id": c.id,
                "title": c.title,
                "content": c.content,
                "tags": c.tags,
                "source": c.source,
                "member_id": c.member_id,
            }
            for c in picked
        ]
        source_label = {"chat": "对话", "feedback": "反馈"}
        suggestion = "系统发现 {n} 条可沉淀的家庭常识，确认后写入常识库：\n{items}".format(
            n=len(picked),
            items="\n".join(
                f"• {c.title}（{source_label.get(c.source, c.source)}×{c.frequency}）"
                for c in picked
            ),
        )
        thought = (
            f"rag.accumulate 候选 {len(candidates)} 条：在库排除 {excluded_lib}，"
            f"活跃提案排除 {excluded_dup}，入选 {len(picked)}（按频次降序取前 {cap}）"
        )

        proposal, outcome = await self._proposals.create(
            entity_id="",
            event_type=RAG_ACCUMULATION_SOURCE,
            actions=actions,
            thought=thought,
            suggestion=suggestion,
            risk_level="low",
            risk_source="auto",
            trace_id=f"rag-{_utcnow().strftime('%Y%m%d%H%M%S')}",
            member_id=int(confirm_member_id) if str(confirm_member_id) else None,
            source=RAG_ACCUMULATION_SOURCE,
            expire_at=_utcnow() + timedelta(hours=expire_hours),
        )
        if outcome == "duplicate":
            return False
        if proposal is not None and self._notify_fn is not None and str(confirm_member_id):
            member = await self._get_member(int(confirm_member_id))
            if member is not None:
                try:
                    await self._notify_fn(member, proposal)
                except Exception:  # noqa: BLE001 - 推送失败不影响聚合结果
                    logger.exception("rag.accumulate.notify_failed", proposal_id=proposal.get("id"))
        # 提案创建完即发 SSE，让网页面板实时可见（create 本身不 publish）
        if proposal is not None:
            await self._proposals._publish("proposal.created", proposal)
        self._proposals._count("rag_accumulated")
        logger.info(
            "rag.accumulate.proposal_created",
            proposal_id=proposal.get("id") if proposal else None,
            count=len(picked),
        )
        return True

    # ---------- 常驻日循环 ----------

    async def run_daily(self, interval_seconds: float = 60.0) -> None:
        """后台常驻：按配置 daily_time 到点聚合，失败仅记日志，模仿 run_sweeper 容错。"""
        interval = max(1.0, float(interval_seconds))
        last_target: datetime | None = None
        while True:
            try:
                settings = self._settings()
                hh, _, mm = str(settings.get("daily_time", "20:00")).partition(":")
                target = _next_moment(int(hh), int(mm))
                self.next_run_at = target
                if self.enabled() and target != last_target and _utcnow() >= target:
                    await asyncio.create_task(self.aggregate_daily())
                    last_target = target
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 聚合失败不能终止后台任务
                logger.exception("rag.accumulate.daily_failed")
            await asyncio.sleep(interval)

    # ---------- 提案审批落定 ----------

    async def apply_approved(self, proposal: Proposal) -> None:
        """用户确认常识提案：逐条写入向量库（source=auto_chat/auto_feedback），候选状态落定 approved。"""
        if proposal is None:
            return
        for action in self._loads(proposal.actions_json):
            if not isinstance(action, dict) or action.get("kind") != "rag_entry":
                continue
            entry_id = action.get("id")
            title = action.get("title") or ""
            content = action.get("content") or ""
            tags = action.get("tags") or ""
            member_id = action.get("member_id")
            source = "auto_feedback" if action.get("source") == "feedback" else "auto_chat"
            if not entry_id or not isinstance(entry_id, int):
                continue
            async with self._session_factory() as session:
                candidate = await session.get(RagCandidate, entry_id)
                if candidate is None or candidate.status != "pending":
                    continue
            # 先入库（内部独立事务，embedding 全链路 fail-safe 不抛错），成功后候选落定
            await self._rag.upsert(
                title=title,
                content=content,
                tags=tags,
                member_id=member_id,
                source=source,
            )
            async with self._session_factory() as session:
                candidate = await session.get(RagCandidate, entry_id)
                if candidate is not None and candidate.status == "pending":
                    candidate.status = "approved"
                    candidate.updated_at = _utcnow()
                    await session.commit()
            logger.info("rag.accumulate.applied", entry_id=entry_id, source=source)

    async def apply_rejected(self, proposal: Proposal) -> None:
        """用户驳回常识提案：候选置 dismissed，不再重复提议。"""
        if proposal is None:
            return
        for action in self._loads(proposal.actions_json):
            if not isinstance(action, dict) or action.get("kind") != "rag_entry":
                continue
            entry_id = action.get("id")
            if not isinstance(entry_id, int):
                continue
            async with self._session_factory() as session:
                candidate = await session.get(RagCandidate, entry_id)
                if candidate is not None and candidate.status == "pending":
                    candidate.status = "dismissed"
                    candidate.updated_at = _utcnow()
                    await session.commit()
        logger.info("rag.accumulate.dismissed", proposal_id=proposal.id if proposal.id else None)

    # ---------- 内部 ----------

    async def _get_member(self, member_id: int) -> Member | None:
        async with self._session_factory() as session:
            return await session.get(Member, member_id)

    @staticmethod
    def _loads(value: str | None) -> Any:
        if value is None:
            return []
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return []

    @staticmethod
    def _signatures_of(proposal: Proposal) -> list[str]:
        from app.safety.guard import action_signature

        signatures = []
        for action in RagAccumulationService._loads(proposal.actions_json):
            if not isinstance(action, dict):
                continue
            try:
                service = f"{action['domain']}.{action['service']}"
            except (KeyError, TypeError):
                continue
            signatures.append(
                action_signature(service, action.get("entity_id"), action.get("data") or {})
            )
        return signatures