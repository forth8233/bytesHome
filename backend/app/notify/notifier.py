from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


class MultiNotifier:
    """把同一份通知分发给多个通道（HA notify + IM 渠道），任一成功即算成功。"""

    def __init__(self, *notifiers) -> None:
        self._notifiers = [n for n in notifiers if n is not None]

    async def notify_proposal(self, member, proposal: dict[str, Any]) -> bool:
        return await self._run("notify_proposal", member, proposal)

    def _schedule_flush(self, member_id: int, delay: float) -> None:
        if member_id in self._flush_tasks:
            return
        try:
            task = asyncio.get_running_loop().create_task(
                self._flush_later(member_id, max(delay, 0.0) + 0.05))
        except RuntimeError:
            return
        self._flush_tasks[member_id] = task

    async def _flush_later(self, member_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await self.flush_pending(member_id)
        finally:
            self._flush_tasks.pop(member_id, None)

    async def flush_pending(self, member_id: int) -> bool:
        """合并补发限流期间积压的提案通知。"""
        entry = self._pending.pop(member_id, None)
        if not entry or not entry[1]:
            return False
        member, proposals = entry
        self._suppressed.pop(member_id, None)
        service = (getattr(member, "notify_service", None) or "").strip()
        if not service.startswith("notify.") or self._adapter is None \
                or self._adapter.rest is None:
            return False
        lines = [f"另有 {len(proposals)} 条待确认提案："]
        lines += [f"#{p.get('id')} {p.get('entity_id', '')} "
                  f"{str(p.get('suggestion') or '')[:60]}"
                  for p in proposals[:5]]
        domain, _, service_name = service.partition(".")
        try:
            await self._adapter.rest.call_service(
                domain, service_name, {"message": "\n".join(lines)[:500]})
        except Exception:  # noqa: BLE001
            logger.exception("notify.ha.flush_failed", member_id=member_id)
            return False
        self._last_sent[member_id] = time.monotonic()
        return True

    def pending_count(self, member_id: int) -> int:
        entry = self._pending.get(member_id)
        return len(entry[1]) if entry else 0

    async def notify_proposal_status(self, member, proposal: dict[str, Any]) -> dict[str, bool]:
        """区分 provider_accepted 与 delivered（T21：API 成功不等于用户已收到）。

        只有通道明确提供送达回执时才置 delivered=True；当前 HA/IM 通道都只能确认
        供应商已接受，因此 delivered 恒为 False，提案不会被标成「已送达」。
        """
        accepted = False
        delivered = False
        for notifier in self._notifiers:
            handler = getattr(notifier, "notify_proposal_status", None)
            try:
                if handler is not None:
                    status = await handler(member, proposal)
                    accepted = accepted or bool(status.get("accepted"))
                    delivered = delivered or bool(status.get("delivered"))
                else:
                    legacy = getattr(notifier, "notify_proposal", None)
                    if legacy is not None and await legacy(member, proposal):
                        accepted = True
            except Exception:  # noqa: BLE001 - 单通道失败不影响其它通道
                logger.exception("notify.channel_status_failed")
        return {"accepted": accepted, "delivered": delivered}

    async def notify_alert(
        self, member, *, entity_id: str, suggestion: str, risk_level: str = "high"
    ) -> bool:
        return await self._run(
            "notify_alert",
            member,
            entity_id=entity_id,
            suggestion=suggestion,
            risk_level=risk_level,
        )

    async def _run(self, method: str, member, *args, **kwargs) -> bool:
        sent = False
        for notifier in self._notifiers:
            handler = getattr(notifier, method, None)
            if handler is None:
                continue
            try:
                if await handler(member, *args, **kwargs):
                    sent = True
            except Exception:  # noqa: BLE001 - 单个通道失败不能影响其它通道
                logger.exception("notify.channel_failed", method=method)
        return sent


class HANotifier:
    """离线通知：复用 HA 的 notify 服务，单成员限流并合并待确认数量。"""

    def __init__(self, config, adapter) -> None:
        self._config = config
        self._adapter = adapter
        self._last_sent: dict[int, float] = {}
        self._suppressed: dict[int, int] = {}
        self._pending: dict[int, tuple[Any, list[dict[str, Any]]]] = {}
        self._flush_tasks: dict[int, asyncio.Task] = {}

    async def notify_proposal(self, member, proposal: dict[str, Any]) -> bool:
        service = (getattr(member, "notify_service", None) or "").strip()
        if not service or not service.startswith("notify."):
            return False

        interval = float(self._config.global_settings().get("notify_min_interval_seconds", 300))
        now = time.monotonic()
        last = self._last_sent.get(member.id, 0.0)
        if now - last < interval:
            self._suppressed[member.id] = self._suppressed.get(member.id, 0) + 1
            # 限流不静默丢：入队，间隔到期后合并补发
            entry = self._pending.setdefault(member.id, (member, []))
            entry[1].append(dict(proposal))
            self._schedule_flush(member.id, interval - (now - last))
            return False

        suppressed = self._suppressed.pop(member.id, 0)
        suggestion = str(proposal.get("suggestion") or "")[:120]
        message = (
            f"[{proposal.get('risk_level', 'low')}] "
            f"{proposal.get('entity_id', '')}: {suggestion} (提案 #{proposal.get('id')})"
        )
        if suppressed:
            message += f"，另有 {suppressed} 条待确认提案"

        domain, _, service_name = service.partition(".")
        if not service_name or self._adapter is None or self._adapter.rest is None:
            return False
        try:
            await self._adapter.rest.call_service(domain, service_name, {"message": message})
        except Exception:  # noqa: BLE001 - 通知失败不能影响提案创建
            logger.exception("notify.ha.failed", member_id=member.id)
            return False
        self._last_sent[member.id] = now
        return True

    def _schedule_flush(self, member_id: int, delay: float) -> None:
        if member_id in self._flush_tasks:
            return
        try:
            task = asyncio.get_running_loop().create_task(
                self._flush_later(member_id, max(delay, 0.0) + 0.05))
        except RuntimeError:
            return
        self._flush_tasks[member_id] = task

    async def _flush_later(self, member_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await self.flush_pending(member_id)
        finally:
            self._flush_tasks.pop(member_id, None)

    async def flush_pending(self, member_id: int) -> bool:
        """合并补发限流期间积压的提案通知。"""
        entry = self._pending.pop(member_id, None)
        if not entry or not entry[1]:
            return False
        member, proposals = entry
        self._suppressed.pop(member_id, None)
        service = (getattr(member, "notify_service", None) or "").strip()
        if not service.startswith("notify.") or self._adapter is None \
                or self._adapter.rest is None:
            return False
        lines = [f"另有 {len(proposals)} 条待确认提案："]
        lines += [f"#{p.get('id')} {p.get('entity_id', '')} "
                  f"{str(p.get('suggestion') or '')[:60]}"
                  for p in proposals[:5]]
        domain, _, service_name = service.partition(".")
        try:
            await self._adapter.rest.call_service(
                domain, service_name, {"message": "\n".join(lines)[:500]})
        except Exception:  # noqa: BLE001
            logger.exception("notify.ha.flush_failed", member_id=member_id)
            return False
        self._last_sent[member_id] = time.monotonic()
        return True

    def pending_count(self, member_id: int) -> int:
        entry = self._pending.get(member_id)
        return len(entry[1]) if entry else 0

    async def notify_proposal_status(self, member, proposal: dict[str, Any]) -> dict[str, bool]:
        accepted = await self.notify_proposal(member, proposal)
        # HA notify 服务无送达回执，只能确认已接受
        return {"accepted": accepted, "delivered": False}

    async def notify_alert(
        self, member, *, entity_id: str, suggestion: str, risk_level: str = "high"
    ) -> bool:
        """高风险但无动作可执行时的纯告警；用更短的限流间隔，避免被提案推送挤掉。"""
        service = (getattr(member, "notify_service", None) or "").strip()
        if not service or not service.startswith("notify."):
            return False

        interval = float(
            self._config.global_settings().get("alert_notify_min_interval_seconds", 60)
        )
        now = time.monotonic()
        if now - self._last_sent.get(member.id, 0.0) < interval:
            entry = self._pending.setdefault(member.id, (member, []))
            entry[1].append({"id": "-", "entity_id": entity_id,
                             "suggestion": f"[告警] {suggestion}"})
            self._schedule_flush(
                member.id, interval - (now - self._last_sent.get(member.id, 0.0)))
            return False

        message = f"[{risk_level}][告警] {entity_id}: {str(suggestion or '')[:120]}"
        domain, _, service_name = service.partition(".")
        if not service_name or self._adapter is None or self._adapter.rest is None:
            return False
        try:
            await self._adapter.rest.call_service(domain, service_name, {"message": message})
        except Exception:  # noqa: BLE001 - 通知失败不能影响主链路
            logger.exception("notify.ha.alert_failed", member_id=member.id)
            return False
        self._last_sent[member.id] = now
        return True
