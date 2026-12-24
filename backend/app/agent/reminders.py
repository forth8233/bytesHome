"""V1.8 二期：看护类主动提醒纯判定（孩子放学未回家 / 老人长时间无活动）。

只输入信号快照、输出提醒事件列表，不直接发通知；通知由调用方经现有
通知服务（notify_alert 等）注入发送。隐私：只用家中信号与结论，不采精确轨迹，
老人房只看「有没有活动」，不看行为内容。默认值见《主动式提醒场景细化》。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

DEFAULT_CHILD_CONFIG: dict[str, Any] = {
    "enabled": True,
    "window_start": "16:30",
    "window_end": "18:00",
    "weekdays": [0, 1, 2, 3, 4],  # 周一至周五
    "escalate_minutes": [15, 30, 60],
}
DEFAULT_ELDER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "threshold_hours": 4,
    "active_start": "07:00",
    "active_end": "21:00",
    "nap_start": "12:30",
    "nap_end": "14:30",  # 午休时段阈值放宽一倍
    "voice_wait_minutes": 15,   # 语音询问无回应 -> 同住家人
    "family_wait_minutes": 30,  # 再无回应 -> 全部成员
}


def _hhmm(value: str, default: time) -> time:
    try:
        hour, minute = str(value).split(":")
        return time(int(hour), int(minute))
    except (ValueError, AttributeError):
        return default


def evaluate_child_reminder(
    snapshot: dict[str, Any], config: dict[str, Any] | None, now: datetime
) -> list[dict[str, Any]]:
    """snapshot: arrived(bool)/arrived_at、last_signal{at,source}、
    suppressed(家长确认/请假等原因字符串)、is_holiday(bool)。"""
    cfg = {**DEFAULT_CHILD_CONFIG, **(config or {})}
    if not cfg["enabled"] or snapshot.get("arrived") or snapshot.get("is_holiday"):
        return []
    if snapshot.get("suppressed"):
        return []
    if now.weekday() not in cfg["weekdays"]:
        return []
    window_end = now.replace(
        hour=_hhmm(cfg["window_end"], time(18, 0)).hour,
        minute=_hhmm(cfg["window_end"], time(18, 0)).minute,
        second=0, microsecond=0,
    )
    overdue = (now - window_end).total_seconds() / 60
    steps = list(cfg["escalate_minutes"])
    if overdue < steps[0]:
        return []
    # 信号缺失明说（6.9）：传感器离线/手机没电只说无法判断，
    # 不输出「未回家」也不输出「一切正常」
    if snapshot.get("signal_missing") or snapshot.get("presence_unknown") \
            or snapshot.get("signal_status") in (
                "offline", "sensor_offline", "phone_off", "unavailable"):
        return [{
            "kind": "child_signal_unknown",
            "level": 1,
            "audience": "parents",
            "conclusion": "unknown",
            "message": "无法判断孩子是否到家（到家信号缺失：传感器离线或手机没电）",
            "overdue_minutes": int(overdue),
            "last_signal": (snapshot.get("last_signal") or None),
            "window_end": window_end.isoformat(),
        }]
    level = 1 + sum(1 for step in steps[1:] if overdue >= step)
    last = snapshot.get("last_signal") or {}
    audiences = {1: "parent_one", 2: "parents", 3: "parents"}
    messages = {
        1: "还没检测到孩子到家",
        2: "孩子仍未检测到到家，请确认",
        3: "孩子长时间未到家，建议联系学校/老师确认",
    }
    return [{
        "kind": "child_not_home",
        "level": level,
        "audience": audiences.get(level, "parents"),
        "message": messages.get(level, messages[3]),
        "overdue_minutes": int(overdue),
        "last_signal": last or None,
        "window_end": window_end.isoformat(),
    }]


def evaluate_elder_reminder(
    snapshot: dict[str, Any], config: dict[str, Any] | None, now: datetime
) -> list[dict[str, Any]]:
    """snapshot: last_activity_at(datetime)、last_space、away(bool)、
    suppressed(长假/住院等)、voice_responded_at(datetime|None)。"""
    cfg = {**DEFAULT_ELDER_CONFIG, **(config or {})}
    if not cfg["enabled"] or snapshot.get("away") or snapshot.get("suppressed"):
        return []
    last_activity = snapshot.get("last_activity_at")
    if not isinstance(last_activity, datetime) \
            or snapshot.get("signal_missing") \
            or snapshot.get("signal_status") in (
                "offline", "sensor_offline", "unavailable"):
        # 信号缺失明说：无活动数据时无法判断，不报「一切正常」也不报无活动
        active_start = _hhmm(cfg["active_start"], time(7, 0))
        active_end = _hhmm(cfg["active_end"], time(21, 0))
        if active_start <= now.time() < active_end and (
                snapshot.get("signal_missing")
                or snapshot.get("signal_status")):
            return [{
                "kind": "elder_signal_unknown",
                "level": 1,
                "audience": "cohabiting_family",
                "conclusion": "unknown",
                "message": "无法判断老人活动情况（活动传感器离线或信号缺失）",
                "last_activity_at": last_activity.isoformat()
                if isinstance(last_activity, datetime) else None,
                "last_space": snapshot.get("last_space"),
            }]
        return []
    responded = snapshot.get("voice_responded_at")
    if isinstance(responded, datetime) and responded > last_activity:
        return []  # 语音询问已有回应，本次事件关闭
    active_start = _hhmm(cfg["active_start"], time(7, 0))
    active_end = _hhmm(cfg["active_end"], time(21, 0))
    if not (active_start <= now.time() < active_end):
        return []  # 夜间睡眠时段不计
    threshold = timedelta(hours=float(cfg["threshold_hours"]))
    nap_start = _hhmm(cfg["nap_start"], time(12, 30))
    nap_end = _hhmm(cfg["nap_end"], time(14, 30))
    if nap_start <= now.time() < nap_end:
        threshold *= 2
    inactive = now - last_activity
    if inactive < threshold:
        return []
    over = inactive - threshold
    if over < timedelta(minutes=int(cfg["voice_wait_minutes"])):
        level, audience = 1, "elder_voice"
        message = "您还好吗，需要帮忙吗"
    elif over < timedelta(minutes=int(cfg["voice_wait_minutes"]) + int(cfg["family_wait_minutes"])):
        level, audience = 2, "cohabiting_family"
        message = "老人长时间无家庭活动，语音询问无回应"
    else:
        level, audience = 3, "all_family"
        message = "老人长时间无家庭活动，请尽快确认"
    return [{
        "kind": "elder_inactive",
        "level": level,
        "audience": audience,
        "message": message,
        "inactive_minutes": int(inactive.total_seconds() // 60),
        "last_activity_at": last_activity.isoformat(),
        "last_space": snapshot.get("last_space"),
    }]


SAFETY_REMINDER_KINDS = frozenset({
    "child_not_home", "elder_inactive", "gas", "smoke", "water",
    "door_open", "lock_unlocked",
    "child_signal_unknown", "elder_signal_unknown",
})


def should_suppress_reminder(kind: str, consecutive_rejects: int) -> bool:
    """T12/6.10：安全类豁免拒绝冷却与降级，连拒也不抑制；非安全连拒 3 次抑制。"""
    if kind in SAFETY_REMINDER_KINDS:
        return False
    return consecutive_rejects >= 3


async def dispatch_reminders(events: list[dict[str, Any]], notifier, members: dict[str, Any]) -> int:
    """经注入的通知服务发送（notify_alert(member, title, message)），返回成功数。

    members: audience -> member 或 member 列表；elder_voice 由调用方映射到
    老人空间语音成员/设备。单条失败不阻塞其余。
    """
    sent = 0
    for event in events:
        targets = members.get(event["audience"]) or []
        if not isinstance(targets, list):
            targets = [targets]
        for member in targets:
            try:
                ok = await notifier.notify_alert(member, "主动提醒", event["message"])
            except Exception:  # noqa: BLE001 - 通知失败不阻塞判定主流程
                ok = False
            sent += 1 if ok else 0
    return sent
