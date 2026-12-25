from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import ReasoningTrace, SystemConfig
from app.services.cost import aggregate_usage
from app.services.pricing import (
    PRICING_URLS,
    ensure_auto_pricing,
    parse_deepseek_pricing,
    parse_minimax_pricing,
    pricing_report,
)

MINIMAX_MD = """# 模型价格

## 语言模型

### 官方模型

| **模型** | **输入价格**  元/百万 tokens | **输出价格**  元/百万 tokens | **缓存读取**  元/百万 tokens |
| :- | :-: | :-: | :-: |
| **MiniMax-M4** | 5.00 | 20.00 | 0.30 |
| **MiniMax-M3.1-Flash** | 1.00 | 4.00 | 0.10 |

### 三方模型

| **模型** | **输入价格**  元/百万 tokens | **输出价格**  元/百万 tokens | **缓存读取**  元/百万 tokens |
| :- | :-: | :-: | :-: |
| **DeepSeek-Flash**（高峰） | 2.00 | 8.00 | 0.04 |

## 视频

| 模型 | 输出 | 价格 |
| :- | :-: | :-: |
| 视频模型 | 1080p | 99 |
"""

DEEPSEEK_MD = """## 模型细节

| 模型 | 模型 | 模型 | deepseek-flash(1) | deepseek-v4-pro |
| --- | --- | --- | --- | --- |
| 价格(2) | 百万tokens输入 / （缓存命中） | 空闲时段 | 0.02元 | 0.15元 |
| 价格(2) | 百万tokens输入 / （缓存命中） | 高峰时段 | 0.04元 | 0.30元 |
| 价格(2) | 百万tokens输入 / （缓存未命中） | 空闲时段 | 1元 | 4.5元 |
| 价格(2) | 百万tokens输入 / （缓存未命中） | 高峰时段 | 2元 | 9.0元 |
| 价格(2) | 百万tokens输出 | 空闲时段 | 4元 | 13.5元 |
| 价格(2) | 百万tokens输出 | 高峰时段 | 8元 | 27.0元 |
"""


def test_parse_minimax_pricing_reads_text_models_only() -> None:
    prices = parse_minimax_pricing(MINIMAX_MD)
    assert prices["MiniMax-M3.1-Flash"] == {
        "input": 1.0,
        "output": 4.0,
        "currency": "CNY",
    }
    assert prices["MiniMax-M4"] == {"input": 5.0, "output": 20.0, "currency": "CNY"}
    assert "视频模型" not in prices


def test_parse_deepseek_pricing_takes_peak_cache_miss_rates() -> None:
    prices = parse_deepseek_pricing(DEEPSEEK_MD)
    assert prices["deepseek-flash"] == {"input": 2.0, "output": 8.0, "currency": "CNY"}
    assert prices["deepseek-v4-pro"] == {"input": 9.0, "output": 27.0, "currency": "CNY"}
    # 旧模型名按官网说明仍按 Flash 计费
    assert prices["deepseek-v4-flash"]["input"] == 2.0


class FakeConfig:
    def __init__(self, primary, fallback=None, global_cfg=None):
        self.store = {
            "global": dict(global_cfg or {}),
            "llm.primary": primary,
            "llm.fallback": fallback,
        }

    def get(self, key, default=None):
        return self.store.get(key, default)

    async def set(self, key, value, *, encrypted=False):
        self.store[key] = value

    def llm_settings(self, which="primary"):
        if which == "fallback":
            return self.store.get("llm.fallback") or {}
        return self.store.get("llm.primary") or {}


