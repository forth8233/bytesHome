from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import AdminUser, ConfigDep, HADep
from app.ha.adapter import HAAdapter
from app.llm.embeddings import EMBEDDING_PROVIDERS, EmbedClient
from app.llm.providers import PROVIDERS, get_provider, probe, resolve_privacy
from app.safety.whitelist import WhitelistRules
from app.services.config_service import (
    DEFAULT_EMBEDDING,
    DEFAULT_GLOBAL,
    DEFAULT_LLM,
    DEFAULT_RAG_AUTO_ACCUMULATION,
    validate_global,
)

router = APIRouter(prefix="/api/config", tags=["config"])


class HAConfigIn(BaseModel):
    base_url: str = Field(min_length=8, max_length=255)
    token: str | None = None
    test: bool = True


class WhitelistIn(BaseModel):
    entities: dict[str, list[str]] = Field(default_factory=dict)
    services: dict[str, list[str]] = Field(default_factory=dict)
    param_rules: dict[str, dict[str, list[float]]] = Field(default_factory=dict)


class LLMConfigIn(BaseModel):
    provider: str
    model_name: str = ""
    api_base: str | None = None
    api_key: str | None = None
    temperature: float = 0.1
    timeout: int = 60
    max_tokens: int = 1024
    fallback_provider: str | None = None
    fallback_model: str | None = None
    fallback_api_base: str | None = None
    fallback_api_key: str | None = None
    # D5：在线模型默认关闭；配置在线 provider 须显式传 True 表示知情开启
    online_model_enabled: bool = False
    # 隐私硬规则放行：习惯摘要类调用允许走 online_overseas provider（默认禁止）
    allow_overseas_habit_summary: bool = False


class LLMTestIn(BaseModel):
    which: str = "primary"
    provider: str | None = None
    model_name: str | None = None
    api_base: str | None = None
    api_key: str | None = None


class EmbeddingIn(BaseModel):
    enabled: bool = False
    provider: str = "minimax"
    model: str = ""
    api_base: str | None = None
    api_key: str | None = None
    top_k: int = 3
    min_score: float = 0.35
    timeout: int = 10
    shared: bool | None = None  # 显式共用标记：True → 存空，读取期完全跟随主 LLM


class EmbeddingTestIn(BaseModel):
    provider: str | None = None
    model: str | None = None
    api_base: str | None = None
    api_key: str | None = None


class RagAutoAccumulationIn(BaseModel):
    enabled: bool = False
    daily_time: str = "20:00"
    chat_min_confidence: float = 0.85
    feedback_accumulate_threshold: int = 3
    proposal_cap: int = 10
    expire_hours: int = 24
    confirm_member_id: str | int | None = ""


def _mask_embedding(config: dict[str, Any]) -> dict[str, Any]:
    masked = dict(config)
    masked["api_key"] = "***" if config.get("api_key") else ""
    return masked


def _mask_llm(config: dict[str, Any]) -> dict[str, Any]:
    masked = dict(config)
    masked["api_key"] = "***" if config.get("api_key") else ""
    return masked


@router.get("/ha")
async def get_ha_config(_: AdminUser, config: ConfigDep, ha: HADep) -> dict[str, Any]:
    base_url, token = config.ha_settings()
    return {
        "base_url": base_url,
        "token_set": bool(token),
        "connected": ha.connected,
        "last_error": ha.last_error,
        "last_snapshot_at": ha.last_snapshot_at,
        "cached_entities": len(ha.cache),
    }


@router.post("/ha")
async def update_ha_config(
    payload: HAConfigIn, _: AdminUser, config: ConfigDep, ha: HADep
) -> dict[str, Any]:
    base_url = payload.base_url.rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "base_url must be http(s)")
    await config.set("ha.base_url", base_url)
    if payload.token:
        await config.set("ha.token", payload.token, encrypted=True)

    result: dict[str, Any] | None = None
    if payload.test:
        _, token = config.ha_settings()
        ok, message = await HAAdapter.test_connection(base_url, token)
        result = {"ok": ok, "message": message}

    await ha.stop()
    await ha.start()
    return {"saved": True, "test": result}


@router.get("/whitelist")
async def get_whitelist(_: AdminUser, config: ConfigDep) -> Any:
    return config.get("whitelist")


@router.post("/whitelist")
async def update_whitelist(
    payload: WhitelistIn, _: AdminUser, config: ConfigDep, ha: HADep
) -> Any:
    data = payload.model_dump()
    WhitelistRules.from_dict(data)  # validate shape early
    await config.set("whitelist", data)
    allowed = await ha.resync() if ha.rest is not None else 0
    return {"saved": True, "visible_entities": allowed}


@router.get("/global")
async def get_global_config(_: AdminUser, config: ConfigDep) -> dict[str, Any]:
    return config.global_settings()


