from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from uuid import uuid4

import structlog

from app.events.bus import EventBus
from app.events.debounce import Debouncer
from app.events.filters import DedupeFilter, StormLimiter, is_effective
from app.events.models import RawEvent
from app.events.normalize import normalize
from app.ha.registry import RegistryCache
from app.services.config_service import ConfigService

logger = structlog.get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class EventPipeline:
    """白名单 → 有效性 → 去重 → 防抖 → 风暴限流 → 标准化 → 总线。"""

    def __init__(
        self, config: ConfigService, registry: RegistryCache, bus: EventBus,
        session_factory=None,
    ) -> None:
        self._config = config
        self._registry = registry
        self._bus = bus
        # 手动改回检测需查已执行提案；未注入时不检测（旧行为不变）
        self._session_factory = session_factory
        self._dedupe = DedupeFilter()
        self._storm = StormLimiter()
        self._debouncer = Debouncer(self._window_for, self._flush)
        self.counters: Counter[str] = Counter()

    async def start(self) -> None:
        self._apply_storm_limits()

    async def stop(self) -> None:
        await self._debouncer.stop()

    async def handle(self, raw: RawEvent) -> None:
        if not self._config.whitelist().entity_allowed(raw.entity_id):
            self.counters["dropped_whitelist"] += 1
            return
        if not is_effective(raw):
            self.counters["dropped_ineffective"] += 1
            return
        if self._dedupe.duplicate(raw.event_id):
            self.counters["dropped_duplicate"] += 1
            return
        self.counters["accepted"] += 1
        await self._debouncer.add(raw)

    def _window_for(self, entity_id: str) -> float:
        domain = entity_id.split(".", 1)[0]
        windows = self._config.global_settings().get("debounce_seconds") or {}
        try:
            return float(windows.get(domain, windows.get("default", 3)))
        except (TypeError, ValueError):
            return 3.0

    def _apply_storm_limits(self) -> None:
        limits = self._config.global_settings().get("storm_limit") or {}
        self._storm.configure(
            per_entity_per_minute=int(limits.get("per_entity_per_minute", 6)),
            per_domain_per_minute=int(limits.get("per_domain_per_minute", 30)),
            storm_interval_seconds=float(limits.get("storm_interval_seconds", 300)),
        )

    async def _flush(self, entity_id: str, raw: RawEvent, dropped: int) -> None:
        now = _utcnow()
        window_id = uuid4().hex[:12]
        self._apply_storm_limits()
        decision = self._storm.admit(entity_id, raw.domain)
        if not decision.allowed:
            if decision.suppressed_count == 0:
                self.counters["dropped_storm"] += 1
                return
            event = normalize(
                raw,
                registry=self._registry,
                now=now,
                event_type="storm",
                window_id=window_id,
                dropped_count=dropped,
                suppressed_count=decision.suppressed_count,
                agent_ha_user_id=str((self._config.global_settings().get('m0') or {}).get('agent_ha_user_id') or ''),
            )
            self.counters["storm_emitted"] += 1
        else:
            event = normalize(
                raw,
                registry=self._registry,
                now=now,
                window_id=window_id,
                dropped_count=dropped,
                agent_ha_user_id=str((self._config.global_settings().get('m0') or {}).get('agent_ha_user_id') or ''),
            )
            self.counters[f"emitted_{event.event_type}"] += 1
        # M0/F6：应急实体状态置位/清除禁动清单
        from app.agent.emergency import detect_emergency, set_emergency

        detected = detect_emergency(
            event.entity_id, (raw.new_state or {}).get("attributes"), event.new_state)
        if detected is not None:
            set_emergency(*detected, event.entity_id)
        # 隐式负反馈：执行后 10 分钟内 origin=human 的反向操作（失败隔离）
        if self._session_factory is not None:
            try:
                from app.events.manual_revert import detect_manual_revert

                async with self._session_factory() as session:
                    hit = await detect_manual_revert(
                        session, entity_id=event.entity_id,
                        origin=event.origin, old_state=event.old_state,
                        new_state=event.new_state,
                        attributes=(raw.new_state or {}).get("attributes"),
                        occurred_at=event.occurred_at or now)
                if hit is not None:
                    self.counters["manual_revert_detected"] += 1
            except Exception:  # noqa: BLE001 - 检测失败不阻塞事件主流程
                logger.exception("events.manual_revert_failed",
                                 entity_id=event.entity_id)
        await self._bus.publish(event)
        logger.debug(
            "events.published",
            entity_id=entity_id,
            event_type=event.event_type,
            dropped_count=dropped,
            suppressed_count=event.suppressed_count,
        )

    def stats(self) -> dict[str, int]:
        return dict(self.counters)

    @property
    def pending_count(self) -> int:
        return self._debouncer.pending_count
