"""数据保留清理：按 global.retention 配置定期删除过期记录。

event_days -> processed_event_log；trace_days -> reasoning_trace；
audit_days -> audit_log；chat_days -> chat_message（及空会话）。
天数 <=0 表示不清理该类。删除在单事务内分批进行。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    AuditLog,
    ChatMessage,
    ChatSession,
    ProcessedEventLog,
    ReasoningTrace,
)

logger = structlog.get_logger(__name__)

DEFAULT_RETENTION = {"event_days": 30, "trace_days": 30,
                     "audit_days": 180, "chat_days": 90}


async def prune_retention(
    session_factory: async_sessionmaker[AsyncSession],
    retention: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    cfg = {**DEFAULT_RETENTION, **(retention or {})}
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)

    def cutoff(key: str) -> datetime | None:
        try:
            days = float(cfg.get(key) or 0)
        except (TypeError, ValueError):
            return None
        return current - timedelta(days=days) if days > 0 else None

    counts: dict[str, int] = {}
    async with session_factory() as session:
        for name, model, column, key in (
            ("events", ProcessedEventLog, ProcessedEventLog.occurred_at, "event_days"),
            ("traces", ReasoningTrace, ReasoningTrace.created_at, "trace_days"),
            ("audit", AuditLog, AuditLog.created_at, "audit_days"),
            ("chat_messages", ChatMessage, ChatMessage.created_at, "chat_days"),
        ):
            limit = cutoff(key)
            if limit is None:
                counts[name] = 0
                continue
            result = await session.execute(delete(model).where(column < limit))
            counts[name] = result.rowcount or 0
        if cutoff("chat_days") is not None:
            # 清掉已无消息且过期的空会话
            empty = (await session.scalars(
                select(ChatSession.id).where(
                    ChatSession.updated_at < cutoff("chat_days"),
                    ~ChatSession.id.in_(select(ChatMessage.session_id)),
                ))).all()
            if empty:
                await session.execute(
                    delete(ChatSession).where(ChatSession.id.in_(empty)))
            counts["chat_sessions"] = len(empty)
        await session.commit()
    if any(counts.values()):
        logger.info("retention.pruned", **counts)
    return counts


async def run_retention_loop(session_factory, config, *,
                             interval_seconds: float = 86400.0) -> None:
    while True:
        try:
            settings = config.global_settings() if config is not None else {}
            await prune_retention(session_factory, settings.get("retention"))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 清理失败不拖垮主循环
            logger.exception("retention.failed")
        await asyncio.sleep(interval_seconds)
