"""模型单价自动获取：按当前配置的在线模型厂家，从其官方定价页抓取模型单价。

当前支持自动抓取：
- minimax：MiniMax 开放平台定价页（Markdown 表格，单位元/百万 tokens）；
- deepseek：DeepSeek 官方中文定价页（Markdown 表格，单位元/百万 tokens，取高峰时段价）；
- glm：智谱官方 Markdown 定价页（分档价取最高档，保守口径）；
- 本地 provider（ollama/lmstudio/vllm 及局域网 custom）：直接记 0，不抓取。
其余厂商走注册表内置参考价（reference_pricing，标注核对日期；
input/output 为 None 表示「参考价待核」），手动配置始终优先，
未知价显式标 missing/reference_pending，绝不静默记 0。

抓取结果缓存在 global.model_pricing_auto，成功缓存 24 小时，失败 10 分钟后重试；
手动配置的 global.model_pricing 始终优先于自动抓取值。任何抓取失败都不影响统计接口。
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx
import structlog

logger = structlog.get_logger(__name__)

PRICING_URLS: dict[str, str] = {
    "minimax": "https://platform.minimaxi.com/docs/guides/pricing.md",
    "deepseek": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing.md",
    "glm": "https://docs.bigmodel.cn/cn/guide/start/pricing.md",
}

from app.llm.providers import PROVIDERS as _LLM_PROVIDERS

LOCAL_PROVIDERS = {
    name for name, meta in _LLM_PROVIDERS.items() if meta.get("privacy") == "local"
}
LOCAL_PROVIDER_LABELS = {
    name: str(_LLM_PROVIDERS[name].get("label") or name) for name in LOCAL_PROVIDERS
}
PROVIDER_LABELS = {
    name: str(meta.get("label") or name) for name, meta in _LLM_PROVIDERS.items()
}
PROVIDER_LABELS.update({
    "minimax": "MiniMax 开放平台",
    "deepseek": "DeepSeek 开放平台",
    "glm": "智谱开放平台",
})
REFERENCE_PRICING_DATE = "2027-01-01"

CACHE_KEY = "model_pricing_auto"
TTL = timedelta(hours=24)
RETRY_AFTER = timedelta(minutes=10)
FETCH_TIMEOUT = 8.0
USER_AGENT = "bytesHome-agent/2.3 (pricing-fetch)"

Fetcher = Callable[[str], Awaitable[str]]

_DEEPSEEK_FOOTNOTE_RE = re.compile(r"[（(]\d+[）)]\s*$")
_STRIKE_RE = re.compile(r"~~[^~]*~~")
_DEEPSEEK_ALIASES = {
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
}


async def _default_fetcher(url: str) -> str:
    async with httpx.AsyncClient(
        timeout=FETCH_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.text


def _clean_cell(cell: str) -> str:
    text = html.unescape(cell)
    text = re.sub(r"<[^>]+>", "", text)
    for token in ("**", "__", "`"):
        text = text.replace(token, "")
    return re.sub(r"\s+", " ", text).strip()


def _price_number(cell: str) -> float | None:
    text = _clean_cell(cell).replace(",", "")
    # 历史模型表用删除线标原价，取现价
    text = _STRIKE_RE.sub(" ", text)
    match = re.search(r"\d+(?:\.\d+)?", text)
    return float(match.group(0)) if match else None


def _strip_blockquote(line: str) -> str:
    text = line.lstrip()
    while text.startswith(">"):
        text = text[1:].lstrip()
    return text


def _table_cells(line: str) -> list[str] | None:
    text = _strip_blockquote(line).strip()
    if not text.startswith("|"):
        return None
    return [cell.strip() for cell in text.strip("|").split("|")]


def parse_minimax_pricing(markdown: str) -> dict[str, dict[str, Any]]:
    """解析 MiniMax 开放平台定价 Markdown 的语言模型表（元/百万 tokens）。"""
    prices: dict[str, dict[str, Any]] = {}
    in_text_section = False
    for line in markdown.splitlines():
        plain = _strip_blockquote(line).strip()
        if plain.startswith("## "):
            in_text_section = "语言模型" in plain or "text" in plain.lower()
            continue
        if not in_text_section:
            continue
        cells = _table_cells(line)
        if not cells or len(cells) < 3:
            continue
        name = _clean_cell(cells[0])
        if not name or name.startswith(("-", ":")):
            continue
        input_price = _price_number(cells[1])
        output_price = _price_number(cells[2])
        if input_price is None or output_price is None:
            continue
        prices[name] = {
            "input": input_price,
            "output": output_price,
            "currency": "CNY",
        }
    return prices


def _clean_model_name(cell: str) -> str:
    name = _clean_cell(cell).strip("<>").strip()
    return _DEEPSEEK_FOOTNOTE_RE.sub("", name).strip()


def parse_deepseek_pricing(markdown: str) -> dict[str, dict[str, Any]]:
    """解析 DeepSeek 官方中文定价 Markdown（元/百万 tokens）。

    表内同时有缓存命中/未命中、空闲/高峰分档；按保守口径取「缓存未命中输入 + 输出」的高峰价，
    高峰行缺失时退回空闲价（官网说明空闲为高峰半价，高峰时段仅占工作日部分时段）。
    """
    models: list[str] = []
    peak: dict[str, dict[str, float]] = {}
    off_peak: dict[str, dict[str, float]] = {}

    for line in markdown.splitlines():
        cells = _table_cells(line)
        if not cells or len(cells) < 4:
            continue
        first = _clean_cell(cells[0])
        if first in ("模型", "MODEL"):
            candidates = [_clean_model_name(cell) for cell in cells[3:]]
            if candidates and all(candidates) and any(
                "deepseek" in name.lower() for name in candidates
            ):
                models = candidates
            continue
        if not models:
            continue
        if not (first.startswith("价格") or first.upper().startswith("PRICING")):
            continue
        label = _clean_cell(cells[1]).upper()
        tier = _clean_cell(cells[2]).upper()
        if "缓存命中" in label or "CACHE HIT" in label:
            continue
        if "缓存未命中" in label or "CACHE MISS" in label:
            field = "input"
        elif "输出" in label or "OUTPUT" in label:
            field = "output"
        else:
            continue
        is_peak = "高峰" in tier or "PEAK" in tier
        target = peak if is_peak else off_peak
        for index, model in enumerate(models):
            position = 3 + index
            if position >= len(cells):
                continue
            value = _price_number(cells[position])
            if value is not None:
                target.setdefault(model, {})[field] = value

    prices: dict[str, dict[str, Any]] = {}
    for model in models:
        entry = {**off_peak.get(model, {}), **peak.get(model, {})}
        if "input" not in entry or "output" not in entry:
            continue
        prices[model] = {**entry, "currency": "CNY"}
    for alias, target in _DEEPSEEK_ALIASES.items():
        if target in prices:
            prices.setdefault(alias, dict(prices[target]))
    return prices


def parse_glm_pricing(markdown: str) -> dict[str, dict[str, Any]]:
    """解析智谱官方 Markdown 定价页（元/百万 tokens）。

    表头含「输入单价/输出单价」的表才解析；同一模型多档（按输入长度分档）
    取最高档，保守口径；「免费」记 0。
    """
    prices: dict[str, dict[str, Any]] = {}
    in_price_table = False
    for line in markdown.splitlines():
        cells = _table_cells(line)
        if not cells:
            continue
        joined = " ".join(_clean_cell(cell) for cell in cells)
        if "输入单价" in joined and "输出单价" in joined:
            in_price_table = True
            continue
        if not in_price_table or len(cells) < 4:
            continue
        name = _clean_cell(cells[0]).lower()
        if not name.startswith("glm") or name.startswith(("-", ":")):
            continue

        def _value(cell: str) -> float | None:
            if "免费" in _clean_cell(cell):
                return 0.0
            return _price_number(cell)

        input_price = _value(cells[2])
        output_price = _value(cells[3])
        if input_price is None or output_price is None:
            continue
        entry = prices.setdefault(
            name, {"input": 0.0, "output": 0.0, "currency": "CNY"})
        entry["input"] = max(entry["input"], input_price)
        entry["output"] = max(entry["output"], output_price)
    return prices


def parse_provider_pricing(provider: str, text: str) -> dict[str, dict[str, Any]]:
    if provider == "minimax":
        return parse_minimax_pricing(text)
    if provider == "deepseek":
        return parse_deepseek_pricing(text)
    if provider == "glm":
        return parse_glm_pricing(text)
    raise ValueError(f"unsupported pricing provider: {provider}")


def reference_pricing() -> dict[str, dict[str, Any]]:
    """注册表内置参考价（扁平模型名表）；待核条目 input/output 为 None。"""
    result: dict[str, dict[str, Any]] = {}
    for provider, meta in _LLM_PROVIDERS.items():
        for model, price in (meta.get("reference_pricing") or {}).items():
            if not isinstance(price, dict):
                continue
            # 同名模型在不同厂商价格不同（如 gpt-5-mini 直连 vs 聚合），
            # 键带 provider 前缀，lookup_price 优先按 provider:model 查。
            result[f"{provider}:{model}"] = {
                "input": price.get("input"),
                "output": price.get("output"),
                "currency": str(price.get("currency") or "CNY"),
                "provider": provider,
                "source": "reference",
                "checked_at": REFERENCE_PRICING_DATE,
            }
    return result


async def fetch_provider_pricing(
    provider: str, *, fetcher: Fetcher | None = None
) -> tuple[str, dict[str, dict[str, Any]]]:
    url = PRICING_URLS[provider]
    text = await (fetcher or _default_fetcher)(url)
    prices = parse_provider_pricing(provider, text)
    if not prices:
        raise ValueError("定价页未解析到模型价格")
    return url, prices


def configured_models(config: Any) -> list[dict[str, str]]:
    """读取当前配置的 primary/fallback (provider, model) 组合，去重保序。"""
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for which in ("primary", "fallback"):
        try:
            settings = config.llm_settings(which) or {}
        except Exception:  # noqa: BLE001 - 配置读取失败按未配置处理
            settings = {}
        provider = str(settings.get("provider") or "").strip().lower()
        model = str(settings.get("model_name") or "").strip()
        if not provider or not model:
            continue
        key = (provider, model)
        if key in seen:
            continue
        seen.add(key)
        entries.append({"provider": provider, "model": model})
    return entries


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _fmt_dt(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _needs_refresh(
    entry: dict[str, Any], *, force: bool, now: datetime
) -> bool:
    if force:
        return True
    checked_at = _parse_dt(entry.get("checked_at"))
    if entry.get("prices"):
        if checked_at is None:
            return True
        age = now - checked_at
        if entry.get("error") and age < RETRY_AFTER:
            return False
        return age >= TTL
    if checked_at is None:
        return True
    return now - checked_at >= RETRY_AFTER


def _flatten_models(providers: dict[str, Any]) -> dict[str, dict[str, Any]]:
    models: dict[str, dict[str, Any]] = {}
    for provider, entry in providers.items():
        prices = entry.get("prices") if isinstance(entry, dict) else None
        if not isinstance(prices, dict):
            continue
        for model, price in prices.items():
            if not isinstance(price, dict):
                continue
            models[str(model)] = {
                "input": float(price.get("input") or 0.0),
                "output": float(price.get("output") or 0.0),
                "currency": str(price.get("currency") or "CNY"),
                "provider": provider,
            }
    return models


async def ensure_auto_pricing(
    config: Any,
    *,
    force: bool = False,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """按已配置在线厂家刷新自动单价缓存；返回最新缓存结构。

    失败只记错误并保留旧价格，绝不抛出影响统计接口。
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)

    try:
        global_cfg = dict(config.get("global") or {})
    except Exception:  # noqa: BLE001
        global_cfg = {}
    auto = dict(global_cfg.get(CACHE_KEY) or {})
    providers_cache = dict(auto.get("providers") or {})

    targets: list[str] = []
    for item in configured_models(config):
        provider = item["provider"]
        if provider in PRICING_URLS and provider not in targets:
            targets.append(provider)

    changed = False
    for provider in targets:
        entry = dict(providers_cache.get(provider) or {})
        if not _needs_refresh(entry, force=force, now=current):
            continue
        try:
            url, prices = await fetch_provider_pricing(provider, fetcher=fetcher)
        except Exception as exc:  # noqa: BLE001 - 抓价失败降级保留旧价
            logger.warning(
                "pricing.fetch_failed", provider=provider, error=str(exc)[:200]
            )
            entry["checked_at"] = _fmt_dt(current)
            entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
            entry.setdefault("url", PRICING_URLS.get(provider, ""))
            entry.setdefault("prices", {})
            entry.setdefault("fetched_at", None)
        else:
            entry["checked_at"] = _fmt_dt(current)
            entry["fetched_at"] = _fmt_dt(current)
            entry["url"] = url
            entry["error"] = None
            entry["prices"] = prices
        providers_cache[provider] = entry
        changed = True

    if changed:
        auto = {
            "checked_at": _fmt_dt(current),
            "providers": providers_cache,
            "models": _flatten_models(providers_cache),
        }
        global_cfg[CACHE_KEY] = auto
        try:
            await config.set("global", global_cfg)
        except Exception:  # noqa: BLE001 - 缓存写失败不阻断统计
            logger.warning("pricing.cache_write_failed", exc_info=True)
    else:
        # 未触发刷新时也确保返回最新扁平模型表（兼容旧缓存）
        auto = {
            "checked_at": auto.get("checked_at"),
            "providers": providers_cache,
            "models": _flatten_models(providers_cache),
        }
    return auto


