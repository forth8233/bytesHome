from fastapi import APIRouter, HTTPException, status
from sqlalchemy import text

from typing import Any

from fastapi import Request

from app.api.deps import AdminUser, ConfigDep, DbSession, HADep
from app.core.config import app_version

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/api/info")
async def app_info() -> dict[str, str]:
    return {"service": "home-agent", "version": app_version()}


@router.get("/readyz")
async def readyz(session: DbSession, config: ConfigDep, ha: HADep) -> dict:
    checks: dict[str, bool] = {}
    try:
        await session.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:  # noqa: BLE001 - readiness must report, not raise
        checks["database"] = False

    checks["ha_connected"] = ha.connected
    checks["llm_configured"] = bool(config.llm_settings("primary").get("model_name"))

    if not all(checks.values()):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {"status": "not_ready", "checks": checks},
        )
    return {"status": "ready", "checks": checks}


@router.get("/api/health/components")
async def health_components(_: AdminUser, request: Request,
                            session: DbSession, config: ConfigDep,
                            ha: HADep) -> dict[str, Any]:
    """管理员查看各组件与通道状态（V2.0 11；需管理员鉴权，不含密钥）。"""
    from app.llm.providers import PROVIDERS, resolve_privacy
    from app.services.control import public_control_state

    try:
        await session.execute(text("SELECT 1"))
        database_ok = True
    except Exception:  # noqa: BLE001
        database_ok = False
    settings = config.global_settings()
    primary = config.llm_settings("primary")
    fallback = config.llm_settings("fallback")
    provider = str(primary.get("provider") or "")
    privacy = (resolve_privacy(provider, str(primary.get("api_base") or ""))
               if provider in PROVIDERS else "unknown")
    state = request.app.state
    reasoner = getattr(state, "reasoner", None)
    pipeline = getattr(state, "event_pipeline", None)
    space_sink = getattr(state, "space_memory_sink", None)
    care = settings.get("care") or {}
    from app.core.config import get_settings as _get_settings

    rules = config.whitelist()
    snapshot = await ha.cache.snapshot() if hasattr(ha, "cache") else {}
    signal_domains = ("person", "device_tracker", "binary_sensor", "sun",
                      "sensor")
    signal_coverage = {
        domain: {
            "observed_pattern": any(
                pat.startswith(f"{domain}.") for pat in rules.entity_observe),
            "cached": sum(1 for eid in snapshot
                          if eid.split(".", 1)[0] == domain),
        }
        for domain in signal_domains
    }
    heartbeat = getattr(state, "heartbeat", None)
    return {
        "database": {"ok": database_ok},
        "ha": {"connected": ha.connected,
               "cached_entities": len(ha.cache),
               "last_snapshot_at": ha.last_snapshot_at.isoformat()
               if ha.last_snapshot_at else None,
               "last_error": ha.last_error},
        "llm": {"provider": provider,
                "model_name": primary.get("model_name") or "",
                "configured": bool(primary.get("model_name")),
                "privacy": privacy,
                # D5：在线模型默认关，显式开启才为 True
                "online_model_enabled": bool(
                    (settings.get("llm_online") or {}).get("enabled")),
                "fallback_configured": bool(fallback.get("model_name"))},
        "channels": {
            "care_independent_configured": bool(
                care.get("independent_channel_configured")),
            "care_shadow_validation": bool(
                care.get("shadow_validation", True)),
            "care_auto_escalation_enabled": bool(
                care.get("auto_escalation_enabled", False)),
        },
        "reasoner": reasoner.stats() if reasoner is not None
        and hasattr(reasoner, "stats") else {},
        "event_pipeline": pipeline.stats() if pipeline is not None else {},
        "space_memory": {"recorded": getattr(space_sink, "recorded", None),
                         "failed": getattr(space_sink, "failed", None)}
        if space_sink is not None else {},
        "m0": {"l1_enabled": bool((settings.get("m0") or {}).get("l1_enabled"))},
        "control": public_control_state(settings),
        # D4：单户约束明示
        "household": {"mode": "single", "multi_tenant": False},
        "weekly_digest": settings.get("weekly_digest") or {},
        "bedtime_shadow_mode": bool(
            (settings.get("bedtime") or {}).get("shadow_mode", True)),
        "signals": signal_coverage,
        "security": {
            "secret_key_is_default": _get_settings().secret_key_is_default,
            "app_env": _get_settings().app_env,
        },
        "heartbeat": {
            "last_beat_at": getattr(heartbeat, "last_beat_at", None),
            "alert_due": bool(getattr(heartbeat, "alert_due", False)),
        } if heartbeat is not None else {"last_beat_at": None,
                                         "alert_due": False},
        # 宿主机时钟偏差（SNTP/HTTPS Date 校验，只报告不改系统时间）
        "clock": clock_checker.status()
        if (clock_checker := getattr(state, "clock_checker", None))
        is not None else {"status": "unknown", "offset_seconds": None,
                          "source": None, "checked_at": None,
                          "threshold_seconds": 60.0,
                          "hint": "请检查宿主机 NTP 同步"},
    }
