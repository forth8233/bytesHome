"""V2.3 空间环境观测接入：把 HA 状态快照按区域归属映射成环境域观测（只读）。

纯函数，不调用 HA：states 与 area_of 由调用方（API 路由 / HAAgent）提供。
只映射数值型环境传感器（温度/湿度/CO₂/PM2.5/VOC/照度）：
unavailable/unknown 直接丢弃，不编造；温度按单位换算到 ℃。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from app.spatial import DOMAINS

DEVICE_CLASS_METRICS: dict[str, str] = {
    "temperature": "temperature",
    "humidity": "humidity",
    "carbon_dioxide": "co2",
    "pm25": "pm25",
    "volatile_organic_compounds": "voc",
    "illuminance": "illuminance",
}
BINARY_SAFETY_METRICS: dict[str, str] = {
    "smoke": "smoke",
    "gas": "gas",
    "moisture": "water_leak",
    "door": "door",
    "window": "window",
}
_INVALID = {"unknown", "unavailable", "", "none"}


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _prefix_matches(entity_id: str, prefix: str) -> bool:
    if not prefix:
        return False
    object_id = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
    if object_id == prefix:
        return True
    return object_id.startswith(prefix) and object_id[len(prefix):len(prefix) + 1] in {"_", ".", "-"}


def _temperature_c(value: float, unit: str) -> tuple[float, str] | None:
    if unit in ("°F", "℉", "F"):
        return round((value - 32.0) * 5.0 / 9.0, 2), "°C"
    if unit in ("°C", "℃", "C", ""):
        return value, "°C"
    return None


def collect_space_observations(
    space: Any,
    states: list[dict[str, Any]] | None,
    area_of: Callable[[str], str | None] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """返回 {domain: {metric: {"value", "unit", "observed_at", "entity_id"}}}。

    归属条件：实体所在区域 == space.ha_area_id，或 entity_id 命中 space.entity_prefix。
    同一指标多个传感器时取上报时间最新的一个。
    """
    area_id = str(getattr(space, "ha_area_id", None) or "").strip()
    prefix = str(getattr(space, "entity_prefix", None) or "").strip()
    best: dict[str, dict[str, Any]] = {}
    for state in states or []:
        entity_id = str(state.get("entity_id") or "")
        is_sensor = entity_id.startswith("sensor.")
        is_binary = entity_id.startswith("binary_sensor.")
        if not (is_sensor or is_binary):
            continue
        in_area = bool(area_id and area_of is not None and area_of(entity_id) == area_id)
        if not in_area and not _prefix_matches(entity_id, prefix):
            continue
        attrs = state.get("attributes") or {}
        device_class = str(attrs.get("device_class") or "").lower()
        raw = state.get("state")
        if raw is None or str(raw).strip().lower() in _INVALID:
            continue
        if is_binary:
            metric = BINARY_SAFETY_METRICS.get(device_class)
            if metric is None:
                continue
            flag = str(raw).strip().lower()
            if flag not in ("on", "off"):
                continue
            value, unit = (1.0 if flag == "on" else 0.0), ""
        else:
            metric = DEVICE_CLASS_METRICS.get(device_class)
            if metric is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            unit = str(attrs.get("unit_of_measurement") or "").strip()
            if metric == "temperature":
                converted = _temperature_c(value, unit)
                if converted is None:
                    continue
                value, unit = converted
        observed_at = _parse_ts(
            state.get("last_reported") or state.get("last_updated") or state.get("last_changed")
        )
        current = best.get(metric)
        if current is not None and observed_at is not None:
            prev = current.get("observed_at")
            if prev is not None and observed_at <= prev:
                continue
        best[metric] = {"value": value, "unit": unit, "observed_at": observed_at,
                        "entity_id": entity_id}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for domain, spec in DOMAINS.items():
        obs = {metric: best[metric] for metric in spec["metrics"] if metric in best}
        if obs:
            out[domain] = obs
    return out
