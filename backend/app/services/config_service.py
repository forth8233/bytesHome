import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.crypto import decrypt, encrypt
from app.db.models import SystemConfig
from app.safety.whitelist import WhitelistRules

DEFAULT_GLOBAL: dict[str, Any] = {
    "active_reasoning_enabled": True,
    "debounce_seconds": {"sensor": 10, "binary_sensor": 1, "default": 3},
    "storm_limit": {
        "per_entity_per_minute": 6,
        "per_domain_per_minute": 30,
        "storm_interval_seconds": 300,
    },
    "proposal_timeout_seconds": 900,
    "proposal_dedupe_seconds": 600,
    "feedback_cooldown_seconds": 3600,
    "feedback_reject_threshold": 2,
    "notify_min_interval_seconds": 300,
    "alert_notify_min_interval_seconds": 60,
    "presence_map": {},
    "visitor_mode": False,
    "config_version": 1,
    # M0 可信底座（V2.0 14.2）：L1 默认关闭；超时一律不执行（V2.3 §10.1）
    "m0": {
        "l1_enabled": False,
        "agent_ha_user_id": "",
        "agent_action_match_seconds": 30,
        "heartbeat_interval_seconds": 60,
        "heartbeat_alert_after_seconds": 180,
        "emergency": {"gas_entities": [], "smoke_entities": [], "water_entities": []},
    },
    # M1 睡前收尾（V2.0 6.3）：影子运行默认开，先记录不打扰；关影子后走 L2b 先问后做
    "bedtime": {
        "enabled": True,
        "shadow_mode": True,
        "bedtime": "22:30",
        "window_minutes": 45,
        # 信号快照组装（V2.0 6.3）：实体清单为空时按 Space.entity_prefix/room_type
        # 与实体名启发式从 StateCache 推导；配置清单优先且更可靠。
        "public_light_entity_ids": [],
        "media_entity_ids": [],
        "curtain_entity_ids": [],
        "bedroom_light_entity_ids": [],
        "bedroom_climate_entity_ids": [],
        "door_entity_ids": [],
        "window_entity_ids": [],
        "lock_entity_ids": [],
        "public_occupancy_entity_ids": [],
        "keep_on_entity_ids": [],
        "sleep_temperature": None,
        "sleep_temperature_learned": False,
    },
    # F9 离家节能两阶段（V2.0 6.4）：影子默认开；阶段一空调回退温度可配置，
    # 阶段二离家超 30 分钟关灯/影音/空调走 L2b。M0 开关默认关不受影响。
    "leave_home": {
        "enabled": True,
        "shadow_mode": True,
        "cool_fallback_temperature": 28.0,
        "heat_fallback_temperature": 17.0,
        "stage1_after_minutes": 5,
        "stage2_after_minutes": 30,
        "exclude_entity_ids": [],
        "pet_home": False,
        "reminder_entity_ids": [],
    },
    # M2 回家迎接（V2.0 6.5）：影子默认开；实体未配置时不触发、不接管通用场景
    "homecoming": {
        "enabled": True,
        "shadow_mode": True,
        "min_away_minutes": 30,
        "entry_light_entity_id": "",
        "entry_entities": [],
        "climate_entities": [],
        "fresh_air_entity_id": "",
        "co2_threshold": 1000,
        "pm25_threshold": 35,
        "cooldown_minutes": 30,
    },
    # M3 起夜微光（V2.0 6.6/D1）：影子默认开；走廊/卫生间低亮度单独授权默认关，
    # 老人卧室内不开例外。传感器未配置时不做。
    "night_light": {
        "enabled": True,
        "shadow_mode": True,
        "night_start": "23:00",
        "night_end": "06:00",
        "brightness_pct": 10,
        "max_brightness_pct": 20,
        "vacant_off_minutes": 3,
        "sensors": [],
        "d1_authorized": False,
        "authorized_light_entity_ids": [],
    },
    # M3 起床预备（V2.0 6.7）：影子默认开；节假日起床未设置则节假日不触发
    "wake_up": {
        "enabled": True,
        "shadow_mode": True,
        "wake_time": "07:00",
        "holiday_wake_time": "",
        "holiday_dates": [],
        "workday_dates": [],
        "pre_wake_minutes": 10,
        "propose_hour": 20,
        "climate_entities": [],
        "curtain_entities": [],
        "light_entities": [],
        "ventilation_entity_id": "",
        "room_type": "normal",
        "shared_room_different_schedule": False,
    },
    # M4 舒适类（V2.0 6.8/6.10）：影子默认开、先问后做；实体未配置不触发/不接管
    "comfort": {
        "enabled": True,
        "shadow_mode": True,
        "suppression": {
            "daily_cap": 5, "quiet_start": "22:30", "quiet_end": "07:00",
            "reject_cooldown_base_minutes": 30, "manual_yield_minutes": 30,
            "median_target": 3,
        },
        "scenes": {
            "air_quality": {"enabled": True, "shadow_mode": True,
                            "co2_entity_id": "", "pm25_entity_id": "",
                            "fresh_air_entity_id": "",
                            "co2_threshold": 1000, "pm25_threshold": 35},
            "climate_comfort": {"enabled": True, "shadow_mode": True,
                                "temperature_entity_id": "",
                                "humidity_entity_id": "",
                                "presence_entity_id": "",
                                "climate_entity_id": "",
                                "dehumidifier_entity_id": "",
                                "humidifier_entity_id": "",
                                "target_temperature": None,
                                "humidity_low": 40, "humidity_high": 60,
                                "space_id": None, "room_type": "normal"},
            "shower": {"enabled": True, "shadow_mode": True,
                       "humidity_entity_id": "", "exhaust_entity_id": "",
                       "humidity_rise_threshold": 10},
            "cooking": {"enabled": True, "shadow_mode": True,
                        "range_hood_entity_id": "",
                        "kitchen_power_entity_id": "",
                        "power_threshold_w": 100, "exhaust_entity_id": ""},
            "movie": {"enabled": True, "shadow_mode": True,
                      "media_entity_id": "", "light_entities": [],
                      "curtain_entities": []},
            "vacancy_saving": {"enabled": True, "shadow_mode": True,
                               "presence_entity_id": "",
                               "vacant_minutes_threshold": 30,
                               "adjust_entities": [], "shutdown_entities": [],
                               "room_type": "normal"},
            "lighting_sunlight": {"enabled": True, "shadow_mode": True,
                                  "illuminance_entity_id": "",
                                  "sun_entity_id": "sun.sun",
                                  "low_lux": 50, "high_lux": 1000,
                                  "light_entities": [],
                                  "curtain_entities": []},
        },
    },
    # M5 看护（V2.0 6.9/15 D3）：影子验证默认开、不进自动升级链；
    # 独立通道默认未配置（明示不可用不假装送达），显式配置后才可用
    "care": {
        "shadow_validation": True,
        "auto_escalation_enabled": False,
        "independent_channel_configured": False,
        "ack_timeout_minutes": 15,
        "escalation_interval_minutes": 15,
        "delivery_timeout_minutes": 5,
        "contacts": [],
        "child": {},
        "elder": {},
    },
    # 周报定时发送（V2.0 8.3）：默认关 + 影子开；两者都显式改才真发送。
    # weekday: 0=周一 .. 6=周日；到点后当周只发/记一次。
    "weekly_digest": {
        "enabled": False,
        "shadow_mode": True,
        "weekday": 0,
        "hour": 9,
        "minute": 0,
    },
    # 全屋/房间/场景暂停（V2.0 11 POST /api/control/pause|resume）：
    # {paused, paused_until(ISO,本地), paused_by, scopes: {"scene:x"/"room:y": {...}}}
    "control": {"paused": False, "paused_until": None, "paused_by": None,
                "scopes": {}},
    # D4：本期单户部署，不做多租户；配置层拒绝改成多户。
    "household": {"mode": "single", "multi_tenant": False},
    # D5：在线模型默认关闭；开启须在 LLM 配置时显式勾选 online_model_enabled。
    "llm_online": {"enabled": False, "acknowledged": False},
    # 隐私硬规则：L2b 习惯摘要类调用默认禁止走 online_overseas provider，
    # 显式放行才允许（数据出境）。拦截时降级 fallback 或明确报错并记录。
    "llm_privacy": {"allow_overseas_habit_summary": False},
    "llm_rate_limit_per_minute": 30,
    # V1.7-c 成本账：日 token 预算（0=不限，只判定不拦截）；模型单价元/百万 tokens
    "daily_token_budget": 0,
    "model_pricing": {},
    # 厂家平台定价页自动抓取的模型单价缓存（24h 有效；手动 model_pricing 优先）
    "model_pricing_auto": {},
    # V1.8 二期看护提醒默认配置（孩子放学窗 / 老人无活动阈值），可在设置覆盖
    "child_reminder": {"enabled": True, "window_start": "16:30", "window_end": "18:00"},
    "elder_reminder": {"enabled": True, "threshold_hours": 4},
    "retention": {"event_days": 30, "trace_days": 30, "audit_days": 180, "chat_days": 90},
    # 宿主机时钟偏差校验（SNTP + HTTPS Date 回退）：只报告不改系统时间；
    # |偏差| 超阈值健康页告警 + 每日最多一条通知。服务器/阈值可配置。
    "clock_check": {
        "enabled": True,
        "threshold_seconds": 60.0,
        "interval_seconds": 86400.0,
        "timeout_seconds": 3.0,
        "ntp_servers": ["ntp.aliyun.com", "cn.pool.ntp.org",
                        "time.windows.com"],
        "https_urls": ["https://www.baidu.com", "https://www.qq.com"],
    },
    "fast_path": {
        "enabled": True,
        "state_max_age_seconds": 60,
        "session_entity_ttl_seconds": 120,
        "max_candidates": 3,
        "member_rate_limit_per_minute": 30,
        "golden_set_min_hit_rate": 0.9,
        "voice_enabled": True,
        "learning_dir": "data/fastpath-learning",
        "voice_max_group_actions": 50,
        "voice_default_steps": {
            "brightness": 10,
            "colorTempKelvin": 500,
            "position": 10,
            "tilt": 10,
            "swingAngle": 10,
            "targetTemp": 1.0,
            "volumeLevel": 10,
            "fanSpeed": 1,
            "targetHumidity": 5,
        },
    },
}

