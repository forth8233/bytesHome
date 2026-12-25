"""V1.8 接线层一期：把标准化状态变化喂入空间记忆。

本模块只观察和记忆，不执行设备动作。映射不到空间或维度时静默跳过；
订阅者逐条隔离异常，避免画像写入失败影响事件主流程。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Proposal, Space, utcnow
from app.events.models import ProcessedEvent
from app.memory.origin import should_learn
from app.memory.service import record_space_observation

logger = structlog.get_logger(__name__)

_INVALID_STATES = {"", "unknown", "unavailable", "none"}


def time_bucket_for(now: datetime, tz: tzinfo | None = None) -> str:
    """按本地时区把时刻分桶；naive 时间按现有系统约定视为 UTC。"""
    aware = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    local = aware.astimezone(tz) if tz is not None else aware.astimezone()
    hour = local.hour
    if hour < 5:
        return "midnight"
    if hour < 8:
        return "dawn"
    if hour < 11:
        return "morning"
    if hour < 14:
        return "noon"
    if hour < 18:
        return "afternoon"
    if hour < 22:
        return "evening"
    return "night"


def _number(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return str(int(number)) if number.is_integer() else str(number)


def observations_for_state(
    entity_id: str, new_state: str | None, attrs: dict[str, Any] | None
) -> list[tuple[str, str]]:
    """把 HA domain/state/attrs 映射为空间画像维度；无映射返回空列表。"""
    domain = entity_id.split(".", 1)[0].lower()
    state = str(new_state).strip().lower() if new_state is not None else ""
    attributes = attrs or {}
    observations: list[tuple[str, str]] = []

    if domain == "climate":
        temperature = _number(attributes.get("temperature"))
        if temperature is not None:
            observations.append(("climate_temp", temperature))
        if state not in _INVALID_STATES:
            observations.append(("climate_mode", state))
    elif domain == "light":
        if state in {"on", "off"}:
            observations.append(("light", state))
    elif domain == "cover":
        position = _number(attributes.get("current_position"))
        if position is not None:
            observations.append(("curtain", position))
        elif state == "open":
            observations.append(("curtain", "100"))
        elif state == "closed":
            observations.append(("curtain", "0"))
    elif domain == "fan":
        if state in {"on", "off"}:
            observations.append(("fresh_air", state))
    elif domain == "humidifier":
        humidity = _number(attributes.get("humidity"))
        if humidity is not None:
            observations.append(("humidity", humidity))
        elif state in {"on", "off"}:
            observations.append(("humidity", state))
    elif domain == "media_player":
        if state not in _INVALID_STATES:
            observations.append(("media", state))
    return observations


def _prefix_matches(entity_id: str, prefix: str) -> bool:
    prefix = prefix.strip().lower()
    if not prefix:
        return False
    entity = entity_id.lower()
    object_id = entity.split(".", 1)[1] if "." in entity else entity
    for candidate in (entity, object_id):
        if candidate == prefix:
            return True
        if candidate.startswith(prefix) and candidate[len(prefix) : len(prefix) + 1] in {"_", ".", "-"}:
            return True
    return False


async def _resolve_space(
    session: AsyncSession, entity_id: str, area_id: str | None, area_name: str | None
) -> Space | None:
    spaces = list((await session.scalars(select(Space))).all())
    prefix_matches = [space for space in spaces if _prefix_matches(entity_id, space.entity_prefix)]
    if prefix_matches:
        return max(prefix_matches, key=lambda space: len(space.entity_prefix.strip()))

    area_keys = {value.strip().lower() for value in (area_id, area_name) if value and value.strip()}
    if area_keys:
        for space in spaces:
            if space.name.strip().lower() in area_keys:
                return space
            if space.entity_prefix.strip().lower() in area_keys:
                return space
    return None


async def _recent_agent_action(
    session: AsyncSession, entity_id: str, at: datetime, window_seconds: int,
) -> bool:
    """同一实体在窗口内有 Agent 已执行的提案，视为人机冲突（§10.4 conflict）。

    局限：只覆盖提案链路的执行；快路径/直接对话的 Agent 动作不在此判定内。
    """
    lo = at - timedelta(seconds=window_seconds)
    hi = at + timedelta(seconds=window_seconds)
    found = await session.scalar(
        select(Proposal.id).where(
            Proposal.status == "executed",
            Proposal.entity_id == entity_id,
            Proposal.executed_at >= lo,
            Proposal.executed_at <= hi,
        ).limit(1)
    )
    return found is not None


async def ingest_state_change(
    session: AsyncSession,
    entity_id: str,
    new_state: str | None,
    attrs: dict[str, Any] | None = None,
    now: datetime | None = None,
    *,
    area_id: str | None = None,
    area_name: str | None = None,
    tz: tzinfo | None = None,
    origin: str = "human_physical",
    agent_match_seconds: int = 30,
) -> list[dict[str, Any]]:
    """记录一次状态变化对应的空间观察；映射不到时返回空列表且不报错。

    M0/F1：只有归因为人的变化才学习；agent/ha_automation/unknown 不计证据。
    直接调用默认 human_physical（调用方确知为手动）；事件链路传真实 origin。
    """
    at = now or utcnow()
    conflict = False
    if origin == "human_ui":
        conflict = await _recent_agent_action(session, entity_id, at, agent_match_seconds)
    # §10.4：unknown/conflict 只记录（事件日志保留 origin），不学习
    if not should_learn(origin, conflict=conflict):
        return []
    observations = observations_for_state(entity_id, new_state, attrs)
    if not observations:
        return []
    space = await _resolve_space(session, entity_id, area_id, area_name)
    if space is None:
        return []
    bucket = time_bucket_for(now or utcnow(), tz=tz)
    recorded: list[dict[str, Any]] = []
    for dimension, value in observations:
        result = await record_space_observation(
            session, space.id, bucket, dimension, value, source="rule",
            now=now,  # 证据日/季节与分桶同用事件时间，避免回放时记到墙钟日
        )
        if not result.get("suppressed"):  # 8.3 抑制标记命中不计学习
            recorded.append(result)
    return recorded


class SpaceMemorySink:
    """事件总线订阅者：异步消费标准化事件并喂入空间画像。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        queue: asyncio.Queue[ProcessedEvent],
        *,
        registry: Any | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._queue = queue
        self._registry = registry
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.recorded = 0
        self.skipped = 0
        self.failed = 0

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="space-memory-sink")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def handle_event(self, event: ProcessedEvent) -> list[dict[str, Any]]:
        area_name = None
        if self._registry is not None and event.area_id:
            try:
                area_name = self._registry.area_name(event.area_id)
            except Exception:  # noqa: BLE001 - 区域名只是辅助映射
                logger.exception("space_memory.area_lookup_failed", entity_id=event.entity_id)
        async with self._session_factory() as session:
            recorded = await ingest_state_change(
                session,
                event.entity_id,
                event.new_state,
                event.attributes_delta,
                event.occurred_at or event.processed_at,
                area_id=event.area_id,
                area_name=area_name,
                origin=getattr(event, "origin", "unknown"),
            )
        if recorded:
            self.recorded += len(recorded)
        else:
            self.skipped += 1
        return recorded

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                event = await self._queue.get()
            except asyncio.CancelledError:
                raise
            try:
                await self.handle_event(event)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 画像失败绝不阻塞事件主流程
                self.failed += 1
                logger.exception("space_memory.ingest_failed", entity_id=event.entity_id)
            finally:
                self._queue.task_done()
