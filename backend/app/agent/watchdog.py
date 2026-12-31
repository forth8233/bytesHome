"""M0/F5 值守可见（V2.0 12.1）：心跳看门狗 + 重连对账。

进程无法报告自己宕机：心跳发往外部监测点（注入 sender，如飞书/HTTP ping），
缺失由外部告警；本模块提供心跳发送与本地看门狗判定（供外部/测试注入）。
重连对账：全量状态与缓存对比，安全实体仍在告警的立即补发，
断连期间瞬时事件缺口如实记录审计。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.emergency import detect_emergency, set_emergency
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

HeartbeatSender = Callable[[dict[str, Any]], Awaitable[bool]]


class Heartbeat:
    """定时向外部监测点发心跳；sender 注入（mock/飞书/HTTP）。"""

    def __init__(self, sender: HeartbeatSender, *, interval_seconds: float = 60.0) -> None:
        self._sender = sender
        self._interval = interval_seconds
        self.last_sent_at: float | None = None
        self.last_beat_at: str | None = None
        self.sent = 0
        self.failed = 0
        self._alert_after = max(180.0, interval_seconds * 3)

    @property
    def alert_due(self) -> bool:
        return watchdog_alert_due(
            self.last_sent_at, now_monotonic=time.monotonic(),
            alert_after_seconds=self._alert_after)

    async def beat(self) -> bool:
        try:
            ok = bool(await self._sender({"type": "heartbeat", "ts": time.time()}))
        except Exception:  # noqa: BLE001 - 心跳失败记数不崩溃
            ok = False
        if ok:
            self.last_sent_at = time.monotonic()
            from datetime import datetime, timezone

            self.last_beat_at = datetime.now(timezone.utc).isoformat()
            self.sent += 1
        else:
            self.failed += 1
        return ok

    async def run(self) -> None:
        while True:
            await self.beat()
            await asyncio.sleep(self._interval)


def watchdog_alert_due(last_beat_monotonic: float | None, *,
                       now_monotonic: float, alert_after_seconds: float) -> bool:
    """外部看门狗判定：心跳缺失超阈值应告警（T9）。"""
    if last_beat_monotonic is None:
        return True
    return (now_monotonic - last_beat_monotonic) > alert_after_seconds


async def reconcile_on_reconnect(
    session: AsyncSession,
    states: list[dict[str, Any]],
    *,
    notify: Callable[[str, str], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """重连对账（T10）：安全实体仍告警的补发通知并置应急状态，写审计。

    states 为 HA 全量状态 [{entity_id, state, attributes}]。
    返回 {checked, alerting, renotified}。
    """
    alerting: list[dict[str, str]] = []
    for item in states:
        entity_id = str(item.get("entity_id") or "")
        detected = detect_emergency(entity_id, item.get("attributes"), item.get("state"))
        if detected is None:
            continue
        kind, active = detected
        set_emergency(kind, active, entity_id)
        if active:
            alerting.append({"entity_id": entity_id, "kind": kind})
    renotified = 0
    for entry in alerting:
        add_audit(session, member_id=None, action="safety.reconnect_renotify",
                  target=entry["entity_id"], detail={"kind": entry["kind"]})
        if notify is not None:
            try:
                if await notify(entry["entity_id"], entry["kind"]):
                    renotified += 1
            except Exception:  # noqa: BLE001
                logger.exception("safety.renotify_failed", entity_id=entry["entity_id"])
    if alerting:
        await session.commit()
    return {"checked": len(states), "alerting": alerting, "renotified": renotified}