DEFAULT_LLM: dict[str, Any] = {
    "provider": "ollama",
    "model_name": "",
    "api_base": "http://localhost:11434/v1",
    "api_key": "",
    "temperature": 0.1,
    "timeout": 60,
    "max_tokens": 1024,
}

DEFAULT_EMBEDDING: dict[str, Any] = {
    "enabled": False,
    "provider": "minimax",
    "model": "embo-01",
    "api_base": "https://api.minimax.cn/v1",
    "api_key": "",
    "top_k": 3,
    "min_score": 0.35,
    "timeout": 10,
}

DEFAULT_RAG_AUTO_ACCUMULATION: dict[str, Any] = {
    "enabled": False,
    "daily_time": "20:00",
    "chat_min_confidence": 0.85,
    "feedback_accumulate_threshold": 3,
    "proposal_cap": 10,
    "expire_hours": 24,
    "confirm_member_id": "",
}

DEFAULT_WHITELIST: dict[str, Any] = {
    "entities": {
        "allow": [
            "light.*",
            "switch.*",
            "climate.*",
            "cover.*",
            "media_player.*",
            "fan.*",
            "lock.*",
            "scene.*",
            "script.*",
            "automation.*",
        ],
        "deny": [],
        # 只读观测：进状态缓存供查询和环境观测，不进事件管道（不触发推理）
        "observe": ["sensor.*", "person.*", "device_tracker.*",
                    "binary_sensor.*", "sun.*"],
    },
    "services": {
        "allow": [
            "light.*",
            "switch.*",
            "climate.*",
            "cover.*",
            "media_player.*",
            "fan.*",
            "lock.*",
            "scene.*",
            "script.*",
            "automation.*",
            "homeassistant.*",
        ],
        "deny": [],
    },
    "param_rules": {
        "climate.set_temperature": {"temperature": [16, 30]},
        "light.turn_on": {"brightness_pct": [1, 100]},
    },
}


