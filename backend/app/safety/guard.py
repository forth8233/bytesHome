from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import MemberEntityPermission

RISK_RANK = {"low": 0, "medium": 1, "high": 2}

RISK_BY_DOMAIN = {
    "lock": "high",
    "valve": "high",
    "alarm_control_panel": "high",
    "camera": "high",
    "automation": "high",
    "scene": "high",
    "script": "high",
    "shell_command": "high",
    "hassio": "high",
    "homeassistant": "high",
    "cover": "medium",
    "climate": "medium",
    "water_heater": "medium",
    "switch": "medium",
    "fan": "medium",
    "humidifier": "medium",
    "light": "low",
    "media_player": "low",
    "notify": "low",
}

SERVICE_RISK_OVERRIDES = {
    "lock.unlock": "high",
    "lock.open": "high",
    "alarm_control_panel.alarm_disarm": "high",
    "automation.trigger": "high",
    "automation.turn_on": "high",
    "automation.turn_off": "high",
    "automation.toggle": "high",
    "camera.turn_off": "high",
    "camera.disable_motion_detection": "high",
    "homeassistant.restart": "high",
    "homeassistant.stop": "high",
}

HARD_DENY_DOMAINS = {"shell_command", "hassio", "homeassistant", "python_script"}

# 调用方不得用这些字段把动作目标扩展到 guard 没逐个校验过的实体。
TARGET_EXPANSION_KEYS = {"device_id", "area_id", "floor_id", "label_id"}
DATA_FORBIDDEN_KEYS = TARGET_EXPANSION_KEYS | {
    "expanded_actions", "target", "service_template", "data_template",
}

SIGNATURE_PARAM_KEYS = (
    "temperature", "target_temp_low", "target_temp_high", "brightness_pct",
    "brightness", "color_temp", "color_temp_kelvin", "rgb_color",
    "hvac_mode", "fan_mode", "preset_mode", "percentage", "position",
    "tilt_position", "volume_level", "source", "humidity", "operation_mode",
)

ENTITY_OPTIONAL_DOMAINS = {"notify"}

# 内置参数范围（白名单 param_rules 之外再兜底；取设备物理量程而非产品偏好）
BUILTIN_PARAM_RANGES: dict[str, tuple[float, float]] = {
    "brightness": (0, 255),
    "brightness_pct": (0, 100),
    "brightness_step": (-255, 255),
    "brightness_step_pct": (-100, 100),
    "volume_level": (0, 1),
    "volume_step": (-1, 1),
    "position": (0, 100),
    "tilt_position": (0, 100),
    "current_position": (0, 100),
    "percentage": (0, 100),
    "percentage_step": (-100, 100),
    "humidity": (0, 100),
    "target_humidity": (0, 100),
    "color_temp_kelvin": (1000, 12000),
    "color_temp": (100, 1000),
    "transition": (0, 3600),
    "temperature": (5, 80),
    "target_temp_low": (5, 40),
    "target_temp_high": (5, 40),
    "duration": (0, 86400),
    "delay": (0, 86400),
}
# climate 温度收紧到空调量程（与默认 param_rules 一致）
CLIMATE_PARAM_RANGES = {"temperature": (10, 35),
                        "target_temp_low": (10, 35),
                        "target_temp_high": (10, 35)}
STRING_PARAMS = {
    "hvac_mode", "fan_mode", "preset_mode", "swing_mode", "operation_mode",
    "source", "effect", "media_content_id", "media_content_type", "message",
    "title", "sound_mode", "input_source", "repeat", "shuffle",
}
BOOL_PARAMS = {"oscillating", "direction", "muted", "is_volume_muted"}
ENUM_PARAMS: dict[str, set[str]] = {
    "hvac_mode": {"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"},
    "fan_mode": {"auto", "low", "medium", "high", "on", "off", "quiet",
                 "turbo", "focus", "breeze", "diffuse"},
    "swing_mode": {"off", "vertical", "horizontal", "both", "on"},
    "preset_mode": {"none", "eco", "away", "boost", "comfort", "home",
                    "sleep", "activity", "normal", "auto"},
    "operation_mode": {"normal", "eco", "away", "boost", "performance",
                       "electric", "gas", "heat_pump", "high_demand"},
}

