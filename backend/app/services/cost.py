"""V1.7-c 成本统计：Token 聚合、定价、快路径分流率、日预算判定。

数据来源：ReasoningTrace（每次 LLM 调用一行，kind 区分路径：
proposal=主动推理、chat=慢思考对话、memory=记忆抽取，其余原样归类）。
快路径分流率（F10）按用户请求计数：快路径完成请求数 / 全部用户请求数，
不含主动推理，也不按 LLM 调用次数计（一次慢思考多轮调用只算一个请求）。

本模块只做统计与判定，不拦截任何调用。预算超限的处置（主动降频/切小模型）
由调用方在 reasoner/chat 入口读 check_budget 后决定，并写审计 action="budget.exceeded"。
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, ChatMessage, ReasoningTrace, SystemConfig, utcnow
from app.services.pricing import auto_pricing_models, lookup_price, reference_pricing

# kind -> 路径名；未列出的 kind 原样作为路径名
KIND_TO_PATH = {"proposal": "proactive", "chat": "slow", "memory": "memory"}

# 默认定价（元/百万 tokens）：本地模型记 0；其余依次用注册表参考价（仅人民币口径，
# 美元参考价不混入人民币成本账）、自动抓取价、用户手动 global.model_pricing 覆盖。
# 未知/待核模型成本记 0 并在结果中标注 priced=False，绝不静默当免费。
from app.services.pricing import LOCAL_PROVIDERS as _LOCAL_PROVIDERS

DEFAULT_MODEL_PRICING: dict[str, dict[str, float]] = {
    name: {"input": 0.0, "output": 0.0} for name in _LOCAL_PROVIDERS
}


def _reference_cny_pricing() -> dict[str, dict[str, float]]:
    return {
        model.split(":", 1)[-1]: {
            "input": float(price["input"]), "output": float(price["output"])}
        for model, price in reference_pricing().items()
        if price.get("currency") == "CNY"
        and price.get("input") is not None and price.get("output") is not None
    }

FAST_AUDIT_ACTIONS = ("fast_path.execute", "fast_path.scene")


def _day_range(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min)
    return start, start + timedelta(days=1)


async def _load_global_config(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(SystemConfig, "global")
    if row is None or row.encrypted:
        return {}
    try:
        value = json.loads(row.value)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _price_for(model: str, provider: str, pricing: dict[str, Any]) -> dict[str, float] | None:
    found = lookup_price(model, provider, pricing)
    if found is None:
        return None
    return {"input": found["input"], "output": found["output"]}


async def aggregate_usage(
    session: AsyncSession,
    *,
    start_day: date | None = None,
    end_day: date | None = None,
    pricing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按天/路径/模型聚合 tokens、调用次数与估算成本（默认最近 7 天含今天）。"""
    end_day = end_day or utcnow().date()
    start_day = start_day or (end_day - timedelta(days=6))
    if pricing is None:
        config = await _load_global_config(session)
        # 自动抓取的厂家单价作为基础，手动 model_pricing 覆盖
        pricing = {
            **DEFAULT_MODEL_PRICING,
            **_reference_cny_pricing(),
            **auto_pricing_models(config),
            **(config.get("model_pricing") or {}),
        }
    start, _ = _day_range(start_day)
    _, end = _day_range(end_day)
    rows = (
        await session.execute(
            select(
                func.date(ReasoningTrace.created_at).label("day"),
                ReasoningTrace.kind,
                ReasoningTrace.provider,
                ReasoningTrace.model,
                func.count().label("calls"),
                func.coalesce(func.sum(ReasoningTrace.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(ReasoningTrace.output_tokens), 0).label("output_tokens"),
            )
            .where(ReasoningTrace.created_at >= start, ReasoningTrace.created_at < end)
            .group_by("day", ReasoningTrace.kind, ReasoningTrace.provider, ReasoningTrace.model)
            .order_by("day")
        )
    ).all()

    by_day: dict[str, dict[str, Any]] = {}
    by_path: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    total = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}

    def bucket(store: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
        return store.setdefault(
            key, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}
        )

    for row in rows:
        path = KIND_TO_PATH.get(row.kind, row.kind or "unknown")
        model_key = row.model or row.provider or "unknown"
        price = _price_for(row.model or "", row.provider or "", pricing)
        cost = 0.0
        if price is not None:
            cost = (row.input_tokens * price["input"] + row.output_tokens * price["output"]) / 1_000_000
        for store, key in ((by_day, str(row.day)), (by_path, path), (by_model, model_key)):
            entry = bucket(store, key)
            entry["calls"] += int(row.calls)
            entry["input_tokens"] += int(row.input_tokens)
            entry["output_tokens"] += int(row.output_tokens)
            entry["cost"] += cost
        if price is None:
            by_model[model_key]["priced"] = False
        else:
            by_model[model_key].setdefault("priced", True)
        total["calls"] += int(row.calls)
        total["input_tokens"] += int(row.input_tokens)
        total["output_tokens"] += int(row.output_tokens)
        total["cost"] += cost

    for store in (by_day, by_path, by_model):
        for entry in store.values():
            entry["cost"] = round(entry["cost"], 6)
    total["cost"] = round(total["cost"], 6)
    return {
        "start_day": start_day.isoformat(),
        "end_day": end_day.isoformat(),
        "total": total,
        "by_day": by_day,
        "by_path": by_path,
        "by_model": by_model,
        "fast_path": await fast_path_share(session, start_day=start_day, end_day=end_day),
    }