# ---- global 配置 schema 化：类型以 DEFAULT_GLOBAL 为准 ----
# 字符串 "false" 不能开 L1：bool 叶子只接受真 bool；存量错类型读时回退默认。
_FREE_FORM_KEYS = {"presence_map", "model_pricing", "model_pricing_auto",
                   "scopes", "child", "elder"}


def _type_ok(default: Any, value: Any, key: str = "") -> bool:
    if key in _FREE_FORM_KEYS:
        return isinstance(value, dict)
    if default is None:
        return value is None or isinstance(value, (int, float, str, bool)) \
            and not isinstance(value, bool) or value is None
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return isinstance(value, list)
    if isinstance(default, dict):
        return isinstance(value, dict)
    return True


def validate_global(payload: Any, base: dict | None = None,
                    path: str = "") -> list[str]:
    """校验 global 配置类型，返回错误列表（空=通过）。"""
    base = DEFAULT_GLOBAL if base is None else base
    if not isinstance(payload, dict):
        return [f"{path or 'global'} must be an object"]
    errors: list[str] = []
    for key, value in payload.items():
        if key not in base:
            if not path:
                errors.append(f"unknown setting: {key}")
            continue
        default = base[key]
        here = f"{path}.{key}" if path else key
        if isinstance(default, dict) and key not in _FREE_FORM_KEYS:
            if not isinstance(value, dict):
                errors.append(f"{here} must be an object")
            else:
                errors.extend(validate_global(value, default, here))
        elif not _type_ok(default, value, key):
            errors.append(
                f"{here} must be {type(default).__name__}, "
                f"got {type(value).__name__}")
    return errors