# switch 安防负载：名称/device_class 命中即 high（摄像头电源、报警、门锁继电器、
# 车库门、阀门等不能按普通开关低风险处理）
_SECURITY_LOAD_RE = re.compile(
    r"camera|监控|摄像头|alarm|报警|警报|安防|lock|门锁|门禁|garage|车库|"
    r"valve|阀门|水阀|燃气|gas[_ ]?valve|relay.*lock|lock.*relay|"
    r"siren|警笛|doorbell|门铃", re.IGNORECASE)
_SECURITY_DEVICE_CLASSES = {"lock", "garage_door", "gate", "door", "window",
                            "safety", "smoke", "gas", "moisture"}

# 非用户显式指令的来源：全屋暂停时在 guard 层统一拦截。
_PAUSE_ENFORCED_SOURCES = {
    "proposal_auto", "auto_policy", "scheduled_task", "scene_auto",
    "proactive", "reasoner", "wiring",
}


def max_risk(*levels: str) -> str:
    return max(levels, key=lambda level: RISK_RANK.get(level, 1))


def action_signature(service: str, entity_id: str | None, data: dict[str, Any]) -> str:
    relevant = {key: data.get(key) for key in SIGNATURE_PARAM_KEYS if key in data}
    blob = f"{service}|{entity_id or ''}|{json.dumps(relevant, sort_keys=True, ensure_ascii=False)}"
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def validate_builtin_params(domain: str, service: str,
                            data: dict[str, Any]) -> str | None:
    """内置参数类型/范围校验。返回错误信息或 None。"""
    if not isinstance(data, dict):
        return f"{domain}.{service} data must be an object"
    ranges = dict(BUILTIN_PARAM_RANGES)
    if domain == "climate":
        ranges.update(CLIMATE_PARAM_RANGES)
    for key, value in data.items():
        if key in DATA_FORBIDDEN_KEYS:
            return f"{domain}.{service} data.{key} is not allowed"
        if key in ranges:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"{domain}.{service}.{key} must be numeric"
            if not math.isfinite(float(value)):
                return f"{domain}.{service}.{key} must be finite"
            low, high = ranges[key]
            if not low <= float(value) <= high:
                return f"{domain}.{service}.{key} must be between {low} and {high}"
        elif key in STRING_PARAMS:
            if not isinstance(value, str) or len(value) > 500:
                return f"{domain}.{service}.{key} must be a short string"
            allowed = ENUM_PARAMS.get(key)
            if allowed is not None and value not in allowed:
                return f"{domain}.{service}.{key}={value!r} is not a known value"
        elif key in BOOL_PARAMS:
            if not isinstance(value, bool):
                return f"{domain}.{service}.{key} must be boolean"
        elif key in ("rgb_color", "rgbw_color", "rgbww_color", "hs_color",
                     "xy_color"):
            if not isinstance(value, (list, tuple)) or not 2 <= len(value) <= 5:
                return f"{domain}.{service}.{key} must be a color list"
            for item in value:
                if isinstance(item, bool) or not isinstance(item, (int, float)) \
                        or not math.isfinite(float(item)):
                    return f"{domain}.{service}.{key} must contain numbers"
            if key.startswith("rgb") and any(
                    not 0 <= float(v) <= 255 for v in value):
                return f"{domain}.{service}.{key} channels must be 0-255"
        elif isinstance(value, (dict, list)):
            # 未知嵌套结构一律拒绝：可能是未校验的目标扩展/模板载荷
            return f"{domain}.{service}.{key} nested values are not allowed"
        elif isinstance(value, str) and len(value) > 1000:
            return f"{domain}.{service}.{key} is too long"
    return None


