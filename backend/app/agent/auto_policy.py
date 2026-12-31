"""自动放行策略服务（auto_policy 启用）。

复用现有 `auto_policy` 表（event_type + action_signature + enabled，精确 SHA1 签名匹配，
不改表、不加迁移）。作用域限定在 reasoner 主动提案链路：对已通过 guard 的提案，
若 `event_type` 下所有动作签名都命中启用中的策略，则跳过人工确认直接执行，全程写审计。

安全硬约束（V1.6 §993）：`risk_level == "high"` 的任何动作永不自动放行。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AutoPolicy
from app.safety.guard import GuardResult, action_signature
from app.services.audit import add_audit


class AutoPolicyService:
    """AutoPolicy 表的 CRUD 与放行判定。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession],
                 config=None) -> None:
        self._session_factory = session_factory
        self._config = config

    # ---------- 签名工具 ----------

    def sign(
        self, *, domain: str, service: str, entity_id: str | None, data: dict[str, Any] | None
    ) -> str:
        return action_signature(f"{domain}.{service}", entity_id, dict(data or {}))

    # ---------- CRUD ----------

    async def list(self) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (
                await session.scalars(select(AutoPolicy).order_by(AutoPolicy.id.desc()))
            ).all()
        return [self._to_dict(row) for row in rows]

    async def add(
        self,
        *,
        event_type: str,
        domain: str,
        service: str,
        entity_id: str | None,
        data: dict[str, Any] | None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        action_signature = self.sign(
            domain=domain, service=service, entity_id=entity_id, data=data
        )
        row = AutoPolicy(
            event_type=(event_type or "").strip()[:64],
            action_signature=action_signature,
            domain=(domain or "").strip()[:32],
            service=(service or "").strip()[:32],
            entity_id=(entity_id or "").strip()[:160] or None,
            data_json=json.dumps(dict(data or {}), ensure_ascii=False),
            enabled=enabled,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return self._to_dict(row)

    async def update(self, policy_id: int, *, enabled: bool) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = await session.get(AutoPolicy, policy_id)
            if row is None:
                return None
            row.enabled = enabled
            await session.commit()
            await session.refresh(row)
            return self._to_dict(row)

    async def remove(self, policy_id: int) -> bool:
        async with self._session_factory() as session:
            row = await session.get(AutoPolicy, policy_id)
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True

    @staticmethod
    def _to_dict(row: AutoPolicy) -> dict[str, Any]:
        try:
            data = json.loads(row.data_json or "{}")
        except (TypeError, ValueError):
            data = {}
        return {
            "id": row.id,
            "event_type": row.event_type,
            "action_signature": row.action_signature,
            "domain": row.domain or "",
            "service": row.service or "",
            "entity_id": row.entity_id or None,
            "data": data if isinstance(data, dict) else {},
            "enabled": row.enabled,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    # ---------- 放行判定 ----------

    async def should_auto_allow(self, event_type: str, guard: GuardResult) -> bool:
        """精确签名判定：guard 全部通过、非高风险、且每个动作签名都命中启用策略才放行。

        返回 True 表示应跳过人工确认直接执行；写不写审计由调用方决定（本方法不写）。
        """
        if not guard.passed:
            return False
        if guard.risk_level == "high" or guard.requires_confirm:
            return False
        # 硬规则：关机类/安防/scene/script/automation 永不自动放行
        for action in guard.actions:
            if action.get("service") == "turn_off":
                return False
            if action.get("domain") in ("lock", "alarm_control_panel",
                                        "camera", "scene", "script",
                                        "automation", "valve"):
                return False
        # L1 开关 + 全屋暂停
        if self._config is not None:
            settings = self._config.global_settings()
            if not (settings.get("m0") or {}).get("l1_enabled", False):
                return False
            from app.services.control import is_paused

            if is_paused(settings):
                return False
        if not guard.signatures:
            return False
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(AutoPolicy).where(
                        AutoPolicy.event_type == event_type,
                        AutoPolicy.enabled.is_(True),
                    )
                )
            ).all()
        allowed = {r.action_signature for r in rows}
        return all(sig in allowed for sig in guard.signatures)