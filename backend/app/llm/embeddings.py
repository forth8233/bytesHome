"""embedding 适配层：独立于 LLMClient（后者只走 /chat/completions）。

后端由 LLM provider 注册表派生：注册表里 embedding_model 非空的厂商
都可作向量后端，请求体字段为标准 input。例外：
- minimax：中国区 api.minimax.cn/v1，请求体字段为 texts（数组），另有 type 方向参数（query/db）。

全链路 fail-safe：任何失败返回 ok=False + error 文本，绝不抛异常。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from app.llm.providers import PROVIDERS
from app.services.config_service import ConfigService

logger = structlog.get_logger(__name__)

def _build_embedding_providers() -> dict[str, dict[str, Any]]:
    providers: dict[str, dict[str, Any]] = {}
    for name, meta in PROVIDERS.items():
        model = meta.get("embedding_model")
        if not model:
            continue
        providers[name] = {
            "label": meta["label"],
            "default_base_url": meta["default_base_url"],
            "default_model": model,
            "request_field": "input",
            "requires_api_key": bool(meta.get("requires_api_key")),
            "supports_side": False,
            "privacy": meta.get("privacy", "online_overseas"),
            "group": meta.get("group", "custom"),
        }
    # MiniMax 向量走中国区 + 非标准 texts 字段，覆盖派生结果
    providers["minimax"] = {
        "label": "MiniMax（中国区）",
        "default_base_url": "https://api.minimax.cn/v1",
        "default_model": "embo-01",
        "request_field": "texts",  # 非标准字段，参数名是 texts 而非 input
        "requires_api_key": True,
        "supports_side": True,  # type 方向参数：query / db
        "privacy": "online_cn",
        "group": "domestic",
    }
    return providers


EMBEDDING_PROVIDERS: dict[str, dict[str, Any]] = _build_embedding_providers()

_VEC_CACHE_CAP = 2048  # 超限整体清空，防内存膨胀


def _parse_embedding_response(body: Any) -> tuple[bool, list[list[float]] | str]:
    """解析 /embeddings 响应体，兼容两种契约：
    - MiniMax 原生：{"vectors": [[...]], "base_resp": {"status_code": 0}}
      （业务错误也走 HTTP 200，靠 base_resp.status_code + status_msg 判断）；
    - OpenAI 兼容（Ollama 等）：{"data": [{"embedding": [...]}]}
    返回 (ok, vectors_list | error_message)。"""
    if not isinstance(body, dict):
        return False, "provider returned non-object body"
    base_resp = body.get("base_resp")
    if isinstance(base_resp, dict) and base_resp.get("status_code") not in (None, 0, ""):
        msg = base_resp.get("status_msg") or base_resp.get("status_code")
        return False, f"provider error: {msg}"

    raw_vectors = body.get("vectors")
    if isinstance(raw_vectors, list) and raw_vectors:
        vectors: list[list[float]] = []
        for vec in raw_vectors:
            if not isinstance(vec, list) or not vec:
                continue
            vectors.append([float(v) for v in vec])
        if vectors:
            return True, vectors
        return False, "provider returned malformed embeddings"

    data = body.get("data")
    if not isinstance(data, list) or not data:
        return False, "provider returned empty embeddings"
    vectors = []
    for item in data:
        vec = item.get("embedding") if isinstance(item, dict) else None
        if not isinstance(vec, list) or not vec:
            continue
        vectors.append([float(v) for v in vec])
    if not vectors:
        return False, "provider returned malformed embeddings"
    return True, vectors


@dataclass(slots=True)
class EmbeddingResult:
    ok: bool = False
    vectors: list[list[float]] = field(default_factory=list)
    dim: int = 0
    provider: str = ""
    model: str = ""
    error: str | None = None


class EmbedClient:
    """OpenAI 兼容 /embeddings 客户端：provider 字段分支、一次连接级重试、进程内文本缓存。

    开关关闭时零网络请求；任何失败仅记录 warning，不向上抛。
    """

    def __init__(self, config: ConfigService, max_concurrency: int = 2) -> None:
        self._config = config
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._cache: dict[str, list[float]] = {}
        self._cache_lock = asyncio.Lock()
        self._last_error: str | None = None

    def embedding_settings(self) -> dict[str, Any]:
        return self._config.embedding_settings()

    def enabled(self) -> bool:
        return bool(self.embedding_settings().get("enabled"))

    def _cache_key(self, settings: dict[str, Any], side: str, text: str) -> str:
        raw = f"{settings.get('provider')}:{settings.get('model')}:{side}:{text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def embed(
        self, texts: list[str], *, side: str = "query"
    ) -> EmbeddingResult:
        """批量向量化。side: query（搜索侧）/ db（入库侧）。"""
        settings = self.embedding_settings()
        provider = str(settings.get("provider") or "")
        model = str(settings.get("model") or "")
        result = EmbeddingResult(provider=provider, model=model)
        if not texts:
            return result
        if not settings.get("enabled"):
            result.error = "embedding is disabled"
            return result
        if provider not in EMBEDDING_PROVIDERS:
            result.error = f"unknown embedding provider: {provider}"
            return result
        if not model:
            result.error = "embedding model is not configured"
            return result

        # 进程内文本→向量缓存：命中直接返回
        cached: list[list[float]] = []
        pending: list[str] = []
        keys: list[str] = []
        async with self._cache_lock:
            for text in texts:
                key = self._cache_key(settings, side, text)
                vec = self._cache.get(key)
                if vec is not None:
                    cached.append(vec)
                else:
                    pending.append(text)
                    keys.append(key)

        if pending:
            batch = await self._embed_once(pending, settings, side)
            if not batch.ok:
                self._last_error = batch.error
                return batch
            async with self._cache_lock:
                for key, vec in zip(keys, batch.vectors, strict=True):
                    self._cache[key] = vec
                if len(self._cache) > _VEC_CACHE_CAP:
                    self._cache.clear()
            cached.extend(batch.vectors)

        result.ok = True
        result.vectors = cached
        result.dim = len(cached[0]) if cached else 0
        return result

    async def embed_one(self, text: str, *, side: str = "query") -> EmbeddingResult:
        return await self.embed([text], side=side)

    async def probe(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
    ) -> tuple[bool, str]:
        """用给定（或已保存）配置试跑一条文本，返回 (ok, message)。"""
        merged = dict(self.embedding_settings())
        if provider:
            merged["provider"] = provider
        if model:
            merged["model"] = model
        if api_base:
            merged["api_base"] = api_base
        if api_key:
            merged["api_key"] = api_key

        if merged.get("provider") not in EMBEDDING_PROVIDERS:
            return False, "unknown embedding provider"
        if not merged.get("model"):
            return False, "embedding model is not configured"
        meta = EMBEDDING_PROVIDERS[merged["provider"]]
        if meta["requires_api_key"] and not merged.get("api_key"):
            return False, "api key is required for this provider"

        result = await self._embed_once(["ping"], merged, "query")
        if not result.ok:
            return False, result.error or "embedding failed"
        if not result.vectors or len(result.vectors[0]) < 8:
            return False, "embedding returned an implausibly short vector"
        return True, f"ok, dim={result.dim} ({result.provider}/{result.model})"

    async def _embed_once(
        self, texts: list[str], settings: dict[str, Any], side: str
    ) -> EmbeddingResult:
        provider = str(settings.get("provider") or "")
        model = str(settings.get("model") or "")
        base_url = str(settings.get("api_base") or "")
        api_key = str(settings.get("api_key") or "")
        meta = EMBEDDING_PROVIDERS.get(provider)
        result = EmbeddingResult(provider=provider, model=model)
        if meta is None:
            result.error = f"unknown embedding provider: {provider}"
            return result
        base_url = base_url or meta["default_base_url"]

        payload: dict[str, Any] = {"model": model}
        field_name = meta["request_field"]  # minimax -> texts, ollama -> input
        payload[field_name] = texts
        if meta.get("supports_side") and side in ("query", "db"):
            payload["type"] = side

        headers = {
            "Authorization": f"Bearer {api_key or 'ollama'}",
            "Content-Type": "application/json",
        }
        url = f"{base_url.rstrip('/')}/embeddings"
        read_timeout = float(settings.get("timeout") or 10)

        # 连接类错误单次重试（退避 0.5s）；HTTP 4xx 不重试
        for attempt in (1, 2):
            try:
                async with self._semaphore:
                    async with httpx.AsyncClient(
                        timeout=httpx.Timeout(connect=5.0, read=read_timeout, write=5.0, pool=5.0)
                    ) as client:
                        response = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                if attempt == 1:
                    logger.warning("rag.embed_retry", provider=provider, error=str(exc))
                    await asyncio.sleep(0.5)
                    continue
                result.error = f"cannot reach provider: {exc}"
                logger.warning("rag.embed_failed", provider=provider, error=result.error)
                return result
            break

        if response.status_code >= 400:
            result.error = f"HTTP {response.status_code}: {response.text[:300]}"
            logger.warning("rag.embed_http_error", provider=provider, status=response.status_code)
            return result

        try:
            body = response.json()
        except ValueError:
            result.error = "provider returned non-json body"
            return result

        parsed = _parse_embedding_response(body)
        if not parsed[0]:
            result.error = parsed[1] if isinstance(parsed[1], str) else "provider returned empty embeddings"
            return result
        vectors: list[list[float]] = parsed[1]

        result.ok = True
        result.vectors = vectors
        result.dim = len(vectors[0])
        return result

    def last_error(self) -> str | None:
        return self._last_error