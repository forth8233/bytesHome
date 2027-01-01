"""主流大模型扩充：注册表完整性、能力驱动参数组装、隐私硬规则、定价回退。"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from app.llm.client import LLMClient
from app.llm.embeddings import EMBEDDING_PROVIDERS
from app.llm.providers import (
    GROUPS,
    PRIVACY_TIERS,
    PROVIDERS,
    build_chat_payload,
    extract_cache_tokens,
    extract_reasoning,
    probe,
    resolve_capabilities,
    resolve_privacy,
)
from app.services.pricing import (
    lookup_price,
    parse_glm_pricing,
    pricing_report,
    reference_pricing,
)

@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch):
    for var in ("http_proxy", "https_proxy", "all_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)


REQUIRED_FIELDS = {
    "label", "group", "default_base_url", "requires_api_key", "privacy",
    "models", "embedding_model", "supports_json_schema",
    "supports_json_object", "json_object_needs_prompt_hint",
    "ignores_temperature", "temperature_range", "max_tokens_param",
    "thinking_control", "reasoning_content_field", "cache_usage_fields",
    "model_overrides", "reference_pricing", "notes",
}

EXPECTED = {
    # 国内
    "deepseek", "minimax", "qwen", "kimi", "glm", "doubao", "hunyuan",
    "ernie", "stepfun",
    # 国外
    "openai", "gemini", "anthropic", "xai", "mistral",
    # 聚合/供应商
    "siliconflow", "openrouter", "opencode_zen", "ai302", "gitee_ai",
    "modelscope", "novita", "fireworks", "deepinfra", "cerebras",
    "nvidia_nim",
    # 本地 + 自定义
    "ollama", "lmstudio", "vllm", "custom",
}


def test_registry_covers_expected_providers():
    assert EXPECTED <= set(PROVIDERS)


def test_registry_entries_complete_and_valid():
    for name, meta in PROVIDERS.items():
        assert REQUIRED_FIELDS <= set(meta), name
        assert meta["group"] in GROUPS, name
        assert meta["privacy"] in PRIVACY_TIERS, name
        assert isinstance(meta["models"], list), name
        assert meta["max_tokens_param"] in ("max_tokens", "max_completion_tokens"), name
        if meta["group"] not in ("local", "custom"):
            assert meta["default_base_url"].startswith("https://"), name
            assert meta["requires_api_key"] is True, name
        bounds = meta["temperature_range"]
        if bounds is not None:
            assert len(bounds) == 2 and bounds[0] <= bounds[1], name
        for model, price in meta["reference_pricing"].items():
            assert price["currency"] in ("CNY", "USD"), (name, model)
            # 待核价必须双 None，不许半编造
            assert (price["input"] is None) == (price["output"] is None), (name, model)


def test_embedding_providers_derived_from_registry():
    for name, meta in PROVIDERS.items():
        if meta["embedding_model"]:
            assert name in EMBEDDING_PROVIDERS, name
            assert EMBEDDING_PROVIDERS[name]["default_model"]
        else:
            assert name not in EMBEDDING_PROVIDERS, name
    # MiniMax 向量保持中国区 + texts 字段
    assert EMBEDDING_PROVIDERS["minimax"]["request_field"] == "texts"
    assert EMBEDDING_PROVIDERS["minimax"]["privacy"] == "online_cn"


def test_openai_reasoning_model_payload():
    payload, tier = build_chat_payload(
        "openai", "gpt-5-mini", [{"role": "user", "content": "hi"}],
        max_tokens=512, temperature=0.7,
        json_schema={"type": "object"}, ensure_json_hint=lambda m: m)
    assert payload["max_completion_tokens"] == 512
    assert "max_tokens" not in payload
    assert "temperature" not in payload  # 推理模型忽略 temperature，不发送
    assert payload["reasoning_effort"] == "minimal"
    assert payload["response_format"]["type"] == "json_schema"
    assert tier == 1


def test_openai_non_reasoning_model_payload():
    payload, _ = build_chat_payload(
        "openai", "gpt-4.1-mini", [{"role": "user", "content": "hi"}],
        temperature=0.7)
    assert payload["max_tokens"] == 1024
    assert payload["temperature"] == 0.7
    assert "reasoning_effort" not in payload


def test_thinking_control_per_provider():
    cases = {
        ("qwen", "qwen-plus"): {"enable_thinking": False},
        ("glm", "glm-4.7"): {"thinking": {"type": "disabled"}},
        ("doubao", "doubao-seed-1-6-250615"): {"thinking": {"type": "disabled"}},
        ("gemini", "gemini-2.5-flash"): {"reasoning_effort": "low"},
        ("openrouter", "deepseek/deepseek-chat"): {"reasoning": {"enabled": False}},
        ("deepseek", "deepseek-flash"): {"thinking": {"type": "disabled"}},
    }
    for (provider, model), expected in cases.items():
        payload, _ = build_chat_payload(
            provider, model, [{"role": "user", "content": "hi"}])
        for key, value in expected.items():
            assert payload[key] == value, (provider, key)
    # DeepSeek 旧模型不带 thinking 参数，避免整单 400
    payload, _ = build_chat_payload(
        "deepseek", "deepseek-chat", [{"role": "user", "content": "hi"}])
    assert "thinking" not in payload


def test_temperature_clamped_to_provider_range():
    payload, _ = build_chat_payload(
        "kimi", "kimi-k3", [{"role": "user", "content": "hi"}], temperature=1.8)
    assert payload["temperature"] == 1.0
    payload, _ = build_chat_payload(
        "anthropic", "claude-sonnet-4-5",
        [{"role": "user", "content": "hi"}], temperature=2.0)
    assert payload["temperature"] == 1.0
    # MiniMax 忽略 temperature：不发送
    payload, _ = build_chat_payload(
        "minimax", "MiniMax-M2", [{"role": "user", "content": "hi"}],
        temperature=0.5)
    assert "temperature" not in payload


def test_json_tiers_and_hint():
    hint = lambda msgs: [*msgs, {"role": "user", "content": "json"}]  # noqa: E731
    # anthropic 兼容层保守：tier3 + prompt hint
    payload, tier = build_chat_payload(
        "anthropic", "claude-haiku-4-5", [{"role": "user", "content": "hi"}],
        json_schema={"type": "object"}, ensure_json_hint=hint)
    assert tier == 3 and "response_format" not in payload
    assert payload["messages"][-1]["content"] == "json"
    # deepseek json_object + hint
    payload, tier = build_chat_payload(
        "deepseek", "deepseek-chat", [{"role": "user", "content": "hi"}],
        json_schema={"type": "object"}, ensure_json_hint=hint)
    assert tier == 2
    assert payload["response_format"] == {"type": "json_object"}
    # custom 保守默认
    payload, tier = build_chat_payload(
        "custom", "any-model", [{"role": "user", "content": "hi"}],
        json_schema={"type": "object"}, ensure_json_hint=hint)
    assert tier == 2 and payload["response_format"] == {"type": "json_object"}


def test_resolve_privacy_by_base_url():
    assert resolve_privacy("ollama") == "local"
    assert resolve_privacy("qwen") == "online_cn"
    assert resolve_privacy("openai") == "online_overseas"
    assert resolve_privacy("minimax", "https://api.minimax.cn/v1") == "online_cn"
    assert resolve_privacy("minimax", "https://api.minimax.io/v1") == "online_overseas"
    assert resolve_privacy("custom", "http://192.168.1.10:8000/v1") == "local"
    assert resolve_privacy("custom", "http://localhost:1234/v1") == "local"
    assert resolve_privacy("custom", "https://example.com/v1") == "online_overseas"
    assert resolve_privacy("vllm", "http://10.0.0.5:8000/v1") == "local"


def test_reasoning_and_cache_extraction():
    assert extract_reasoning("openrouter", "x", {"reasoning": "think"}) == "think"
    assert extract_reasoning("deepseek", "deepseek-chat",
                             {"reasoning_content": "t"}) == "t"
    usage = {"prompt_tokens_details": {"cached_tokens": 128}}
    assert extract_cache_tokens("openai", "gpt-5-mini", usage) == 128
    usage = {"prompt_cache_hit_tokens": 64}
    assert extract_cache_tokens("deepseek", "deepseek-chat", usage) == 64
    assert extract_cache_tokens("ollama", "qwen3", usage) == 0


class _FakeConfig:
    def __init__(self, primary, fallback=None, allow=False):
        self._primary = primary
        self._fallback = fallback or {}
        self._allow = allow
        self.usage = {}

    def llm_settings(self, which="primary"):
        return dict(self._primary if which == "primary" else self._fallback)

    def global_settings(self):
        return {"llm_privacy": {"allow_overseas_habit_summary": self._allow}}

    def get(self, key):
        return self.usage.get(key)

    async def set(self, key, value, **kwargs):
        self.usage[key] = value


class _Out(BaseModel):
    ok: bool = True


OVERSEAS = {"provider": "openai", "model_name": "gpt-5-mini",
            "api_base": "https://api.openai.com/v1", "api_key": "k"}
DOMESTIC = {"provider": "qwen", "model_name": "qwen-plus",
            "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "k"}


@pytest.mark.asyncio
async def test_privacy_block_no_fallback(monkeypatch):
    client = LLMClient(_FakeConfig(OVERSEAS))
    called = False

    async def fake_post(*a, **kw):  # pragma: no cover - 不应被调用
        nonlocal called
        called = True
        raise AssertionError("blocked call must not hit network")

    monkeypatch.setattr("app.llm.client.httpx.AsyncClient.post", fake_post)
    result = await client.structured_with_fallback(
        [{"role": "user", "content": "习惯"}], _Out,
        data_class="habit_summary")
    assert result.privacy_blocked is True
    assert result.ok is False
    assert "privacy" in (result.error or "")
    assert called is False


@pytest.mark.asyncio
async def test_privacy_block_downgrades_to_domestic_fallback(monkeypatch):
    import httpx

    client = LLMClient(_FakeConfig(OVERSEAS, fallback=DOMESTIC))
    seen = {}

    async def fake_post(self, url, **kwargs):
        seen["url"] = url
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    result = await client.structured_with_fallback(
        [{"role": "user", "content": "习惯"}], _Out,
        data_class="habit_summary")
    assert result.parsed_ok is True
    assert result.provider == "qwen"
    assert "dashscope" in seen["url"]


@pytest.mark.asyncio
async def test_privacy_allow_switch_and_general_class(monkeypatch):
    import httpx

    async def fake_post(self, url, **kwargs):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "prompt_tokens_details": {"cached_tokens": 5}},
        }, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    # 显式放行后习惯摘要可走国外
    client = LLMClient(_FakeConfig(OVERSEAS, allow=True))
    result = await client.structured_with_fallback(
        [{"role": "user", "content": "x"}], _Out, data_class="habit_summary")
    assert result.parsed_ok is True
    assert result.cache_hit_tokens == 5
    # general 类不受硬规则约束
    client = LLMClient(_FakeConfig(OVERSEAS))
    result = await client.structured_with_fallback(
        [{"role": "user", "content": "x"}], _Out)
    assert result.parsed_ok is True


@pytest.mark.asyncio
async def test_custom_provider_chat(monkeypatch):
    import httpx

    captured = {}

    async def fake_post(self, url, **kwargs):
        captured["url"] = url
        captured["payload"] = kwargs["json"]
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    settings = {"provider": "custom", "model_name": "my-model",
                "api_base": "http://192.168.1.10:9999/v1", "api_key": ""}
    client = LLMClient(_FakeConfig(settings))
    result = await client.structured_with_fallback(
        [{"role": "user", "content": "x"}], _Out, data_class="habit_summary")
    assert result.parsed_ok is True  # 局域网 custom 视为 local，不拦截
    assert captured["url"] == "http://192.168.1.10:9999/v1/chat/completions"
    assert captured["payload"]["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_probe_uses_max_completion_tokens_for_reasoning(monkeypatch):
    import httpx

    captured = {}

    async def fake_post(self, url, **kwargs):
        captured.update(kwargs["json"])
        return httpx.Response(200, json={},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    ok, _ = await probe("openai", "https://api.openai.com/v1", "k", "gpt-5-mini")
    assert ok is True
    assert "max_completion_tokens" in captured
    assert "reasoning_effort" not in captured  # 探活不带思考控制
    ok, msg = await probe("custom", "", "", "m")
    assert ok is False and "base_url" in msg


def test_glm_pricing_parser_takes_highest_tier():
    md = """