def normalize_action(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """把调用方动作规范化为 {domain, service, entity_id, data}。

    剥离 expanded_actions 等调用方自报字段（不信任）；service 写成
    domain.service 全名时校验与 domain 一致；entity_id 域必须与 service 域一致。
    """
    action = raw if isinstance(raw, dict) else (
        raw.model_dump() if hasattr(raw, "model_dump") else None)
    if not isinstance(action, dict):
        return None, "action must be an object"
    domain = str(action.get("domain") or "").strip()
    service = str(action.get("service") or "").strip()
    if "." in service:
        svc_domain, _, svc_name = service.partition(".")
        if domain and svc_domain != domain:
            return None, f"service {service} does not match domain {domain}"
        domain, service = svc_domain, svc_name
    if not domain or not service:
        return None, "action is missing domain or service"
    entity_id = action.get("entity_id")
    if entity_id is not None:
        entity_id = str(entity_id).strip() or None
    data = action.get("data") or {}
    if not isinstance(data, dict):
        return None, f"{domain}.{service} data must be an object"
    data = dict(data)
    # data.entity_id 与顶层不一致 = 目标偷换，拒绝；一致则剥离（执行时由顶层注入）
    if "entity_id" in data:
        data_entity = data.pop("entity_id")
        targets = data_entity if isinstance(data_entity, list) else [data_entity]
        if [str(t) for t in targets] != ([entity_id] if entity_id else []):
            return None, f"{domain}.{service} data.entity_id does not match entity_id"
    error = validate_builtin_params(domain, service, data)
    if error:
        return None, error
    if entity_id and domain not in ENTITY_OPTIONAL_DOMAINS:
        entity_domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        if entity_domain != domain:
            return None, (f"entity {entity_id} domain does not match "
                          f"service {domain}.{service}")
    normalized = {"domain": domain, "service": service,
                  "entity_id": entity_id, "data": data}
    # 仅保留撤销/回读需要的元数据（不参与执行载荷）；expanded_actions 明确剥离
    for key in ("reverse", "target_state", "snapshot", "item_id"):
        if key in action:
            normalized[key] = action[key]
    return normalized, None


def action_risk(domain: str, service: str, entity_id: str | None = None,
                *, friendly_name: str = "", device_class: str = "") -> str:
    full = f"{domain}.{service}"
    risk = max_risk(RISK_BY_DOMAIN.get(domain, "medium"),
                    SERVICE_RISK_OVERRIDES.get(full, "low"))
    if domain in ("scene", "script", "automation"):
        # 展开内容不可信/未知，一律 high（调用方 expanded_actions 不采信）
        risk = "high"
    if domain == "switch":
        haystack = f"{entity_id or ''} {friendly_name}"
        if _SECURITY_LOAD_RE.search(haystack) or \
                str(device_class).lower() in _SECURITY_DEVICE_CLASSES:
            risk = "high"
    return risk


@dataclass(slots=True)
class GuardResult:
    passed: bool
    requires_confirm: bool
    risk_level: str
    reasons: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    signatures: list[str] = field(default_factory=list)


class ActionGuard:
    """所有设备动作的唯一入口：白名单、参数、成员权限与风险判定。

    只信任自己规范化出的 actions（guard.actions）；调用方自报的
    expanded_actions/风险一律剥离，scene/script/automation 默认 high。
    """

    def __init__(
        self,
        config,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        state_cache=None,
    ) -> None:
        self._config = config
        self._session_factory = session_factory
        self._state_cache = state_cache

    def set_state_cache(self, state_cache) -> None:
        self._state_cache = state_cache

    async def check(
        self,
        actions: list[Any],
        *,
        member=None,
        source: str = "proposal",
        event_pre_risk: str = "low",
        llm_risk: str = "low",
    ) -> GuardResult:
        rules = self._config.whitelist()
        reasons: list[str] = []
        normalized: list[dict[str, Any]] = []
        signatures: list[str] = []
        code_risk = "low"
        control_patterns = await self._control_patterns(member)

        if not actions:
            return GuardResult(False, False, "low", ["no actions to check"])

        # 全屋暂停收敛到 guard：非显式用户指令来源统一拦截
        if source in _PAUSE_ENFORCED_SOURCES:
            try:
                from app.services.control import is_paused

                if is_paused(self._config.global_settings()):
                    return GuardResult(False, True, "high",
                                       ["household control is paused"])
            except Exception:  # noqa: BLE001 - 暂停判定失败不放行自动来源
                return GuardResult(False, True, "high",
                                   ["pause state unavailable"])

        # 成员 enabled 下沉：禁用成员的动作一律拒绝（系统来源 member=None 除外）
        if member is not None and getattr(member, "enabled", True) is False:
            return GuardResult(False, True, "high", ["member is disabled"])

        for item in actions:
            action, error = normalize_action(item)
            if error or action is None:
                reasons.append(error or "invalid action")
                continue
            domain, service = action["domain"], action["service"]
            entity_id, data = action["entity_id"], action["data"]
            full_service = f"{domain}.{service}"

            if domain in HARD_DENY_DOMAINS:
                reasons.append(f"{full_service} is hard-denied")
                continue
            if not rules.service_allowed(full_service):
                reasons.append(f"service {full_service} is not whitelisted")
                continue
            if domain not in ENTITY_OPTIONAL_DOMAINS:
                if not entity_id:
                    reasons.append(f"service {full_service} requires entity_id")
                    continue
                if not rules.entity_allowed(str(entity_id)):
                    reasons.append(f"entity {entity_id} is not whitelisted")
                    continue
                if member is not None and member.role != "admin":
                    if not self._member_can_control(control_patterns, str(entity_id)):
                        reasons.append(f"member {member.username} cannot control {entity_id}")
                        continue

            from app.agent.emergency import emergency_block_reason

            block = emergency_block_reason(action)
            if block:
                reasons.append(block)
                continue
            param_error = rules.validate_params(full_service, data)
            if param_error:
                reasons.append(param_error)
                continue

            friendly_name = device_class = ""
            if domain == "switch" and entity_id and self._state_cache is not None:
                try:
                    state = await self._state_cache.get(str(entity_id))
                except Exception:  # noqa: BLE001
                    state = None
                attrs = (state or {}).get("attributes") or {}
                friendly_name = str(attrs.get("friendly_name") or "")
                device_class = str(attrs.get("device_class") or "")
            code_risk = max_risk(code_risk, action_risk(
                domain, service, entity_id,
                friendly_name=friendly_name, device_class=device_class))
            signatures.append(action_signature(full_service, entity_id, data))
            normalized.append(action)

        if reasons:
            return GuardResult(False, True, code_risk, reasons, normalized, signatures)

        final_risk = max_risk(code_risk, str(llm_risk or "low"), str(event_pre_risk or "low"))
        return GuardResult(
            passed=True,
            requires_confirm=final_risk == "high",
            risk_level=final_risk,
            reasons=[],
            actions=normalized,
            signatures=signatures,
        )

    @staticmethod
    def _member_can_control(patterns: list[MemberEntityPermission], entity_id: str) -> bool:
        return any(
            permission.can_control and fnmatch.fnmatchcase(entity_id, permission.entity_pattern)
            for permission in patterns
        )

    async def _control_patterns(self, member) -> list[MemberEntityPermission]:
        if member is None or member.role == "admin" or self._session_factory is None:
            return []
        async with self._session_factory() as session:
            return list(
                (
                    await session.execute(
                        select(MemberEntityPermission).where(
                            MemberEntityPermission.member_id == member.id
                        )
                    )
                )
                .scalars()
                .all()
            )