async def fast_path_share(
    session: AsyncSession, *, start_day: date, end_day: date
) -> dict[str, Any]:
    """快路径分流率（V2.0 9.2 / F10）：按用户请求计数。

    share = 快路径完成的用户请求数 / 全部用户请求数。
    主口径以 ChatMessage 为准：role=user 一条 = 一个用户请求；
    role=assistant 且 tool_calls_json.route.route == "fast_path" 一条 =
    一个快路径完成请求（场景执行只记一条，不与 fast_path.execute 审计重复）。
    主动推理（kind=proposal）与一次慢思考的多轮 LLM 调用都不进分母。

    窗口内无聊天记录时（存量/回放数据）回退估算：快路径请求取
    fast_path.execute 审计数（fast_path.scene 与同请求的 execute 成对写入，
    不重复计），慢路径请求取 kind=chat 且 input_summary.round==1 的 trace 数
    （无 round 标记的存量 trace 每条按一个请求计），分母为两者之和。

    兼容字段：fast_handled=快路径完成请求数，slow_calls=非快路径用户请求数
    （旧版为慢思考 LLM 调用数，F10 起改为请求数），share 口径同上。
    """
    start, _ = _day_range(start_day)
    _, end = _day_range(end_day)
    user_requests = int(
        await session.scalar(
            select(func.count())
            .select_from(ChatMessage)
            .where(
                ChatMessage.role == "user",
                ChatMessage.created_at >= start,
                ChatMessage.created_at < end,
            )
        )
        or 0
    )
    if user_requests:
        assistant_rows = (
            await session.scalars(
                select(ChatMessage.tool_calls_json).where(
                    ChatMessage.role == "assistant",
                    ChatMessage.created_at >= start,
                    ChatMessage.created_at < end,
                )
            )
        ).all()
        fast = 0
        for raw in assistant_rows:
            try:
                payload = json.loads(raw or "")
            except (ValueError, TypeError):
                continue
            route = payload.get("route") if isinstance(payload, dict) else None
            if isinstance(route, dict) and route.get("route") == "fast_path":
                fast += 1
        fast = min(fast, user_requests)
        slow = user_requests - fast
        source = "chat_message"
    else:
        fast = int(
            await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.action == "fast_path.execute",
                    AuditLog.created_at >= start,
                    AuditLog.created_at < end,
                )
            )
            or 0
        )
        chat_traces = (
            await session.scalars(
                select(ReasoningTrace.input_summary).where(
                    ReasoningTrace.kind == "chat",
                    ReasoningTrace.created_at >= start,
                    ReasoningTrace.created_at < end,
                )
            )
        ).all()
        slow = 0
        for summary in chat_traces:
            try:
                parsed = json.loads(summary or "")
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict) and "round" in parsed:
                if parsed.get("round") == 1:
                    slow += 1
            else:
                slow += 1
        user_requests = fast + slow
        source = "audit_trace_fallback"
    return {
        "fast_handled": fast,
        "slow_calls": slow,
        "share": round(fast / user_requests, 4) if user_requests else 0.0,
        "user_requests": user_requests,
        "fast_requests": fast,
        "slow_requests": slow,
        "source": source,
        "definition": "快路径完成用户请求数/全部用户请求数（不含主动推理与多次LLM调用）",
        "compat_note": "fast_handled/slow_calls/share 为兼容字段；slow_calls 自 F10 起为非快路径用户请求数，不再是慢思考 LLM 调用数",
    }


