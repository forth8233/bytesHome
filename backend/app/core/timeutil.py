"""时区约定：DB 存 UTC naive；作息判定用本地 naive；去重比较统一转 UTC。

服务层 now 参数为本地 naive（墙钟），凡与 DB created_at（UTC naive）
比较的 cutoff 必须经 local_to_utc_naive 转换，CST 下不差 8 小时。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_now_naive() -> datetime:
    return datetime.now().replace(tzinfo=None)


def local_to_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.astimezone().astimezone(timezone.utc).replace(tzinfo=None)


def dedupe_cutoff_utc(now_local: datetime, delta: timedelta) -> datetime:
    return local_to_utc_naive(now_local - delta)
