from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import AuditLog, ReasoningTrace, SystemConfig
from app.services.cost import aggregate_usage, check_budget

DAY = datetime(2026, 12, 24, 10, 0, 0)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _seed(session) -> None:
    session.add_all(
        [
            ReasoningTrace(trace_id="t1", kind="chat", provider="deepseek", model="deepseek-chat",
                           input_tokens=1_000_000, output_tokens=500_000, created_at=DAY),
            ReasoningTrace(trace_id="t2", kind="proposal", provider="deepseek", model="deepseek-chat",
                           input_tokens=200_000, output_tokens=100_000, created_at=DAY),
            ReasoningTrace(trace_id="t3", kind="memory", provider="ollama", model="qwen-local",
                           input_tokens=50_000, output_tokens=10_000, created_at=DAY),
            ReasoningTrace(trace_id="t4", kind="chat", provider="mystery", model="unknown-x",
                           input_tokens=10_000, output_tokens=5_000, created_at=DAY),
            ReasoningTrace(trace_id="t5", kind="chat", provider="deepseek", model="deepseek-chat",
                           input_tokens=999, output_tokens=999, created_at=DAY - timedelta(days=30)),
            AuditLog(action="fast_path.execute", created_at=DAY),
            AuditLog(action="fast_path.scene", created_at=DAY),
            AuditLog(action="fast_path.denied", created_at=DAY),
        ]
    )
    await session.commit()


async def test_aggregate_by_day_path_model_and_cost(session) -> None:
    await _seed(session)
    pricing = {"deepseek-chat": {"input": 2.0, "output": 8.0}, "ollama": {"input": 0, "output": 0}}
    result = await aggregate_usage(
        session, start_day=DAY.date(), end_day=DAY.date(), pricing=pricing
    )
    assert result["total"]["calls"] == 4  # 30 天前的 t5 不在窗口内
    assert result["by_path"]["slow"]["calls"] == 2
    assert result["by_path"]["proactive"]["input_tokens"] == 200_000
    assert result["by_path"]["memory"]["calls"] == 1
    # deepseek: (1.2M*2 + 0.6M*8)/1M = 7.2 元
    assert result["by_model"]["deepseek-chat"]["cost"] == pytest.approx(7.2)
    assert result["by_model"]["qwen-local"]["cost"] == 0.0
    assert result["by_model"]["unknown-x"]["priced"] is False
    assert result["by_model"]["unknown-x"]["cost"] == 0.0
    assert result["by_day"]["2026-12-24"]["calls"] == 4
    # F10 按请求计数：无聊天记录时回退估算。fast_path.scene 与同请求
    # execute 成对写入不重复计，快路径请求 1；慢思考请求 2（chat trace）
    fast_path = result["fast_path"]
    assert fast_path["fast_handled"] == 1 and fast_path["slow_calls"] == 2
    assert fast_path["user_requests"] == 3 and fast_path["share"] == round(1 / 3, 4)
    assert fast_path["source"] == "audit_trace_fallback"


async def test_check_budget_unlimited_and_exceeded(session) -> None:
    await _seed(session)
    unlimited = await check_budget(session, day=DAY.date())
    assert unlimited["unlimited"] is True and unlimited["exceeded"] is False
    assert unlimited["used_tokens"] == 1_000_000 + 500_000 + 200_000 + 100_000 + 60_000 + 15_000

    session.add(SystemConfig(key="global", value=json.dumps({"daily_token_budget": 1_000_000})))
    await session.commit()
    exceeded = await check_budget(session, day=DAY.date())
    assert exceeded["budget"] == 1_000_000 and exceeded["exceeded"] is True
    assert exceeded["remaining"] == 0

    roomy = await check_budget(session, budget=10_000_000, day=DAY.date())
    assert roomy["exceeded"] is False and roomy["remaining"] > 0
