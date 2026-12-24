"""全屋/房间/场景暂停（V2.0 1.2「别动」+ 11 POST /api/control/pause|resume）。

状态存 global.control（经 ConfigService 持久化，重启不丢）：
  {paused, paused_until, paused_by, scopes: {"scene:<key>"/"room:<id>": {...}}}
paused_until 为本地 naive ISO；None = 直到手动 resume。过期自动失效（读时判定，
不依赖清理任务）。安全类提醒不受暂停影响（6.10 安全豁免），本模块只喂
主动场景/提案超时执行等非安全路径。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def _parse_until(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def _entry_active(entry: dict[str, Any] | None, now: datetime) -> bool:
    if not entry or not entry.get("paused"):
        return False
    until = _parse_until(entry.get("paused_until"))
    return until is None or now < until


def control_state(settings: dict[str, Any] | None) -> dict[str, Any]:
    control = (settings or {}).get("control") or {}
    return control if isinstance(control, dict) else {}


def is_paused(settings: dict[str, Any] | None, *, scope: str = "global",
              target: str | None = None,
              now: datetime | None = None) -> bool:
    """全屋暂停对一切生效；scene/room 暂停只对对应 target 生效。"""
    current = now or datetime.now().replace(tzinfo=None)
    control = control_state(settings)
    if _entry_active(control, current):
        return True
    if scope in ("scene", "room") and target:
        scopes = control.get("scopes") or {}
        return _entry_active(scopes.get(f"{scope}:{target}"), current)
    return False


def paused_scopes(settings: dict[str, Any] | None,
                  now: datetime | None = None) -> list[str]:
    current = now or datetime.now().replace(tzinfo=None)
    scopes = control_state(settings).get("scopes") or {}
    return sorted(k for k, v in scopes.items() if _entry_active(v, current))


def apply_pause(control: dict[str, Any], *, scope: str, target: str | None,
                duration_minutes: int | None, member_id: int | None,
                now: datetime | None = None) -> dict[str, Any]:
    current = now or datetime.now().replace(tzinfo=None)
    until = (current + timedelta(minutes=duration_minutes)).isoformat() \
        if duration_minutes else None
    entry = {"paused": True, "paused_until": until, "paused_by": member_id,
             "paused_at": current.isoformat()}
    updated = dict(control or {})
    if scope == "global":
        updated.update(entry)
    else:
        scopes = dict(updated.get("scopes") or {})
        scopes[f"{scope}:{target}"] = entry
        updated["scopes"] = scopes
        updated.setdefault("paused", False)
    return updated


def apply_resume(control: dict[str, Any], *, scope: str,
                 target: str | None) -> dict[str, Any]:
    updated = dict(control or {})
    if scope == "global":
        updated.update({"paused": False, "paused_until": None,
                        "paused_by": None})
        updated["scopes"] = {}
    else:
        scopes = dict(updated.get("scopes") or {})
        scopes.pop(f"{scope}:{target}", None)
        updated["scopes"] = scopes
    return updated


def public_control_state(settings: dict[str, Any] | None,
                         now: datetime | None = None) -> dict[str, Any]:
    current = now or datetime.now().replace(tzinfo=None)
    control = control_state(settings)
    return {
        "paused": _entry_active(control, current),
        "paused_until": control.get("paused_until"),
        "paused_by": control.get("paused_by"),
        "scopes": {k: v for k, v in (control.get("scopes") or {}).items()
                   if _entry_active(v, current)},
    }