def deep_merge(base: Any, override: Any, key: str = "") -> Any:
    """递归深合并；override 类型与默认不符时回退默认（防存量错类型生效）。"""
    if isinstance(base, dict) and isinstance(override, dict) \
            and key not in _FREE_FORM_KEYS:
        merged = {}
        for k, default in base.items():
            merged[k] = deep_merge(default, override[k], k) \
                if k in override else _deep_copy(default)
        for k, value in override.items():
            if k not in base:
                merged[k] = value
        return merged
    if override is None and base is not None and not isinstance(base, dict):
        # 显式 None 只对默认 None 的叶子有效，其余回退默认
        return _deep_copy(base)
    if not _type_ok(base, override, key):
        return _deep_copy(base)
    return override


def _deep_copy(value: Any) -> Any:
    import copy

    return copy.deepcopy(value)


def global_diff(value: dict[str, Any], base: dict | None = None) -> dict[str, Any]:
    """只存与默认不同的部分：新版本默认变更能自动生效，不被整表冻结。"""
    base = DEFAULT_GLOBAL if base is None else base
    diff: dict[str, Any] = {}
    for key, item in (value or {}).items():
        if key not in base:
            diff[key] = item
        elif isinstance(base[key], dict) and isinstance(item, dict) \
                and key not in _FREE_FORM_KEYS:
            sub = global_diff(item, base[key])
            if sub:
                diff[key] = sub
        elif item != base[key]:
            diff[key] = item
    return diff