@router.post("/global")
async def update_global_config(
    payload: dict[str, Any], _: AdminUser, config: ConfigDep
) -> dict[str, Any]:
    unknown = set(payload) - set(DEFAULT_GLOBAL)
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"unknown settings: {sorted(unknown)}"
        )
    household = payload.get("household")
    if isinstance(household, dict) and (
            household.get("multi_tenant")
            or household.get("mode") not in (None, "single")):
        # D4：本期单户，不做多租户
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "本期单户部署，不支持多租户（D4）")
    errors = validate_global(payload)
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "; ".join(errors[:5]))
    from app.services.config_service import deep_merge

    current = deep_merge(config.global_settings(), payload)
    try:
        await config.set("global", current)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            str(exc)) from exc
    return config.global_settings()


@router.get("/llm")
async def get_llm_config(_: AdminUser, config: ConfigDep) -> dict[str, Any]:
    fallback = config.get("llm.fallback")
    global_cfg = config.global_settings()
    return {
        "primary": _mask_llm(config.llm_settings("primary")),
        "fallback": _mask_llm(fallback) if isinstance(fallback, dict) else None,
        "allow_overseas_habit_summary": bool(
            (global_cfg.get("llm_privacy") or {}).get(
                "allow_overseas_habit_summary")),
    }


@router.get("/llm/providers")
async def list_providers(_: AdminUser) -> dict[str, Any]:
    return {"providers": PROVIDERS, "defaults": DEFAULT_LLM}


@router.post("/llm")
async def update_llm_config(payload: LLMConfigIn, _: AdminUser, config: ConfigDep) -> dict[str, Any]:
    try:
        get_provider(payload.provider)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if payload.fallback_provider:
        try:
            get_provider(payload.fallback_provider)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    providers = [payload.provider]
    if payload.fallback_provider:
        providers.append(payload.fallback_provider)
    bases = {payload.provider: payload.api_base or "",
             payload.fallback_provider: payload.fallback_api_base or ""}
    online = [name for name in providers
              if resolve_privacy(name, bases.get(name) or "") != "local"]
    if online and not payload.online_model_enabled:
        # D5：在线模型默认关闭，开启须显式配置并知情（数据出内网）
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "在线模型默认关闭（D5）；开启须显式传 online_model_enabled=true，"
            "并知悉设备状态摘要等数据将发送至在线服务")
    current = config.llm_settings("primary")
    api_key = payload.api_key
    if api_key in (None, "", "***"):
        api_key = current.get("api_key", "")

    primary = {
        "provider": payload.provider,
        "model_name": payload.model_name,
        "api_base": payload.api_base
        or (current.get("api_base") if current.get("provider") == payload.provider else "")
        or get_provider(payload.provider).get("default_base_url")
        or "http://localhost:11434/v1",
        "api_key": api_key,
        "temperature": payload.temperature,
        "timeout": payload.timeout,
        "max_tokens": payload.max_tokens,
    }
    await config.set("llm.primary", primary, encrypted=True)

    fallback = None
    if payload.fallback_provider:
        same_provider = payload.fallback_provider == payload.provider
        fallback_meta = get_provider(payload.fallback_provider)
        fallback_key = payload.fallback_api_key
        if fallback_key in (None, "", "***"):
            fallback_key = api_key if same_provider else ""
        fallback = {
            "provider": payload.fallback_provider,
            "model_name": payload.fallback_model or "",
            "api_base": payload.fallback_api_base
            or (primary["api_base"] if same_provider else fallback_meta["default_base_url"]),
            "api_key": fallback_key,
            "temperature": payload.temperature,
            "timeout": payload.timeout,
            "max_tokens": payload.max_tokens,
        }
    await config.set("llm.fallback", fallback, encrypted=True)
    settings = config.global_settings()
    settings["llm_online"] = {"enabled": bool(online),
                              "acknowledged": bool(online)}
    settings["llm_privacy"] = {
        "allow_overseas_habit_summary": bool(
            payload.allow_overseas_habit_summary)}
    await config.set("global", settings)

    return {"saved": True, "primary": _mask_llm(primary),
            "fallback": _mask_llm(fallback) if fallback else None,
            "online_model_enabled": bool(online)}


@router.post("/llm/test")
async def test_llm(payload: LLMTestIn, _: AdminUser, config: ConfigDep) -> dict[str, Any]:
    if payload.which not in ("primary", "fallback"):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "which must be primary or fallback"
        )
    current = config.llm_settings(payload.which)
    provider = payload.provider or current.get("provider")
    if not provider:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"llm.{payload.which} is not configured"
        )
    try:
        meta = get_provider(provider)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    api_key = payload.api_key
    if api_key in (None, "", "***"):
        api_key = current.get("api_key", "")
    ok, message = await probe(
        provider=provider,
        base_url=payload.api_base or current.get("api_base") or meta["default_base_url"],
        api_key=api_key or "",
        model=payload.model_name or current.get("model_name") or "",
    )
    return {"ok": ok, "message": message}


