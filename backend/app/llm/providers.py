"""LLM provider 注册表：国内外主流厂商 + 聚合供应商 + 本地 + 自定义。

全部走 OpenAI 兼容协议（POST {base_url}/chat/completions）。
能力标记按各家公开文档填写；无真实 key 实测的厂商在 notes 标注「未实测」，
取值一律保守（宁可降级 JSON 层级，不冒充支持）。

privacy 三档：
- local：数据不出家（本地进程/局域网）；
- online_cn：国内运营的在线服务，数据不出境；
- online_overseas：国外运营或目的地不明，数据出境。
custom 与 MiniMax 的实际档位由 base_url 决定（见 resolve_privacy）。
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlparse

import httpx

# 能力标记字段（每家必填，注册表完整性测试逐项校验）：
#   label / group / default_base_url / requires_api_key / privacy
#   models: 模型预设列表（可手填任意模型名，预设只是下拉候选）
#   embedding_model: 默认向量模型，None = 该厂商无向量服务/未确认
#   supports_json_schema / supports_json_object / json_object_needs_prompt_hint
#   ignores_temperature / temperature_range: [min, max] 或 None（不钳制）
#   max_tokens_param: "max_tokens" | "max_completion_tokens"
#   thinking_control: 关思考/最低档要合并进请求体的参数 dict，None = 无此开关
#   reasoning_content_field: 思维链回传字段名，None = 不回传
#   cache_usage_fields: usage 里缓存命中 token 的字段路径候选（点分）
#   model_overrides: [{"contains": 子串, "overrides": {...}}]，按模型名修正能力
#   reference_pricing: {模型: {input, output, currency}} 元或美元/百万 tokens；
#       input/output 为 None 表示「参考价待核」，不编造数字
#   notes: 特殊形态与未实测标注

_CACHE_FIELDS_STD = ["prompt_tokens_details.cached_tokens", "prompt_cache_hit_tokens"]

PROVIDERS: dict[str, dict[str, Any]] = {
    # ---------------- 国内直连 ----------------
    "deepseek": {
        "label": "DeepSeek（国内）",
        "group": "domestic",
        "default_base_url": "https://api.deepseek.com/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["deepseek-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": True,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": ["prompt_cache_hit_tokens"],
        "model_overrides": [
            {"contains": "deepseek-flash",
             "overrides": {"thinking_control": {"thinking": {"type": "disabled"}}}},
            {"contains": "deepseek-v4",
             "overrides": {"thinking_control": {"thinking": {"type": "disabled"}}}},
        ],
        "reference_pricing": {},
        "notes": "response_format=json_schema 实测返回 400 unavailable；json_object 需 prompt 含 json 字样；"
                 "V4/Flash 的 thinking 关闭参数按公开文档，未实测；定价走官方定价页自动抓取",
    },
    "minimax": {
        "label": "MiniMax（国内/国际双区）",
        "group": "domestic",
        "default_base_url": "https://api.minimax.io/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "base_url_options": {
            "international": "https://api.minimax.io/v1",
            "china": "https://api.minimax.cn/v1",
        },
        "models": ["MiniMax-M2", "MiniMax-M1", "abab6.5s-chat"],
        "embedding_model": "embo-01",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": True,
        "temperature_range": None,
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {},
        "notes": "privacy 随 base_url：api.minimax.cn 为 online_cn，api.minimax.io 为 online_overseas；"
                 "定价走官方定价页自动抓取",
    },
    "qwen": {
        "label": "通义千问 Qwen（阿里云百炼）",
        "group": "domestic",
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["qwen-max", "qwen-plus", "qwen-flash", "qwen3-32b"],
        "embedding_model": "text-embedding-v4",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"enable_thinking": False},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "qwen-max": {"input": None, "output": None, "currency": "CNY"},
            "qwen-plus": {"input": None, "output": None, "currency": "CNY"},
            "qwen-flash": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；enable_thinking 为百炼兼容模式的思考开关，非思考模型传此参数按文档忽略；参考价待核",
    },
    "kimi": {
        "label": "Kimi（Moonshot）",
        "group": "domestic",
        "default_base_url": "https://api.moonshot.cn/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["kimi-k3", "kimi-k2-turbo-preview", "moonshot-v1-32k", "moonshot-v1-8k"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 1.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"thinking": {"type": "disabled"}},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "kimi-k3": {"input": None, "output": None, "currency": "CNY"},
            "moonshot-v1-32k": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；K2 系列 2026 年底下线（官方迁移公告），新用户用 K3；"
                 "thinking 关闭参数按公开文档，旧模型若 400 请改用 fallback 或手填模型；参考价待核",
    },
    "glm": {
        "label": "智谱 GLM",
        "group": "domestic",
        "default_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["glm-4.7", "glm-5.1", "glm-4.7-flash", "glm-4-flash"],
        "embedding_model": "embedding-3",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 1.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"thinking": {"type": "disabled"}},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {},
        "notes": "未实测；定价走官方 Markdown 定价页自动抓取（分档价取最高档，保守口径）",
    },
    "doubao": {
        "label": "豆包（火山方舟）",
        "group": "domestic",
        "default_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["doubao-seed-1-6-250615", "doubao-1-5-pro-32k-250115", "doubao-1-5-lite-32k-250115"],
        "embedding_model": "doubao-embedding-text-240715",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"thinking": {"type": "disabled"}},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "doubao-seed-1-6-250615": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；火山方舟也可用接入点 ID（ep-xxx）作模型名手填；参考价待核",
    },
    "hunyuan": {
        "label": "腾讯混元",
        "group": "domestic",
        "default_base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["hunyuan-turbos-latest", "hunyuan-large", "hunyuan-standard"],
        "embedding_model": "hunyuan-embedding",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "hunyuan-turbos-latest": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；json_object 按兼容层文档保守开启，失败自动降级重试；参考价待核",
    },
    "ernie": {
        "label": "文心一言（百度千帆）",
        "group": "domestic",
        "default_base_url": "https://qianfan.baidubce.com/v2",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["ernie-4.5-turbo-128k", "ernie-4.5-8k", "ernie-x1-turbo-32k"],
        "embedding_model": "embedding-v1",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "ernie-4.5-turbo-128k": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；千帆 v2 用 Bearer API Key 鉴权（旧 AK/SK 换 token 方式不用）；参考价待核",
    },
    "stepfun": {
        "label": "阶跃星辰 StepFun",
        "group": "domestic",
        "default_base_url": "https://api.stepfun.com/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["step-3", "step-2-16k", "step-1-8k"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 1.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "step-3": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；参考价待核",
    },
    # ---------------- 国外直连 ----------------
    "openai": {
        "label": "OpenAI（国外）",
        "group": "overseas",
        "default_base_url": "https://api.openai.com/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["gpt-5.1", "gpt-5-mini", "gpt-5-nano", "gpt-4.1", "gpt-4.1-mini"],
        "embedding_model": "text-embedding-3-small",
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": None,
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [
            {"contains": "gpt-5",
             "overrides": {"max_tokens_param": "max_completion_tokens",
                           "ignores_temperature": True,
                           "thinking_control": {"reasoning_effort": "minimal"}}},
            {"contains": "o3",
             "overrides": {"max_tokens_param": "max_completion_tokens",
                           "ignores_temperature": True,
                           "thinking_control": {"reasoning_effort": "low"}}},
            {"contains": "o4",
             "overrides": {"max_tokens_param": "max_completion_tokens",
                           "ignores_temperature": True,
                           "thinking_control": {"reasoning_effort": "low"}}},
        ],
        "reference_pricing": {
            "gpt-5-mini": {"input": 0.25, "output": 2.0, "currency": "USD"},
            "gpt-5-nano": {"input": 0.05, "output": 0.4, "currency": "USD"},
            "gpt-4.1": {"input": 2.0, "output": 8.0, "currency": "USD"},
            "gpt-4.1-mini": {"input": 0.4, "output": 1.6, "currency": "USD"},
        },
        "notes": "未实测；推理模型（gpt-5/o 系列）只认 max_completion_tokens 且忽略 temperature；"
                 "参考价为美元/百万 tokens（核对日期 2027-01-01），成本账按人民币口径时标未计价",
    },
    "gemini": {
        "label": "Google Gemini（国外）",
        "group": "overseas",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash-preview"],
        "embedding_model": "gemini-embedding-001",
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"reasoning_effort": "low"},
        "reasoning_content_field": None,
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "gemini-2.5-flash": {"input": 0.3, "output": 2.5, "currency": "USD"},
            "gemini-2.5-pro": {"input": 1.25, "output": 10.0, "currency": "USD"},
        },
        "notes": "未实测；走 OpenAI 兼容层，reasoning_effort 映射思考预算；参考价美元/百万 tokens（核对日期 2027-01-01）",
    },
    "anthropic": {
        "label": "Anthropic Claude（国外，兼容层 beta）",
        "group": "overseas",
        "default_base_url": "https://api.anthropic.com/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-5"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": False,
        "json_object_needs_prompt_hint": True,
        "ignores_temperature": False,
        "temperature_range": [0.0, 1.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": None,
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "claude-sonnet-4-5": {"input": 3.0, "output": 15.0, "currency": "USD"},
            "claude-haiku-4-5": {"input": 1.0, "output": 5.0, "currency": "USD"},
        },
        "notes": "未实测；走 OpenAI 兼容层（beta），response_format 支持不完整，保守关闭走 prompt 约束 JSON；"
                 "原生 Messages API 适配器为后续期；参考价美元/百万 tokens（核对日期 2027-01-01）",
    },
    "xai": {
        "label": "xAI Grok（国外）",
        "group": "overseas",
        "default_base_url": "https://api.x.ai/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["grok-4", "grok-4-fast", "grok-3-mini"],
        "embedding_model": None,
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [
            {"contains": "grok-3-mini",
             "overrides": {"thinking_control": {"reasoning_effort": "low"}}},
        ],
        "reference_pricing": {
            "grok-4": {"input": 3.0, "output": 15.0, "currency": "USD"},
            "grok-3-mini": {"input": 0.3, "output": 0.5, "currency": "USD"},
        },
        "notes": "未实测；grok-4 思考不可关；参考价美元/百万 tokens（核对日期 2027-01-01）",
    },
    "mistral": {
        "label": "Mistral（国外）",
        "group": "overseas",
        "default_base_url": "https://api.mistral.ai/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["mistral-large-latest", "mistral-medium-latest", "mistral-small-latest"],
        "embedding_model": "mistral-embed",
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 1.5],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": None,
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "mistral-large-latest": {"input": 2.0, "output": 6.0, "currency": "USD"},
            "mistral-small-latest": {"input": 0.1, "output": 0.3, "currency": "USD"},
        },
        "notes": "未实测；参考价美元/百万 tokens（核对日期 2027-01-01）",
    },
    # ---------------- 聚合 / 供应商 ----------------
    "siliconflow": {
        "label": "硅基流动 SiliconFlow（聚合）",
        "group": "aggregator",
        "default_base_url": "https://api.siliconflow.cn/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen3-32B", "THUDM/GLM-4-9B-0414"],
        "embedding_model": "BAAI/bge-m3",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"enable_thinking": False},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "deepseek-ai/DeepSeek-V3": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；聚合器多一层数据经手；enable_thinking 对 Qwen3 系有效、其余模型按文档忽略；参考价待核",
    },
    "openrouter": {
        "label": "OpenRouter（聚合，国外）",
        "group": "aggregator",
        "default_base_url": "https://openrouter.ai/api/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["openai/gpt-5-mini", "anthropic/claude-sonnet-4.5",
                   "google/gemini-2.5-flash", "deepseek/deepseek-chat"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"reasoning": {"enabled": False}},
        "reasoning_content_field": "reasoning",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "openai/gpt-5-mini": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；聚合器多一层数据经手，json_schema 支持随上游模型而异故保守关闭；参考价待核",
    },
    "opencode_zen": {
        "label": "OpenCode Zen（聚合，国外）",
        "group": "aggregator",
        "default_base_url": "https://opencode.ai/zen/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["deepseek-v4-flash", "deepseek-v4-pro", "glm-5.1", "kimi-k3"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "deepseek-v4-flash": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；Zen/Go 模型池按公开文档预设，实际可用模型以账号订阅为准；参考价待核",
    },
    "ai302": {
        "label": "302.AI（聚合）",
        "group": "aggregator",
        "default_base_url": "https://api.302.ai/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["gpt-5-mini", "claude-sonnet-4-5", "gemini-2.5-flash", "deepseek-chat"],
        "embedding_model": "text-embedding-3-small",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "gpt-5-mini": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；国内运营的聚合平台，上游含国外模型，数据经手方以平台条款为准；参考价待核",
    },
    "gitee_ai": {
        "label": "Gitee AI（聚合）",
        "group": "aggregator",
        "default_base_url": "https://ai.gitee.com/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["Qwen3-32B", "DeepSeek-V3", "GLM-4-9B-0414"],
        "embedding_model": "bge-m3",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"enable_thinking": False},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "Qwen3-32B": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；参考价待核",
    },
    "modelscope": {
        "label": "ModelScope 魔搭（聚合）",
        "group": "aggregator",
        "default_base_url": "https://api-inference.modelscope.cn/v1",
        "requires_api_key": True,
        "privacy": "online_cn",
        "models": ["Qwen/Qwen3-32B", "deepseek-ai/DeepSeek-V3", "ZhipuAI/GLM-4-9B-0414"],
        "embedding_model": "Qwen/Qwen3-Embedding-8B",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"enable_thinking": False},
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "Qwen/Qwen3-32B": {"input": None, "output": None, "currency": "CNY"},
        },
        "notes": "未实测；参考价待核",
    },
    "novita": {
        "label": "Novita AI（聚合，国外）",
        "group": "aggregator",
        "default_base_url": "https://api.novita.ai/v3/openai",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["deepseek/deepseek-v3-0324", "qwen/qwen3-32b", "meta-llama/llama-3.3-70b-instruct"],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "deepseek/deepseek-v3-0324": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；运营主体在境外，按 online_overseas 标注；参考价待核",
    },
    "fireworks": {
        "label": "Fireworks AI（聚合，国外）",
        "group": "aggregator",
        "default_base_url": "https://api.fireworks.ai/inference/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["accounts/fireworks/models/deepseek-v3p1",
                   "accounts/fireworks/models/qwen3-235b-a22b-instruct-2507",
                   "accounts/fireworks/models/llama-v3p3-70b-instruct"],
        "embedding_model": "nomic-ai/nomic-embed-text-v1.5",
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "accounts/fireworks/models/deepseek-v3p1": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；参考价待核",
    },
    "deepinfra": {
        "label": "DeepInfra（聚合，国外）",
        "group": "aggregator",
        "default_base_url": "https://api.deepinfra.com/v1/openai",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen3-32B", "meta-llama/Llama-3.3-70B-Instruct"],
        "embedding_model": "BAAI/bge-m3",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "deepseek-ai/DeepSeek-V3": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；参考价待核",
    },
    "cerebras": {
        "label": "Cerebras（推理云，国外）",
        "group": "aggregator",
        "default_base_url": "https://api.cerebras.ai/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["gpt-oss-120b", "qwen-3-32b", "llama-3.3-70b"],
        "embedding_model": None,
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": {"reasoning_effort": "low"},
        "reasoning_content_field": None,
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "gpt-oss-120b": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；推理速度快，适合时延敏感的慢路径；参考价待核",
    },
    "nvidia_nim": {
        "label": "NVIDIA NIM（聚合，国外）",
        "group": "aggregator",
        "default_base_url": "https://integrate.api.nvidia.com/v1",
        "requires_api_key": True,
        "privacy": "online_overseas",
        "models": ["deepseek-ai/deepseek-r1", "meta/llama-3.3-70b-instruct", "qwen/qwen3-32b"],
        "embedding_model": "nvidia/nv-embedqa-e5-v5",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {
            "deepseek-ai/deepseek-r1": {"input": None, "output": None, "currency": "USD"},
        },
        "notes": "未实测；参考价待核",
    },
    # ---------------- 本地 ----------------
    "ollama": {
        "label": "Ollama（本地）",
        "group": "local",
        "default_base_url": "http://localhost:11434/v1",
        "requires_api_key": False,
        "privacy": "local",
        "models": ["qwen3", "llama3.1", "deepseek-r1"],
        "embedding_model": "nomic-embed-text",
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": [],
        "model_overrides": [],
        "reference_pricing": {},
        "notes": "本地模型成本记 0",
    },
    "lmstudio": {
        "label": "LM Studio（本地）",
        "group": "local",
        "default_base_url": "http://localhost:1234/v1",
        "requires_api_key": False,
        "privacy": "local",
        "models": [],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": [],
        "model_overrides": [],
        "reference_pricing": {},
        "notes": "未实测；模型名填 LM Studio 里已加载的模型标识",
    },
    "vllm": {
        "label": "vLLM（本地/自托管）",
        "group": "local",
        "default_base_url": "http://localhost:8000/v1",
        "requires_api_key": False,
        "privacy": "local",
        "models": [],
        "embedding_model": None,
        "supports_json_schema": True,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": False,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": [],
        "model_overrides": [],
        "reference_pricing": {},
        "notes": "未实测；json_schema 需 vLLM 启用 guided decoding，模型名填 served-model-name",
    },
    # ---------------- 自定义 ----------------
    "custom": {
        "label": "自定义（自填地址）",
        "group": "custom",
        "default_base_url": "",
        "requires_api_key": False,
        "privacy": "online_overseas",
        "models": [],
        "embedding_model": None,
        "supports_json_schema": False,
        "supports_json_object": True,
        "json_object_needs_prompt_hint": True,
        "ignores_temperature": False,
        "temperature_range": [0.0, 2.0],
        "max_tokens_param": "max_tokens",
        "thinking_control": None,
        "reasoning_content_field": "reasoning_content",
        "cache_usage_fields": _CACHE_FIELDS_STD,
        "model_overrides": [],
        "reference_pricing": {},
        "notes": "自填 base_url/key/model 的 OpenAI 兼容端点；privacy 按地址判定："
                 "本机/局域网为 local，其余按 online_overseas 保守处理",
    },
}

GROUPS = ("domestic", "overseas", "aggregator", "local", "custom")
PRIVACY_TIERS = ("local", "online_cn", "online_overseas")


def get_provider(name: str) -> dict[str, Any]:
    try:
        return PROVIDERS[name]
    except KeyError as exc:
        raise ValueError(f"unknown provider: {name}") from exc


def resolve_capabilities(provider: str, model: str = "") -> dict[str, Any]:
    """注册表能力 + 按模型名命中的 overrides，返回浅拷贝。"""
    meta = dict(get_provider(provider))
    model_lower = str(model or "").lower()
    for rule in meta.get("model_overrides") or []:
        if str(rule.get("contains") or "").lower() in model_lower:
            meta.update(rule.get("overrides") or {})
    return meta


def _is_local_host(host: str) -> bool:
    host = (host or "").strip().lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".lan"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def resolve_privacy(provider: str, base_url: str = "") -> str:
    """实际隐私档位：custom/MiniMax 随 base_url，其余取注册表。

    本机/局域网地址一律 local（自托管端点数据不出家）；
    custom 的公网地址目的地不明，保守按 online_overseas。
    """
    meta = PROVIDERS.get(provider) or {}
    url = str(base_url or meta.get("default_base_url") or "")
    host = (urlparse(url).hostname or "").lower()
    if host and _is_local_host(host):
        return "local"
    if provider == "minimax" and host.endswith(".minimax.cn"):
        return "online_cn"
    if provider == "custom":
        return "online_overseas" if host else "local"
    return str(meta.get("privacy") or "online_overseas")


def clamp_temperature(meta: dict[str, Any], temperature: float) -> float:
    bounds = meta.get("temperature_range")
    if not bounds or len(bounds) != 2:
        return float(temperature)
    low, high = float(bounds[0]), float(bounds[1])
    return min(max(float(temperature), low), high)


def build_chat_payload(
    provider: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 1024,
    temperature: float | None = None,
    json_schema: dict[str, Any] | None = None,
    schema_name: str = "result",
    ensure_json_hint: Any = None,
) -> tuple[dict[str, Any], int]:
    """按能力标记组装请求体，返回 (payload, json_tier)。

    tier 1=json_schema，2=json_object，3=仅 prompt 约束。
    ensure_json_hint: callable(messages)->messages，由 client 注入。
    """
    meta = resolve_capabilities(provider, model)
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "n": 1,
        str(meta.get("max_tokens_param") or "max_tokens"): int(max_tokens),
    }
    if temperature is not None and not meta.get("ignores_temperature"):
        payload["temperature"] = clamp_temperature(meta, temperature)
    thinking = meta.get("thinking_control")
    if isinstance(thinking, dict) and thinking:
        payload.update(thinking)

    tier = 3
    if json_schema is not None and meta.get("supports_json_schema"):
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "schema": json_schema, "strict": False},
        }
        tier = 1
    elif meta.get("supports_json_object"):
        payload["response_format"] = {"type": "json_object"}
        if meta.get("json_object_needs_prompt_hint") and ensure_json_hint:
            payload["messages"] = ensure_json_hint(payload["messages"])
        tier = 2
    elif json_schema is not None and ensure_json_hint:
        payload["messages"] = ensure_json_hint(payload["messages"])
    return payload, tier


def extract_reasoning(provider: str, model: str, message: dict[str, Any]) -> str | None:
    meta = resolve_capabilities(provider, model)
    field_name = meta.get("reasoning_content_field")
    candidates = [field_name, "reasoning_content", "reasoning"]
    for name in candidates:
        if name and message.get(name):
            return str(message[name])
    return None


def extract_cache_tokens(provider: str, model: str, usage: dict[str, Any]) -> int:
    meta = resolve_capabilities(provider, model)
    for path in meta.get("cache_usage_fields") or []:
        node: Any = usage
        for part in str(path).split("."):
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(part)
        if isinstance(node, (int, float)) and node:
            return int(node)
    return 0


async def probe(
    provider: str, base_url: str, api_key: str, model: str, timeout: float = 20.0
) -> tuple[bool, str]:
    meta = get_provider(provider)
    if not model:
        return False, "model name is required"
    if meta["requires_api_key"] and not api_key:
        return False, "api key is required for this provider"
    url_base = (base_url or meta.get("default_base_url") or "").rstrip("/")
    if not url_base:
        return False, "base_url is required for this provider"
    url = f"{url_base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key or 'local'}",
        "Content-Type": "application/json",
    }
    payload, _tier = build_chat_payload(
        provider, model, [{"role": "user", "content": "ping"}],
        max_tokens=16, temperature=0,
    )
    # 探活不带思考控制参数，避免个别厂商对未知参数整单 400 误判为不通；
    # 正式调用的参数形态由注册表能力标记驱动并有单测覆盖。
    for key in list(payload):
        if key not in ("model", "messages", "n", "temperature",
                       "max_tokens", "max_completion_tokens"):
            payload.pop(key, None)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return False, f"cannot reach provider: {exc}"
    if response.status_code >= 400:
        return False, f"HTTP {response.status_code}: {response.text[:200]}"
    return True, "ok"