async def check_budget(
    session: AsyncSession,
    *,
    budget: int | None = None,
    day: date | None = None,
) -> dict[str, Any]:
    """当日 token 用量与预算判定。budget 默认读 global.daily_token_budget，0/缺省=不限。

    只判定不拦截；超限处置与审计（action="budget.exceeded"）由调用方负责。
    """
    day = day or utcnow().date()
    if budget is None:
        config = await _load_global_config(session)
        budget = int(config.get("daily_token_budget") or 0)
    start, end = _day_range(day)
    used = int(
        await session.scalar(
            select(
                func.coalesce(
                    func.sum(ReasoningTrace.input_tokens + ReasoningTrace.output_tokens), 0
                )
            ).where(ReasoningTrace.created_at >= start, ReasoningTrace.created_at < end)
        )
        or 0
    )
    return {
        "day": day.isoformat(),
        "used_tokens": used,
        "budget": budget,
        "unlimited": budget <= 0,
        "exceeded": budget > 0 and used >= budget,
        "remaining": None if budget <= 0 else max(budget - used, 0),
    }


async def apply_budget_guard(session: AsyncSession, config=None) -> dict[str, Any]:
    """预算超限处置（V1.8 三期）：超限置降频标记并审计告警，恢复自动解除并审计。

    状态以最近一条 budget.exceeded / budget.recovered 审计为准，避免重复告警。
    慢路径切备用模型见 slow_path_settings_hook；无备用配置时只告警不切换。
    """
    status_info = await check_budget(session)
    last = await session.scalar(
        select(AuditLog.action)
        .where(AuditLog.action.in_(("budget.exceeded", "budget.recovered")))
        .order_by(AuditLog.id.desc()).limit(1)
    )
    was_exceeded = last == "budget.exceeded"
    exceeded = bool(status_info["exceeded"])
    transition = None
    if exceeded and not was_exceeded:
        transition = "budget.exceeded"
    elif was_exceeded and not exceeded:
        transition = "budget.recovered"
    if transition:
        session.add(AuditLog(
            action=transition, target="budget",
            detail_json=json.dumps(status_info, ensure_ascii=False),
        ))
        await session.commit()
    fallback = {}
    if config is not None:
        try:
            fallback = config.llm_settings("fallback") or {}
        except Exception:  # noqa: BLE001 - 配置异常按无备用处理
            fallback = {}
    has_fallback = bool(fallback.get("model_name"))
    return {
        **status_info,
        "throttled": exceeded,  # 主动推理降频标记，调用方据此拉长周期
        "transition": transition,
        "fallback_available": has_fallback,
        "slow_path_model": fallback.get("model_name") if exceeded and has_fallback else None,
    }


def slow_path_settings_hook(config, guard_state: dict[str, Any]) -> dict[str, Any] | None:
    """慢路径模型选择钩子：超限且有备用模型配置时返回备用 settings，否则 None（不切换）。"""
    if not guard_state.get("exceeded") or config is None:
        return None
    fallback = config.llm_settings("fallback") or {}
    return fallback if fallback.get("model_name") else None


async def resolve_slow_path_settings(session: AsyncSession, config) -> dict[str, Any] | None:
    """chat/reasoner 选模型调用点：预算超限且配了 fallback 才返回备用
    settings，否则 None（调用方保持 primary，无配置行为不变）。
    判定失败按不切换处理，绝不阻塞慢路径。安全流/快路径不走这里。"""
    try:
        guard_state = await check_budget(session)
    except Exception:  # noqa: BLE001
        return None
    try:
        return slow_path_settings_hook(config, guard_state)
    except Exception:  # noqa: BLE001
        return None
