"""M0/F6 应急剧本与禁动清单（V2.0 7.5）。

默认只通知；保护动作须管理员预先授权（配置），确定性执行不经 LLM。
应急期间冻结舒适类主动动作：燃气禁开关任何电器，烟感禁新风/风扇，
水浸禁自动重新开阀。状态由事件链路置位/清除，ActionGuard 每次校验。
"""

from __future__ import annotations

from typing import Any

# 应急种类 -> 禁止的 domain（notify 永远允许）
FORBIDDEN_DOMAINS: dict[str, frozenset[str]] = {
    "gas": frozenset({"fan", "light", "switch", "climate", "humidifier",
                      "media_player", "cover", "water_heater", "scene", "script"}),
    "smoke": frozenset({"fan", "scene", "script"}),
    "water": frozenset(),
}
# 水浸：禁止重新开阀类服务
_FORBIDDEN_SERVICES: dict[str, frozenset[str]] = {
    "water": frozenset({"valve.open_valve", "valve.turn_on", "switch.turn_on"}),
    "gas": frozenset(),
    "smoke": frozenset(),
}

_active: set[str] = set()
_active_by_entity: dict[str, str] = {}


def set_emergency(kind: str, active: bool, entity_id: str | None = None) -> None:
    """按 entity 记应急：一个传感器恢复不能清除另一个同类告警。"""
    if entity_id:
        if active:
            _active_by_entity[entity_id] = kind
        else:
            _active_by_entity.pop(entity_id, None)
        return
    if active:
        _active.add(kind)
    else:
        _active.discard(kind)


def active_emergencies() -> frozenset[str]:
    return frozenset(_active) | frozenset(_active_by_entity.values())


def clear_emergencies() -> None:
    _active.clear()
    _active_by_entity.clear()


def emergency_block_reason(action: dict[str, Any],
                           active: frozenset[str] | None = None) -> str | None:
    """动作在应急期间是否被禁；返回原因或 None。"""
    kinds = active if active is not None else active_emergencies()
    domain = str(action.get("domain") or "")
    service = f"{domain}.{action.get('service') or ''}"
    if domain == "notify":
        return None
    for kind in kinds:
        if domain in FORBIDDEN_DOMAINS.get(kind, frozenset()):
            return f"emergency:{kind} 禁止 {service}"
        if service in _FORBIDDEN_SERVICES.get(kind, frozenset()):
            return f"emergency:{kind} 禁止 {service}"
    return None


def detect_emergency(entity_id: str, attributes: dict[str, Any] | None,
                     new_state: str | None) -> tuple[str, bool] | None:
    """binary_sensor device_class -> (kind, active)。非应急实体返回 None。"""
    if entity_id.split(".", 1)[0] != "binary_sensor":
        return None
    device_class = str((attributes or {}).get("device_class") or "")
    kind = {"gas": "gas", "carbon_monoxide": "gas",
            "smoke": "smoke", "moisture": "water"}.get(device_class)
    if kind is None:
        return None
    return kind, new_state == "on"