class ConfigService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._cache: dict[str, Any] = {}

    async def load(self) -> None:
        from sqlalchemy import select

        async with self._session_factory() as session:
            rows = (await session.execute(select(SystemConfig))).scalars().all()
        cache: dict[str, Any] = {}
        for row in rows:
            raw = decrypt(row.value) if row.encrypted else row.value
            cache[row.key] = json.loads(raw)
        self._cache = cache

    def get(self, key: str, default: Any = None) -> Any:
        return self._cache.get(key, default)

    async def set(self, key: str, value: Any, *, encrypted: bool = False,
                  member_id: int | None = None, audit: bool = True) -> None:
        if key == "global" and isinstance(value, dict):
            errors = validate_global(value)
            if errors:
                raise ValueError("; ".join(errors[:5]))
            value = global_diff(value)
        payload = json.dumps(value, ensure_ascii=False)
        stored = encrypt(payload) if encrypted else payload
        async with self._session_factory() as session:
            row = await session.get(SystemConfig, key)
            if row is None:
                session.add(SystemConfig(key=key, value=stored, encrypted=encrypted))
            else:
                row.value = stored
                row.encrypted = encrypted
            if audit:
                from app.services.audit import add_audit

                changed = sorted(value.keys()) if isinstance(value, dict) else []
                add_audit(session, member_id=member_id,
                          action="config.changed", target=key[:255],
                          detail={"keys": changed[:50],
                                  "encrypted": encrypted})
            await session.commit()
        self._cache[key] = value

    async def seed_defaults(self) -> None:
        seeded = False
        for key, value in (
            ("global", DEFAULT_GLOBAL),
            ("llm.primary", DEFAULT_LLM),
            ("llm.fallback", None),
            ("whitelist", DEFAULT_WHITELIST),
        ):
            if key not in self._cache:
                await self.set(key, value, audit=False)
                seeded = True
        # embedding 配置含 api_key，须加密存储
        if "llm.embedding" not in self._cache:
            await self.set("llm.embedding", DEFAULT_EMBEDDING, encrypted=True)
            seeded = True
        # 常识积累配置纯 JSON 无密钥，明文存储
        if "rag.auto_accumulation" not in self._cache:
            await self.set("rag.auto_accumulation", DEFAULT_RAG_AUTO_ACCUMULATION)
            seeded = True
        if seeded:
            await self.load()

    def whitelist(self) -> WhitelistRules:
        data = self.get("whitelist", DEFAULT_WHITELIST)
        # 存量配置 observe 仍是旧默认时补齐主动信号域（用户自定义过则不干预）
        try:
            observe = (data or {}).get("entities", {}).get("observe")
            if observe == ["sensor.*"]:
                import copy

                data = copy.deepcopy(data)
                data["entities"]["observe"] = list(
                    DEFAULT_WHITELIST["entities"]["observe"])
        except Exception:  # noqa: BLE001
            pass
        return WhitelistRules.from_dict(data)

    def global_settings(self) -> dict[str, Any]:
        stored = self.get("global", {}) or {}
        if not isinstance(stored, dict):
            stored = {}
        return deep_merge(DEFAULT_GLOBAL, stored)

    def llm_settings(self, which: str = "primary") -> dict[str, Any]:
        value = self.get(f"llm.{which}")
        if value is None:
            # 未配置的 fallback 必须返回空字典，否则会被误认成可用的默认 provider
            return {} if which == "fallback" else dict(DEFAULT_LLM)
        merged = dict(DEFAULT_LLM)
        merged.update(value)
        return merged

    def embedding_settings(self) -> dict[str, Any]:
        value = self.get("llm.embedding")
        merged = dict(DEFAULT_EMBEDDING)
        if isinstance(value, dict):
            merged.update(value)
        # shared 的判定：
        # 1) 显式共用：POST 存 provider=""（空标记）→ 完全跟随主 LLM，改主 LLM 自动联动；
        # 2) 兼容旧态：同服务商 且 本端 api_base/api_key 留空 → 读取期回退主 LLM 取值。
        # 这是「只配 LLM 就行」的落点——显式填了自己的值则不被覆盖。
        merged["shared"] = False
        provider = str(merged.get("provider") or "")
        explicit_shared = provider == ""
        primary = self.get("llm.primary")
        primary_provider = (
            str(primary.get("provider") or "") if isinstance(primary, dict) else ""
        )
        base_blank = not str(merged.get("api_base") or "").strip()
        key_blank = not str(merged.get("api_key") or "").strip()
        shared = bool(
            isinstance(primary, dict)
            and (
                explicit_shared
                or (primary_provider == provider and (base_blank or key_blank))
            )
        )
        merged["shared"] = shared
        if shared and isinstance(primary, dict):
            # 共用态下服务商/模型/地址/密钥全部跟随主 LLM，不再要求单独填写：
            # 服务商取主 LLM 的 provider；模型取该服务商默认向量模型。
            merged["provider"] = primary_provider or "minimax"
            merged["api_base"] = str(primary.get("api_base") or "")
            merged["api_key"] = str(primary.get("api_key") or "")
            try:
                from app.llm.embeddings import EMBEDDING_PROVIDERS

                merged["model"] = EMBEDDING_PROVIDERS.get(
                    merged["provider"], {}
                ).get("default_model", str(merged.get("model") or ""))
            except Exception:  # noqa: BLE001 - 默认模型缺失不影响主流程
                pass
        if not str(merged.get("api_base") or "").strip():
            # 非共用且未显式配置 → 回退该 provider 的默认地址，保持 GET 展示友好。
            # 延迟导入避免 config_service <-> embeddings 顶层循环依赖。
            try:
                from app.llm.embeddings import EMBEDDING_PROVIDERS

                merged["api_base"] = EMBEDDING_PROVIDERS.get(
                    provider or "minimax", {}
                ).get("default_base_url", "")
            except Exception:  # noqa: BLE001 - 默认值缺失不影响主流程
                merged["api_base"] = ""
        return merged

    def rag_accumulation_settings(self) -> dict[str, Any]:
        value = self.get("rag.auto_accumulation")
        merged = dict(DEFAULT_RAG_AUTO_ACCUMULATION)
        if isinstance(value, dict):
            merged.update(value)
        return merged

    def ha_settings(self) -> tuple[str, str]:
        settings = get_settings()
        base_url = self.get("ha.base_url") or settings.ha_base_url
        token = self.get("ha.token") or settings.ha_token
        return str(base_url).rstrip("/"), str(token)