| 模型名称 | 上下文 | 输入单价（元/百万 Tokens） | 输出单价（元/百万 Tokens） | 缓存命中 |
| GLM-4.7 | 输入 [0, 32K) | 2 | 8 | 0.4 |
| GLM-4.7 | 输入 [32K, 200K) | 4 | 16 | 0.8 |
| GLM-4.7-Flash | 200K | 免费 | 免费 | 免费 |
| 其他 | x | 1 | 1 | 1 |
"""
    prices = parse_glm_pricing(md)
    assert prices["glm-4.7"] == {"input": 4.0, "output": 16.0, "currency": "CNY"}
    assert prices["glm-4.7-flash"]["input"] == 0.0


def test_reference_pricing_pending_not_zero():
    reference = reference_pricing()
    assert reference["qwen:qwen-plus"]["input"] is None
    # 待核价查价返回 None（显式未知），不当 0 价
    assert lookup_price("qwen-plus", "qwen", reference) is None
    price = lookup_price("gpt-5-mini", "openai", reference)
    assert price == {"input": 0.25, "output": 2.0, "currency": "USD"}


def test_pricing_report_sources():
    class Cfg:
        def __init__(self, primary):
            self._primary = primary

        def get(self, key):
            return {}

        def llm_settings(self, which="primary"):
            return dict(self._primary) if which == "primary" else {}

    report = pricing_report(Cfg({"provider": "qwen", "model_name": "qwen-plus"}))
    assert report["models"][0]["source"] == "reference_pending"
    assert report["models"][0]["input"] is None

    report = pricing_report(Cfg({"provider": "openai", "model_name": "gpt-5-mini"}))
    assert report["models"][0]["source"] == "reference"
    assert report["models"][0]["currency"] == "USD"

    report = pricing_report(Cfg({"provider": "lmstudio", "model_name": "local-m"}))
    assert report["models"][0]["source"] == "local"
    assert report["models"][0]["input"] == 0.0

    report = pricing_report(Cfg({"provider": "custom", "model_name": "unknown-m"}))
    assert report["models"][0]["source"] == "missing"
