from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Member, Proposal, UserFeedback
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

STATES = {
    "pending",
    "approved",
    "executing",
    "executed",
    "failed",
    "rejected",
    "timeout",
    "cancelled",
    "superseded",
}
TERMINAL = {"executed", "failed", "rejected", "timeout", "cancelled", "superseded"}


def proposal_signature(actions: list[dict[str, Any]]) -> str:
    blob = json.dumps(actions, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def dedupe_key(entity_id: str, event_type: str, actions: list[dict[str, Any]]) -> str:
    return hashlib.sha1(
        f"{entity_id}|{event_type}|{proposal_signature(actions)}".encode("utf-8")
    ).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ProposalError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def serialize(proposal: Proposal) -> dict[str, Any]:
    return {
        "id": proposal.id,
        "dedupe_key": proposal.dedupe_key,
        "event_log_id": proposal.event_log_id,
        "entity_id": proposal.entity_id,
        "trace_id": proposal.trace_id,
        "source": proposal.source,
        "risk_level": proposal.risk_level,
        "risk_source": proposal.risk_source,
        "grade": proposal.grade,
        "timeout_default": proposal.timeout_default,
        "thought": proposal.thought,
        "suggestion": proposal.suggestion,
        "actions": _loads(proposal.actions_json),
        "status": proposal.status,
        "member_id": proposal.member_id,
        "expire_at": _iso(proposal.expire_at),
        "approved_at": _iso(proposal.approved_at),
        "executed_at": _iso(proposal.executed_at),
        "operated_at": _iso(proposal.operated_at),
        "execution_result": _loads(proposal.execution_result, raw=True),
        "reject_reason": proposal.reject_reason,
        "created_at": _iso(proposal.created_at),
        "updated_at": _iso(proposal.updated_at),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _loads(value: str | None, *, raw: bool = False) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value if raw else []


async def process_expired_proposals(
    session: AsyncSession, now: datetime | None = None
) -> dict[str, Any]:
    """推进过期 pending 提案，不直接执行设备动作。

    仅 grade=L2a 且 timeout_default=execute 的提案复用 approved 状态，
    表示已按超时默认授权、等待后续 ActionGuard 执行路径处理；其余转 timeout。
    每条状态迁移用 CAS 防并发重复处理，并与审计同事务提交。
    """
    current = now or _utcnow()
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    rows = list(
        (
            await session.execute(
                select(Proposal.id, Proposal.grade, Proposal.timeout_default, Proposal.member_id)
                .where(Proposal.status == "pending", Proposal.expire_at < current)
                .order_by(Proposal.expire_at, Proposal.id)
            )
        ).all()
    )
    auto_approved_ids: list[int] = []
    timed_out_ids: list[int] = []
    for proposal_id, grade, timeout_default, member_id in rows:
        auto_execute = grade == "L2a" and timeout_default == "execute"
        new_status = "approved" if auto_execute else "timeout"
        values: dict[str, Any] = {
            "status": new_status,
            "operated_at": current,
            "updated_at": current,
        }
        if auto_execute:
            values["approved_at"] = current
            values["execution_result"] = json.dumps(
                {
                    "auto_approved": True,
                    "reason": "timeout_default_execute",
                    "grade": grade,
                    "pending_execution": True,
                },
                ensure_ascii=False,
            )
        result = await session.execute(
            update(Proposal)
            .where(Proposal.id == proposal_id, Proposal.status == "pending")
            .values(**values)
        )
        if not result.rowcount:
            continue
        add_audit(
            session,
            member_id=member_id,
            action=(
                "proposal.timeout_auto_approved" if auto_execute else "proposal.timeout"
            ),
            target=f"proposal:{proposal_id}",
            detail={
                "grade": grade,
                "timeout_default": timeout_default,
                "from_status": "pending",
                "to_status": new_status,
                "pending_execution": auto_execute,
            },
        )
        await session.commit()
        (auto_approved_ids if auto_execute else timed_out_ids).append(proposal_id)
    return {
        "scanned": len(rows),
        "auto_approved": len(auto_approved_ids),
        "timed_out": len(timed_out_ids),
        "auto_approved_ids": auto_approved_ids,
        "timed_out_ids": timed_out_ids,
    }

class ProposalService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        config,
        adapter=None,
        guard=None,
        sse=None,
    ) -> None:
        self._session_factory = session_factory
        self._config = config
        self._adapter = adapter
        self._guard = guard
        self._sse = sse
        self.counters: dict[str, int] = {}

    # ---------- 查询 ----------

    async def get(self, proposal_id: int) -> dict[str, Any]:
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            return serialize(proposal)

    async def list(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        risk_level: str | None = None,
    ) -> dict[str, Any]:
        page = max(1, page)
        page_size = max(1, min(100, page_size))
        conditions = []
        if status:
            conditions.append(Proposal.status == status)
        if risk_level:
            conditions.append(Proposal.risk_level == risk_level)
        async with self._session_factory() as session:
            total = await session.scalar(
                select(func.count()).select_from(Proposal).where(*conditions)
            )
            rows = (
                (
                    await session.execute(
                        select(Proposal)
                        .where(*conditions)
                        .order_by(Proposal.created_at.desc())
                        .offset((page - 1) * page_size)
                        .limit(page_size)
                    )
                )
                .scalars()
                .all()
            )
        return {
            "items": [serialize(row) for row in rows],
            "total": int(total or 0),
            "page": page,
            "page_size": page_size,
        }

    # ---------- 创建 ----------

    async def create(
        self,
        *,
        entity_id: str,
        event_type: str,
        actions: list[dict[str, Any]],
        thought: str,
        suggestion: str,
        risk_level: str,
        risk_source: str,
        trace_id: str,
        member_id: int | None,
        source: str = "proposal",
        event_log_id: int | None = None,
        grade: str = "L2b",
        timeout_default: str = "skip",
        auto_execute: bool = False,
    ) -> tuple[dict[str, Any] | None, str]:
        settings = self._config.global_settings()
        now = _utcnow()
        key = dedupe_key(entity_id, event_type, actions)
        dedupe_seconds = int(settings.get("proposal_dedupe_seconds", 600))
        timeout_seconds = int(settings.get("proposal_timeout_seconds", 900))

        async with self._session_factory() as session:
            existing = (
                (
                    await session.execute(
                        select(Proposal).where(
                            Proposal.dedupe_key == key, Proposal.status == "pending"
                        )
                    )
                )
                .scalars()
                .all()
            )
            cutoff = now - timedelta(seconds=dedupe_seconds)
            if any(row.created_at >= cutoff for row in existing):
                self._count("duplicate")
                return None, "duplicate"
            for row in existing:
                await self._cas(session, row.id, "pending", "superseded")

            proposal = Proposal(
                dedupe_key=key,
                event_log_id=event_log_id,
                entity_id=entity_id,
                trace_id=trace_id,
                source=source,
                risk_level=risk_level,
                risk_source=risk_source,
                grade=grade,
                timeout_default=timeout_default,
                thought=thought,
                suggestion=suggestion,
                actions_json=json.dumps(actions, ensure_ascii=False),
                # L1/已授权自动执行：直接进 approved 待消费，不等人工审批
                status="approved" if auto_execute else "pending",
                approved_at=now if auto_execute else None,
                execution_result=(
                    json.dumps(
                        {"auto_approved": True, "reason": "grade_auto_execute",
                         "grade": grade, "pending_execution": True},
                        ensure_ascii=False,
                    )
                    if auto_execute else None
                ),
                member_id=member_id,
                expire_at=now + timedelta(seconds=timeout_seconds),
                created_at=now,
                updated_at=now,
            )
            session.add(proposal)
            await session.commit()
            await session.refresh(proposal)
            self._count("created")
            return serialize(proposal), "created"

    async def in_cooldown(self, member_id: int | None, signatures: list[str]) -> bool:
        if member_id is None or not signatures:
            return False
        settings = self._config.global_settings()
        threshold = int(settings.get("feedback_reject_threshold", 2))
        cooldown = int(settings.get("feedback_cooldown_seconds", 3600))
        cutoff = _utcnow() - timedelta(seconds=cooldown)
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(UserFeedback).where(
                            UserFeedback.member_id == member_id,
                            UserFeedback.action_signature.in_(tuple(set(signatures))),
                        )
                    )
                )
                .scalars()
                .all()
            )
        return any(
            row.consecutive_rejects >= threshold and row.last_triggered_at >= cutoff
            for row in rows
        )

    # ---------- 审批 ----------

    async def approve(self, proposal_id: int, member) -> dict[str, Any]:
        now = _utcnow()
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            if not await self._cas(
                session, proposal.id, "pending", "approved", approved_at=now
            ):
                raise ProposalError(409, "proposal was already handled")
            await session.refresh(proposal)
            actions = _loads(proposal.actions_json)
            event_type = "proposal"
            trace_suggestion = proposal.suggestion

        if self._guard is None or self._adapter is None:
            await self._fail(proposal_id, "execution is not available")
            raise ProposalError(503, "execution is not available")

        guard = await self._guard.check(actions, member=member, source="proposal")
        if not guard.passed:
            reason = "; ".join(guard.reasons)[:500]
            await self._fail(proposal_id, reason)
            raise ProposalError(422, f"action guard rejected: {reason}")

        if not await self._cas(None, proposal_id, "approved", "executing"):
            raise ProposalError(409, "proposal was already handled")

        results: list[dict[str, Any]] = []
        ok = True
        for action in actions:
            payload = dict(action.get("data") or {})
            if action.get("entity_id"):
                payload["entity_id"] = action["entity_id"]
            try:
                output = await self._adapter.call_service(
                    str(action.get("domain")), str(action.get("service")), payload
                )
                results.append({"action": action, "ok": True, "result": output})
            except Exception as exc:  # noqa: BLE001 - 单条失败即整体失败，不自动重试
                ok = False
                results.append({"action": action, "ok": False, "error": str(exc)[:300]})
                break

        final_status = "executed" if ok else "failed"
        await self._cas(
            None,
            proposal_id,
            "executing",
            final_status,
            executed_at=_utcnow() if ok else None,
            execution_result=json.dumps(results, ensure_ascii=False)[:4000],
        )
        if member is not None:
            await self.record_feedback(
                member.id,
                guard.signatures,
                event_type,
                "approved" if ok else "failed",
            )
        updated = await self.get(proposal_id)
        self._count(final_status)
        await self._publish("proposal.updated", updated)
        logger.info(
            "proposal.executed",
            proposal_id=proposal_id,
            status=final_status,
            suggestion=trace_suggestion,
        )
        return updated

    async def reject(self, proposal_id: int, member, reason: str | None = None) -> dict[str, Any]:
        now = _utcnow()
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            signatures = self._signatures_of(proposal)
            if not await self._cas(
                session,
                proposal_id,
                "pending",
                "rejected",
                reject_reason=(reason or "")[:255],
                operated_at=now,
            ):
                raise ProposalError(409, "proposal was already handled")
        if member is not None:
            await self.record_feedback(member.id, signatures, "proposal", "rejected")
        updated = await self.get(proposal_id)
        self._count("rejected")
        await self._publish("proposal.updated", updated)
        return updated

    async def cancel(self, proposal_id: int, member) -> dict[str, Any]:
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            if not await self._cas(session, proposal_id, "pending", "cancelled", operated_at=_utcnow()):
                raise ProposalError(409, "proposal was already handled")
        updated = await self.get(proposal_id)
        self._count("cancelled")
        await self._publish("proposal.updated", updated)
        return updated

    # ---------- 待自动执行消费与一键撤销（V1.8 二期） ----------

    @staticmethod
    def _reverse_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """推导反向动作：优先用动作自带 reverse，其次开关类互逆；推导不出则不编造。"""
        swap = {"turn_on": "turn_off", "turn_off": "turn_on",
                "open_cover": "close_cover", "close_cover": "open_cover"}
        reversed_actions: list[dict[str, Any]] = []
        for action in reversed(actions):
            if isinstance(action.get("reverse"), dict):
                reversed_actions.append(action["reverse"])
            elif action.get("service") in swap:
                reversed_actions.append({
                    "domain": action.get("domain"),
                    "service": swap[action["service"]],
                    "entity_id": action.get("entity_id"),
                    "data": {},
                })
        return reversed_actions

    async def _run_actions(self, actions: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
        results: list[dict[str, Any]] = []
        for action in actions:
            payload = dict(action.get("data") or {})
            if action.get("entity_id"):
                payload["entity_id"] = action["entity_id"]
            try:
                output = await self._adapter.call_service(
                    str(action.get("domain")), str(action.get("service")), payload
                )
                results.append({"action": action, "ok": True, "result": output})
            except Exception as exc:  # noqa: BLE001 - 单条失败即整体失败，不自动重试
                results.append({"action": action, "ok": False, "error": str(exc)[:300]})
                return False, results
        return True, results

    async def process_auto_approved(self) -> dict[str, Any]:
        """消费待自动执行提案（L2a 超时默认执行 / L1 直达 approved）。

        逐条过 ActionGuard，校验通过才执行转 executed，失败转 failed 并审计。
        无 guard/adapter 时不消费、保持待执行，不假装成功。
        """
        summary = {"scanned": 0, "executed": 0, "failed": 0, "skipped": 0}
        if self._guard is None or self._adapter is None:
            return summary
        async with self._session_factory() as session:
            rows = (
                (await session.execute(
                    select(Proposal).where(Proposal.status == "approved")
                    .order_by(Proposal.approved_at, Proposal.id)
                )).scalars().all()
            )
            pending = []
            for row in rows:
                result = _loads(row.execution_result, raw=True)
                if isinstance(result, dict) and result.get("pending_execution"):
                    pending.append((row.id, row.member_id, row.grade))
        summary["scanned"] = len(pending)
        for proposal_id, member_id, grade in pending:
            member = None
            if member_id is not None:
                async with self._session_factory() as session:
                    member = await session.get(Member, member_id)
            async with self._session_factory() as session:
                proposal = await session.get(Proposal, proposal_id)
                actions = _loads(proposal.actions_json) if proposal else []
            guard = await self._guard.check(actions, member=member, source="proposal_auto")
            if not guard.passed:
                reason = "; ".join(guard.reasons)[:500]
                if await self._cas(None, proposal_id, "approved", "failed",
                                   execution_result=json.dumps(
                                       {"auto_executed": False, "error": reason},
                                       ensure_ascii=False)):
                    await self._audit(member_id, "proposal.auto_execute_failed",
                                      proposal_id, {"grade": grade, "reason": reason})
                    summary["failed"] += 1
                else:
                    summary["skipped"] += 1
                continue
            if not await self._cas(None, proposal_id, "approved", "executing"):
                summary["skipped"] += 1
                continue
            ok, results = await self._run_actions(actions)
            final_status = "executed" if ok else "failed"
            payload = {
                "auto_executed": ok,
                "grade": grade,
                "results": results,
                "reverse_actions": self._reverse_actions(actions) if ok else [],
            }
            await self._cas(
                None, proposal_id, "executing", final_status,
                executed_at=_utcnow() if ok else None,
                execution_result=json.dumps(payload, ensure_ascii=False)[:8000],
            )
            await self._audit(member_id, f"proposal.auto_{final_status}",
                              proposal_id, {"grade": grade})
            summary[final_status] += 1
            await self._publish("proposal.updated", await self.get(proposal_id))
        if summary["executed"]:
            self._count("auto_executed", summary["executed"])
        if summary["failed"]:
            self._count("auto_failed", summary["failed"])
        return summary

    async def undo(self, proposal_id: int, member) -> dict[str, Any]:
        """一键撤销已自动执行的提案：按记录的反向动作经 ActionGuard 执行。

        无反向信息明确返回不可撤销原因；撤销写审计并计入反馈（undone，供降档）。
        """
        async with self._session_factory() as session:
            proposal = await session.get(Proposal, proposal_id)
            if proposal is None:
                raise ProposalError(404, "proposal not found")
            status, result = proposal.status, _loads(proposal.execution_result, raw=True)
            signatures = self._signatures_of(proposal)
        if status != "executed" or not isinstance(result, dict) or not result.get("auto_executed"):
            raise ProposalError(409, "只有已自动执行的提案可一键撤销")
        if result.get("undone"):
            raise ProposalError(409, "该提案已撤销")
        reverse = result.get("reverse_actions") or []
        if not reverse:
            raise ProposalError(422, "无反向动作信息，无法自动撤销，请手动调整")
        if self._guard is None or self._adapter is None:
            raise ProposalError(503, "execution is not available")
        guard = await self._guard.check(reverse, member=member, source="proposal_undo")
        if not guard.passed:
            raise ProposalError(422, f"action guard rejected: {'; '.join(guard.reasons)[:500]}")
        ok, results = await self._run_actions(reverse)
        if not ok:
            await self._audit(getattr(member, "id", None), "proposal.undo_failed",
                              proposal_id, {"results": results})
            raise ProposalError(502, "撤销执行失败，请手动调整")
        result["undone"] = True
        result["undo_results"] = results
        async with self._session_factory() as session:
            await session.execute(
                update(Proposal).where(Proposal.id == proposal_id)
                .values(execution_result=json.dumps(result, ensure_ascii=False)[:8000],
                        operated_at=_utcnow(), updated_at=_utcnow())
            )
            add_audit(session, member_id=getattr(member, "id", None),
                      action="proposal.undone", target=f"proposal:{proposal_id}",
                      detail={"reverse_actions": reverse})
            await session.commit()
        if member is not None:
            await self.record_feedback(member.id, signatures, "proposal", "undone")
        self._count("undone")
        updated = await self.get(proposal_id)
        await self._publish("proposal.updated", updated)
        return updated

    async def _audit(self, member_id, action: str, proposal_id: int, detail: dict) -> None:
        async with self._session_factory() as session:
            add_audit(session, member_id=member_id, action=action,
                      target=f"proposal:{proposal_id}", detail=detail)
            await session.commit()

    # ---------- 超时扫描 ----------

    async def sweep_expired(self) -> int:
        async with self._session_factory() as session:
            result = await process_expired_proposals(session)
        for proposal_id in result["auto_approved_ids"]:
            await self._publish(
                "proposal.updated",
                {"proposal_id": proposal_id, "status": "approved", "auto_approved": True},
            )
        for proposal_id in result["timed_out_ids"]:
            await self._publish(
                "proposal.updated", {"proposal_id": proposal_id, "status": "timeout"}
            )
        processed = result["auto_approved"] + result["timed_out"]
        # 超时转待自动执行的提案同轮消费（过 ActionGuard 才执行）
        consumed = await self.process_auto_approved()
        if result["auto_approved"]:
            self._count("timeout_auto_approved", result["auto_approved"])
        if result["timed_out"]:
            self._count("timeout", result["timed_out"])
        if processed:
            logger.info(
                "proposal.expired_processed",
                auto_approved=result["auto_approved"],
                timed_out=result["timed_out"],
            )
        return processed

    async def run_sweeper(self, interval: float = 30.0) -> None:
        while True:
            try:
                await asyncio.sleep(interval)
                await self.sweep_expired()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 扫描失败不能终止后台任务
                logger.exception("proposal.sweep_failed")

    # ---------- 反馈记忆 ----------

    async def record_feedback(
        self,
        member_id: int,
        signatures: list[str],
        event_type: str,
        decision: str,
    ) -> None:
        if not signatures:
            return
        rejected = decision in ("rejected", "undone")  # 撤销与拒绝同为负反馈，喂降档
        now = _utcnow()
        try:
            async with self._session_factory() as session:
                for signature in dict.fromkeys(signatures):
                    row = await session.scalar(
                        select(UserFeedback).where(
                            UserFeedback.member_id == member_id,
                            UserFeedback.action_signature == signature,
                            UserFeedback.event_type == event_type,
                        )
                    )
                    if row is None:
                        session.add(
                            UserFeedback(
                                member_id=member_id,
                                event_type=event_type,
                                action_signature=signature,
                                decision=decision,
                                count=1,
                                consecutive_rejects=1 if rejected else 0,
                                last_triggered_at=now,
                            )
                        )
                    else:
                        row.count += 1
                        row.decision = decision
                        row.consecutive_rejects = row.consecutive_rejects + 1 if rejected else 0
                        row.last_triggered_at = now
                await session.commit()
        except Exception:  # noqa: BLE001 - 反馈写失败不影响审批结果
            logger.exception("proposal.feedback.write_failed")

    # ---------- 内部 ----------

    @staticmethod
    def _signatures_of(proposal: Proposal) -> list[str]:
        from app.safety.guard import action_signature

        signatures = []
        for action in _loads(proposal.actions_json):
            try:
                service = f"{action['domain']}.{action['service']}"
            except (KeyError, TypeError):
                continue
            signatures.append(
                action_signature(service, action.get("entity_id"), action.get("data") or {})
            )
        return signatures

    async def _cas(
        self,
        session: AsyncSession | None,
        proposal_id: int,
        expected: str,
        new: str,
        **values: Any,
    ) -> bool:
        if session is None:
            async with self._session_factory() as own_session:
                return await self._cas(own_session, proposal_id, expected, new, **values)
        values.setdefault("operated_at", _utcnow())
        values.setdefault("updated_at", _utcnow())
        result = await session.execute(
            update(Proposal)
            .where(Proposal.id == proposal_id, Proposal.status == expected)
            .values(status=new, **values)
        )
        await session.commit()
        return bool(result.rowcount)

    async def _fail(self, proposal_id: int, reason: str) -> None:
        await self._cas(
            None,
            proposal_id,
            "approved",
            "failed",
            execution_result=reason[:4000],
        )
        updated = await self.get(proposal_id)
        await self._publish("proposal.updated", updated)

    async def _publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._sse is None:
            return
        try:
            await self._sse.publish(event_type, payload)
        except Exception:  # noqa: BLE001 - 推送失败不影响主流程
            logger.exception("proposal.sse.publish_failed")

    def _count(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount
