"""M5 看护（V2.0 6.9 + 14.2 M5 + 15 D3）。

- 独立通道：不经 HA 的通知通道抽象（注入式，如飞书直连 ChannelNotifier）。
  默认未配置则明示不可用，绝不假装送达。
- 安全提醒生命周期：触发 → 发送 → 送达 → 确认(ack) → 解除；超时未确认
  按联系人顺序升级；恢复发解除通知；升级计时持久化在审计
  ``care.lifecycle``（全量状态快照，最新一条为准），重启后 tick 可续。
- 信号缺失明说「无法判断」，不输出未回家/一切正常（见 reminders）。
- D3 默认：不进自动升级链。影子验证开关默认开，只记录判定不发升级；
  须显式关影子且打开 auto_escalation_enabled 才进链。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog
from app.core.timeutil import dedupe_cutoff_utc, local_to_utc_naive
from app.services.audit import add_audit

logger = structlog.get_logger(__name__)

DEFAULT_CARE_CONFIG: dict[str, Any] = {
    # D3：影子验证默认开 + 自动升级默认关，两者都显式改才进升级链
    "shadow_validation": True,
    "auto_escalation_enabled": False,
    # 独立通道须显式声明已配置（注入的通道对象 + 此开关），否则明示不可用
    "independent_channel_configured": False,
    "ack_timeout_minutes": 15,
    "escalation_interval_minutes": 15,
    "delivery_timeout_minutes": 5,
    "contacts": [],  # 联系人 member_id 顺序（升级顺序）
    "child": {},
    "elder": {},
}

ACTIVE_STATUSES = ("triggered", "sent", "delivered", "acknowledged",
                   "delivery_failed", "undelivered")


class IndependentChannel(Protocol):
    """不经 HA 的通知通道接口。send 返回 bool 或
    {sent: bool, delivered: bool, reason: str}。"""

    configured: bool
    name: str

    async def send(self, contact: dict[str, Any], *, title: str,
                   message: str, event_id: str, kind: str) -> Any: ...


class UnconfiguredChannel:
    """默认通道：未配置，明示不可用，不假装送达。"""

    configured = False
    name = "unconfigured"

    async def send(self, contact, *, title, message, event_id, kind):
        return {"sent": False, "delivered": False, "unavailable": True,
                "reason": "独立通知通道未配置，无法送达"}


class CallableChannel:
    """把注入的 async callable(contact, title, message) 适配为独立通道。"""

    def __init__(self, sender, *, name: str = "injected",
                 configured: bool = True) -> None:
        self._sender = sender
        self.name = name
        self.configured = configured

    async def send(self, contact, *, title, message, event_id, kind):
        return await self._sender(contact, title=title, message=message,
                                  event_id=event_id, kind=kind)


class ChannelNotifierAdapter:
    """飞书等 IM 直连（ChannelNotifier）适配：不经 HA。

    configured 由配置声明 + 通道对象存在共同决定；成员无绑定渠道时
    notify_alert 返回 False，如实记未送达。
    """

    name = "im_direct"

    def __init__(self, notifier, *, configured: bool = False) -> None:
        self._notifier = notifier
        self.configured = bool(configured and notifier is not None)

    async def send(self, contact, *, title, message, event_id, kind):
        member = contact.get("member")
        if member is None:
            return {"sent": False, "delivered": False,
                    "reason": "联系人无成员对象，独立通道无法投递"}
        ok = bool(await self._notifier.notify_alert(
            member, entity_id=f"care.{kind}",
            suggestion=f"{title}：{message}", risk_level="high"))
        # IM 发送成功只证明平台接收，不证明用户已收到：delivered 保持 False，
        # 生命周期以 sent 状态等待 ack，超时升级（不假装送达）。
        return {"sent": ok, "delivered": False,
                "reason": "" if ok else "独立通道发送失败/成员未绑定渠道"}


def _normalize_result(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        sent = bool(raw.get("sent", raw.get("delivered", False)))
        delivered = bool(raw.get("delivered", False))
        return {"sent": sent, "delivered": delivered,
                "unavailable": bool(raw.get("unavailable")),
                "reason": str(raw.get("reason") or "")}
    ok = bool(raw)
    # bool 只证明发送被接受，不证明送达
    return {"sent": ok, "delivered": False, "unavailable": False,
            "reason": "" if ok else "通道返回失败"}


def care_chain_enabled(cfg: dict[str, Any]) -> bool:
    """D3 门禁：关影子 + 打开自动升级，才进升级链。"""
    return bool(cfg.get("auto_escalation_enabled")) \
        and not cfg.get("shadow_validation", True)


class CareService:
    def __init__(self, *, session_factory: async_sessionmaker[AsyncSession],
                 channel: Any = None, config=None) -> None:
        self._session_factory = session_factory
        self._channel = channel  # None = 未配置
        self._config = config

    def _cfg(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = dict(DEFAULT_CARE_CONFIG)
        if self._config is not None:
            try:
                settings = self._config.global_settings() or {}
            except Exception:  # noqa: BLE001
                settings = {}
            cfg.update(settings.get("care") or {})
        cfg.update(override or {})
        return cfg

    def channel_status(self, cfg: dict[str, Any]) -> dict[str, Any]:
        configured = bool(cfg.get("independent_channel_configured")) \
            and self._channel is not None \
            and getattr(self._channel, "configured", True)
        return {
            "configured": configured,
            "name": getattr(self._channel, "name", "unconfigured")
            if self._channel is not None else "unconfigured",
            "available": configured,
            "message": "独立通道可用" if configured
            else "独立通知通道未配置，看护通知无法送达（不假装送达）",
        }

    # ---------- 持久化（审计全量快照，重启可续） ----------

    async def _persist(self, state: dict[str, Any], *,
                       action: str = "care.lifecycle") -> None:
        async with self._session_factory() as session:
            add_audit(session, member_id=None, action=action,
                      target=state["event_id"], detail={"state": state})
            await session.commit()

    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                select(AuditLog).where(
                    AuditLog.action == "care.lifecycle",
                    AuditLog.target == event_id)
                .order_by(AuditLog.id.desc()).limit(1))
        if row is None:
            return None
        try:
            return json.loads(row.detail_json or "{}").get("state")
        except (ValueError, TypeError):
            return None

    async def list_active(self) -> list[dict[str, Any]]:
        async with self._session_factory() as session:
            rows = (await session.scalars(
                select(AuditLog).where(AuditLog.action == "care.lifecycle")
                .order_by(AuditLog.id))).all()
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                state = json.loads(row.detail_json or "{}").get("state")
            except (ValueError, TypeError):
                state = None
            if state:
                latest[row.target] = state
        return [s for s in latest.values()
                if s.get("status") in ACTIVE_STATUSES]

    # ---------- 发送（送达验证：结果回写 attempts） ----------

    async def _send_to(self, state, contact, cfg, now, *,
                       title: str, message: str) -> dict[str, Any]:
        status = self.channel_status(cfg)
        if not status["configured"]:
            result = {"sent": False, "delivered": False, "unavailable": True,
                      "reason": status["message"]}
        else:
            try:
                raw = await self._channel.send(
                    contact, title=title, message=message,
                    event_id=state["event_id"], kind=state["kind"])
                result = _normalize_result(raw)
            except Exception as exc:  # noqa: BLE001 通道异常如实记未送达
                result = {"sent": False, "delivered": False,
                          "unavailable": False,
                          "reason": f"独立通道异常：{str(exc)[:200]}"}
        attempt = {
            "contact_id": contact.get("id", contact.get("member_id")),
            "at": now.isoformat(), "channel": status["name"],
            "sent": result["sent"], "delivered": result["delivered"],
            "unavailable": result.get("unavailable", False),
            "reason": result["reason"],
        }
        state.setdefault("attempts", []).append(attempt)
        return attempt

    @staticmethod
    def _public_contacts(contacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"id": c.get("id", c.get("member_id")),
                 "member_id": c.get("member_id", c.get("id"))}
                for c in contacts]

    # ---------- 生命周期 ----------

    async def start_event(self, event: dict[str, Any],
                          contacts: list[dict[str, Any]], *,
                          now: datetime | None = None,
                          config: dict[str, Any] | None = None) -> dict[str, Any]:
        """触发 → 发送首位联系人；未送达立即标记并排升级（tick 推进）。"""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        cfg = self._cfg(config)
        event_id = str(event.get("event_id")
                       or f"{event['kind']}:{now.date().isoformat()}")
        existing = await self.get_event(event_id)
        if existing and existing.get("status") in ACTIVE_STATUSES:
            return {**existing, "already_active": True}
        state: dict[str, Any] = {
            "event_id": event_id, "kind": event["kind"],
            "level": int(event.get("level", 1)),
            "message": event.get("message", ""),
            "status": "triggered",
            "triggered_at": now.isoformat(),
            "contacts": self._public_contacts(contacts),
            "contact_index": 0, "attempts": [],
            "ack_by": None, "ack_at": None,
            "next_escalation_at": None, "resolved_at": None,
            "channel": self.channel_status(cfg),
            "shadow": False,
        }
        if not contacts:
            state["status"] = "undelivered"
            state["undelivered_reason"] = "无联系人，无法送达"
            await self._persist(state)
            await self._alert_undelivered(state, now)
            return state
        attempt = await self._send_to(
            state, contacts[0], cfg, now,
            title="看护提醒", message=state["message"])
        self._after_attempt(state, attempt, cfg, now)
        await self._persist(state)
        if state["status"] in ("delivery_failed", "undelivered"):
            await self._alert_undelivered(state, now)
        return state

    def _after_attempt(self, state, attempt, cfg, now) -> None:
        if attempt["delivered"]:
            state["status"] = "delivered"
            state["delivered_at"] = now.isoformat()
            state["next_escalation_at"] = (
                now + timedelta(minutes=float(cfg["ack_timeout_minutes"]))
            ).isoformat()
        elif attempt["sent"]:
            state["status"] = "sent"  # 已发送未确认送达，超时升级
            state["next_escalation_at"] = (
                now + timedelta(minutes=float(cfg["delivery_timeout_minutes"]))
            ).isoformat()
        else:
            state["status"] = "delivery_failed"
            state["undelivered_reason"] = attempt["reason"]
            # 未送达立即升级：下一 tick 换下一位联系人
            state["next_escalation_at"] = now.isoformat()

    async def _alert_undelivered(self, state, now) -> None:
        async with self._session_factory() as session:
            add_audit(session, member_id=None, action="care.undelivered_alert",
                      target=state["event_id"],
                      detail={"kind": state["kind"],
                              "reason": state.get("undelivered_reason", ""),
                              "attempts": state.get("attempts", []),
                              "at": now.isoformat()})
            await session.commit()
        logger.warning("care.undelivered", event_id=state["event_id"],
                       reason=state.get("undelivered_reason"))

    async def ack(self, event_id: str, contact_id: Any, *,
                  now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        state = await self.get_event(event_id)
        if state is None:
            raise ValueError("看护事件不存在")
        if state["status"] == "resolved":
            return state
        state["status"] = "acknowledged"
        state["ack_by"] = contact_id
        state["ack_at"] = now.isoformat()
        state["next_escalation_at"] = None  # 已确认，停升级
        await self._persist(state)
        return state

    async def resolve(self, event_id: str, *,
                      now: datetime | None = None,
                      contacts: list[dict[str, Any]] | None = None,
                      config: dict[str, Any] | None = None,
                      message: str = "情况已恢复，提醒解除") -> dict[str, Any]:
        """恢复 → 解除 + 发解除通知给已通知/已确认联系人。"""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        cfg = self._cfg(config)
        state = await self.get_event(event_id)
        if state is None:
            raise ValueError("看护事件不存在")
        if state["status"] == "resolved":
            return state
        state["status"] = "resolved"
        state["resolved_at"] = now.isoformat()
        state["next_escalation_at"] = None
        # 解除通知对象：ack 人 + 已尝试联系人（按 contacts 注入对象投递）
        notified_ids = {a["contact_id"] for a in state.get("attempts", [])}
        if state.get("ack_by") is not None:
            notified_ids.add(state["ack_by"])
        by_id = {c.get("id", c.get("member_id")): c for c in contacts or []}
        resolution_attempts = []
        for contact_id in notified_ids:
            contact = by_id.get(contact_id) or {"id": contact_id,
                                                "member_id": contact_id}
            attempt = await self._send_to(
                state, contact, cfg, now, title="看护解除", message=message)
            resolution_attempts.append(attempt)
        state["resolution_notice"] = {
            "attempts": resolution_attempts,
            "delivered": any(a["delivered"] for a in resolution_attempts)
            if resolution_attempts else False,
            "unavailable": not self.channel_status(cfg)["configured"],
        }
        await self._persist(state)
        return state

    async def tick(self, *, now: datetime | None = None,
                   contacts_by_id: dict[Any, dict[str, Any]] | None = None,
                   config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """升级推进（重启后新实例同样可续：状态全在审计里）。

        D3 影子/未打开自动升级时不推进任何升级。
        """
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        cfg = self._cfg(config)
        if not care_chain_enabled(cfg):
            return []
        results = []
        for state in await self.list_active():
            if state["status"] == "acknowledged":
                continue
            due_raw = state.get("next_escalation_at")
            if not due_raw:
                continue
            try:
                due = datetime.fromisoformat(due_raw)
            except ValueError:
                continue
            if now < due:
                continue
            contacts = state.get("contacts") or []
            next_index = int(state.get("contact_index", 0)) + 1
            if next_index >= len(contacts):
                if state["status"] != "undelivered":
                    state["status"] = "undelivered"
                    state["undelivered_reason"] = (
                        state.get("undelivered_reason")
                        or "全部联系人已升级仍未确认/未送达")
                    state["next_escalation_at"] = None
                    await self._persist(state)
                    await self._alert_undelivered(state, now)
                    results.append({**state, "escalated": False,
                                    "exhausted": True})
                continue
            state["contact_index"] = next_index
            state["level"] = int(state.get("level", 1)) + 1
            contact_ref = contacts[next_index]
            contact = (contacts_by_id or {}).get(
                contact_ref.get("id")) or contact_ref
            attempt = await self._send_to(
                state, contact, cfg, now, title="看护提醒（升级）",
                message=state["message"])
            self._after_attempt(state, attempt, cfg, now)
            if attempt["delivered"]:
                # 升级后给足 ack 窗口
                state["next_escalation_at"] = (
                    now + timedelta(
                        minutes=float(cfg["escalation_interval_minutes"]))
                ).isoformat()
            await self._persist(state)
            if state["status"] == "delivery_failed":
                await self._alert_undelivered(state, now)
            results.append({**state, "escalated": True})
        return results

    # ---------- D3 影子判定 / 分发入口 ----------

    async def evaluate_and_dispatch(
        self, events: list[dict[str, Any]],
        contacts: list[dict[str, Any]], *,
        now: datetime | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """看护事件入口。影子默认：只记录判定，不发送、不升级。"""
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        cfg = self._cfg(config)
        if not care_chain_enabled(cfg):
            recorded = []
            async with self._session_factory() as session:
                for event in events:
                    target = str(event.get("event_id")
                                 or f"{event['kind']}:{now.date().isoformat()}"
                                 f":L{event.get('level', 1)}")
                    recent = await session.scalar(
                        select(AuditLog.id).where(
                            AuditLog.action == "care.shadow_judgement",
                            AuditLog.target == target,
                            AuditLog.created_at >= dedupe_cutoff_utc(now, timedelta(minutes=30)),
                        ).limit(1))
                    if recent is None:
                        add_audit(
                            session, member_id=None,
                            action="care.shadow_judgement", target=target,
                            detail={"event": {k: v for k, v in event.items()
                                              if k != "member"},
                                    "shadow_validation": bool(
                                        cfg.get("shadow_validation", True)),
                                    "auto_escalation_enabled": bool(
                                        cfg.get("auto_escalation_enabled")),
                                    "would_escalate": False,
                                    "channel": self.channel_status(cfg)})
                        recorded.append(target)
                await session.commit()
            return {"mode": "shadow", "sent": 0, "delivered": 0,
                    "escalated": False, "recorded": recorded,
                    "channel": self.channel_status(cfg),
                    "message": "D3 影子验证：只记录判定，不发升级"}
        states = []
        delivered = 0
        for event in events:
            if event.get("conclusion") == "unknown":
                # 信号缺失明说：记录无法判断，不进升级链冒充未回家
                async with self._session_factory() as session:
                    add_audit(session, member_id=None,
                              action="care.signal_unknown",
                              target=str(event.get("event_id")
                                         or event["kind"]),
                              detail={"event": event})
                    await session.commit()
                states.append({**event, "status": "unknown"})
                continue
            state = await self.start_event(event, contacts, now=now,
                                           config=cfg)
            states.append(state)
            delivered += 1 if state.get("status") in ("sent", "delivered") \
                and not state.get("already_active") else 0
        return {"mode": "active", "sent": delivered, "delivered": delivered,
                "escalated": False, "states": states,
                "channel": self.channel_status(cfg)}