async def test_ensure_auto_pricing_caches_and_refreshes() -> None:
    calls = []

    async def fetcher(url):
        calls.append(url)
        return MINIMAX_MD

    config = FakeConfig({"provider": "minimax", "model_name": "MiniMax-M3.1-Flash"})
    start = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)
    state = await ensure_auto_pricing(config, fetcher=fetcher, now=start)
    assert calls == [PRICING_URLS["minimax"]]
    assert state["models"]["MiniMax-M3.1-Flash"]["input"] == 1.0
    assert state["models"]["MiniMax-M3.1-Flash"]["output"] == 4.0
    assert config.store["global"]["model_pricing_auto"]["providers"]["minimax"]["error"] is None

    # 24 小时内不重复抓取
    await ensure_auto_pricing(config, fetcher=fetcher, now=start + timedelta(hours=1))
    assert len(calls) == 1

    # 过期后重新抓取
    await ensure_auto_pricing(config, fetcher=fetcher, now=start + timedelta(hours=25))
    assert len(calls) == 2


async def test_ensure_auto_pricing_keeps_old_price_on_failure() -> None:
    async def ok_fetcher(url):
        return MINIMAX_MD

    async def fail_fetcher(url):
        raise OSError("network unreachable")

    config = FakeConfig({"provider": "minimax", "model_name": "MiniMax-M3.1-Flash"})
    start = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)
    await ensure_auto_pricing(config, fetcher=ok_fetcher, now=start)

    state = await ensure_auto_pricing(
        config, force=True, fetcher=fail_fetcher, now=start + timedelta(hours=1)
    )
    entry = state["providers"]["minimax"]
    assert "network unreachable" in entry["error"]
    assert state["models"]["MiniMax-M3.1-Flash"]["input"] == 1.0

    report = pricing_report(config)
    assert report["providers"][0]["error"]
    model = report["models"][0]
    assert model["model"] == "MiniMax-M3.1-Flash"
    assert model["input"] == 1.0 and model["output"] == 4.0
    assert model["source"] == "auto"


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def test_aggregate_usage_uses_cached_auto_pricing(session) -> None:
    session.add(
        SystemConfig(
            key="global",
            value=json.dumps(
                {
                    "model_pricing_auto": {
                        "models": {
                            "MiniMax-M3.1-Flash": {"input": 1.0, "output": 4.0}
                        }
                    },
                    "model_pricing": {},
                }
            ),
        )
    )
    session.add(
        ReasoningTrace(
            trace_id="auto-price-1",
            kind="chat",
            provider="minimax",
            model="MiniMax-M3.1-Flash",
            input_tokens=1_000_000,
            output_tokens=500_000,
            created_at=datetime(2026, 12, 25, 10, 0),
        )
    )
    await session.commit()
    result = await aggregate_usage(
        session, start_day=datetime(2026, 12, 25).date(), end_day=datetime(2026, 12, 25).date()
    )
    assert result["total"]["cost"] == pytest.approx(3.0)
    assert result["by_model"]["MiniMax-M3.1-Flash"]["priced"] is True

    # 手动单价覆盖自动抓取价
    row = await session.get(SystemConfig, "global")
    row.value = json.dumps(
        {
            "model_pricing_auto": {
                "models": {
                    "MiniMax-M3.1-Flash": {"input": 1.0, "output": 4.0}
                }
            },
            "model_pricing": {
                "MiniMax-M3.1-Flash": {"input": 2.0, "output": 8.0}
            },
        }
    )
    await session.commit()
    override = await aggregate_usage(
        session, start_day=datetime(2026, 12, 25).date(), end_day=datetime(2026, 12, 25).date()
    )
    assert override["total"]["cost"] == pytest.approx(6.0)


def test_pricing_report_marks_local_model_zero() -> None:
    config = FakeConfig({"provider": "ollama", "model_name": "qwen3:8b"})
    report = pricing_report(config)
    assert report["models"][0]["source"] == "local"
    assert report["models"][0]["input"] == 0.0
    assert report["providers"] == []


async def test_notifier_separates_provider_accepted_from_delivered() -> None:
    from app.notify.notifier import MultiNotifier

    class LegacyNotifier:
        async def notify_proposal(self, member, proposal):
            return True

    notifier = MultiNotifier(LegacyNotifier())
    status = await notifier.notify_proposal_status(None, {"id": 1})
    assert status == {"accepted": True, "delivered": False}