def auto_pricing_models(global_cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = (global_cfg or {}).get(CACHE_KEY)
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for name, price in models.items():
        if not isinstance(price, dict):
            continue
        result[str(name)] = {
            "input": float(price.get("input") or 0.0),
            "output": float(price.get("output") or 0.0),
        }
    return result


def lookup_price(
    model: str, provider: str, pricing: dict[str, Any]
) -> dict[str, Any] | None:
    """按模型名（其次厂家名）查单价，大小写不敏感；再兼容带规格后缀的历史表头。"""
    normalized: dict[str, dict[str, Any]] = {}
    for key, entry in (pricing or {}).items():
        if isinstance(entry, dict):
            normalized[str(key).strip().lower()] = entry
    model_key = str(model or "").strip().lower()
    provider_key = str(provider or "").strip().lower()
    scoped_key = f"{provider_key}:{model_key}" if provider_key and model_key else ""
    for key in (scoped_key, model_key, provider_key):
        if key and key in normalized:
            entry = normalized[key]
            if entry.get("input") is None or entry.get("output") is None:
                return None  # 参考价待核：显式未知，不冒充 0 价
            return {
                "input": float(entry.get("input") or 0.0),
                "output": float(entry.get("output") or 0.0),
                "currency": str(entry.get("currency") or "CNY"),
            }
    if model_key:
        for key in sorted(normalized, key=len):
            if key.startswith(model_key + " "):
                entry = normalized[key]
                if entry.get("input") is None or entry.get("output") is None:
                    return None
                return {
                    "input": float(entry.get("input") or 0.0),
                    "output": float(entry.get("output") or 0.0),
                    "currency": str(entry.get("currency") or "CNY"),
                }
    return None


def pricing_report(config: Any) -> dict[str, Any]:
    """给统计页展示的单价来源与当前配置模型单价。"""
    try:
        global_cfg = config.get("global") or {}
    except Exception:  # noqa: BLE001
        global_cfg = {}
    auto = global_cfg.get(CACHE_KEY) if isinstance(global_cfg, dict) else None
    auto = auto if isinstance(auto, dict) else {}
    manual = global_cfg.get("model_pricing") if isinstance(global_cfg, dict) else None
    manual = manual if isinstance(manual, dict) else {}
    # 优先级：手动 > 自动抓取 > 内置参考价；本地 provider 0 价兜底
    reference = reference_pricing()
    combined: dict[str, Any] = {
        **{k: v for k, v in reference.items()
           if v.get("input") is not None and v.get("output") is not None},
        **auto_pricing_models(global_cfg),
        **{name: {"input": 0.0, "output": 0.0, "currency": "CNY"}
           for name in LOCAL_PROVIDERS},
        **{k: v for k, v in manual.items() if isinstance(v, dict)},
    }

    models = []
    for item in configured_models(config):
        provider, model = item["provider"], item["model"]
        if provider in LOCAL_PROVIDERS:
            models.append(
                {
                    "provider": provider,
                    "provider_label": PROVIDER_LABELS.get(provider, provider),
                    "model": model,
                    "input": 0.0,
                    "output": 0.0,
                    "currency": "CNY",
                    "source": "local",
                }
            )
            continue
        manual_price = lookup_price(model, provider, manual)
        if manual_price is not None:
            price = manual_price
            source = "manual"
        else:
            price = lookup_price(model, provider, combined)
            if price is not None:
                auto_price = lookup_price(
                    model, provider, auto_pricing_models(global_cfg))
                source = "auto" if auto_price is not None else "reference"
            elif lookup_price(model, provider, reference) is not None:
                source = "reference"
            else:
                # 注册表里有该模型但价格待核，或完全未知：显式标记
                known_pending = f"{provider}:{model}".lower() in {
                    str(m).lower() for m in reference}
                source = "reference_pending" if known_pending else "missing"
        models.append(
            {
                "provider": provider,
                "provider_label": PROVIDER_LABELS.get(provider, provider),
                "model": model,
                "input": price["input"] if price else None,
                "output": price["output"] if price else None,
                "currency": price["currency"] if price else "CNY",
                "source": source,
            }
        )

    providers = []
    for provider, entry in (auto.get("providers") or {}).items():
        if not isinstance(entry, dict):
            continue
        providers.append(
            {
                "provider": provider,
                "provider_label": PROVIDER_LABELS.get(provider, provider),
                "url": entry.get("url") or PRICING_URLS.get(provider, ""),
                "fetched_at": entry.get("fetched_at"),
                "checked_at": entry.get("checked_at"),
                "error": entry.get("error"),
                "model_count": len(entry.get("prices") or {}),
            }
        )
    return {
        "currency": "CNY",
        "unit": "元/百万 tokens",
        "models": models,
        "providers": providers,
        "auto_enabled": True,
    }