@router.get("/embedding")
async def get_embedding_config(_: AdminUser, config: ConfigDep) -> dict[str, Any]:
    settings = config.embedding_settings()
    return {
        "settings": _mask_embedding(settings),
        "shared": bool(settings.get("shared")),
        "providers": {
            name: {"label": meta["label"],
                   "default_base_url": meta["default_base_url"],
                   "default_model": meta.get("default_model", ""),
                   "privacy": meta.get("privacy", "online_overseas"),
                   "group": meta.get("group", "custom")}
            for name, meta in EMBEDDING_PROVIDERS.items()
        },
        "defaults": _mask_embedding(DEFAULT_EMBEDDING),
    }


@router.post("/embedding")
async def update_embedding_config(
    payload: EmbeddingIn, _: AdminUser, config: ConfigDep
) -> dict[str, Any]:
    if payload.provider not in EMBEDDING_PROVIDERS and not payload.shared:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"unknown embedding provider: {payload.provider}",
        )
    current = config.embedding_settings()
    api_key = payload.api_key
    if api_key == "***":
        # "***" = 前端看到被掩码的值原样回传。区分：
        # - 非 minimax（如 ollama）：本就不存 key → 空；
        # - 正共用主 LLM：继承的 key 绝不能落盘成显式配置（否则切断共用）→ 空，保持继承；
        # - 其余（独立显式配置）：保持既有 key。
        shared_now = bool(current.get("shared"))
        same_provider = current.get("provider") == payload.provider
        api_key = current.get("api_key", "") if (
            same_provider and not shared_now) else ""

    # 显式共用（shared=True，来自「共用 LLM」形态的保存）：
    # 服务商/模型/地址/密钥全部存空，读取期由 embedding_settings() 从主 LLM 继承，
    # 实现「只配 LLM 就行」。无 shared 标记的旧前端/旧行为按原逻辑处理（保持兼容）。
    if payload.shared:
        provider = ""
        model = ""
    else:
        provider = payload.provider
        model = (
            payload.model
            or str(current.get("model") or "")
            or EMBEDDING_PROVIDERS.get(payload.provider, {}).get("default_model", "")
        )

    merged = {
        "enabled": bool(payload.enabled),
        "provider": provider,
        "model": model,
        # 空 base/key 存空而非沿用旧值：读取期由 embedding_settings() 按"同 provider"回退主 LLM，
        # 用户只配 LLM 即可共用；显式填值则被持久化为专用配置。
        # 显式共用（shared=True）时地址/密钥一律存空，DB 不留显式残留，读取期完全跟随主 LLM。
        "api_base": "" if payload.shared else (payload.api_base or "").strip(),
        "api_key": "" if payload.shared else api_key,
        "top_k": min(max(int(payload.top_k), 1), 10),
        "min_score": min(max(float(payload.min_score), 0.0), 1.0),
        "timeout": min(max(int(payload.timeout), 1), 60),
    }
    await config.set("llm.embedding", merged, encrypted=True)
    return {"saved": True, "shared": bool(config.embedding_settings().get("shared")), "settings": _mask_embedding(merged)}


@router.post("/embedding/test")
async def test_embedding(
    payload: EmbeddingTestIn, _: AdminUser, config: ConfigDep
) -> dict[str, Any]:
    current = config.embedding_settings()
    client = EmbedClient(config)
    ok, message = await client.probe(
        provider=payload.provider or current.get("provider"),
        model=payload.model or current.get("model") or "",
        api_base=payload.api_base or current.get("api_base") or "",
        api_key=payload.api_key or current.get("api_key") or "",
    )
    return {"ok": ok, "message": message}


@router.get("/rag-auto-accumulation")
async def get_rag_accumulation_config(_: AdminUser, config: ConfigDep) -> dict[str, Any]:
    settings = config.rag_accumulation_settings()
    confirm_member_id = str(settings.get("confirm_member_id") or "")
    return {
        "settings": settings | {"confirm_member_id": confirm_member_id},
        "defaults": dict(DEFAULT_RAG_AUTO_ACCUMULATION),
    }


@router.post("/rag-auto-accumulation")
async def update_rag_accumulation_config(
    payload: RagAutoAccumulationIn, _: AdminUser, config: ConfigDep
) -> dict[str, Any]:
    try:
        hh, mm = str(payload.daily_time).strip().split(":")
        hour, minute = int(hh), int(mm)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except (ValueError, AttributeError) as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "daily_time must be HH:MM"
        ) from exc

    confirm_member_id = payload.confirm_member_id
    if confirm_member_id is None:
        confirm_member_id = ""
    try:
        confirm_id = int(confirm_member_id) if str(confirm_member_id) else ""
    except (ValueError, TypeError):
        confirm_id = ""

    merged = {
        "enabled": bool(payload.enabled),
        "daily_time": f"{hour:02d}:{minute:02d}",
        "chat_min_confidence": min(max(float(payload.chat_min_confidence), 0.0), 1.0),
        "feedback_accumulate_threshold": max(int(payload.feedback_accumulate_threshold), 1),
        "proposal_cap": min(max(int(payload.proposal_cap), 1), 50),
        "expire_hours": min(max(int(payload.expire_hours), 1), 168),
        "confirm_member_id": confirm_id,
    }
    await config.set("rag.auto_accumulation", merged)
    return {"saved": True, "settings": merged}
