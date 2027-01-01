"""宿主机时钟偏差校验：只报告，不修改系统时间。

程序全部时间取自宿主机时钟（datetime.now()），时钟漂移会让定时、
作息判定、日志时间戳一起偏且程序无从察觉。本模块用 SNTP
（纯标准库 socket/struct，UDP 123）向公共 NTP 服务器查询，
计算本地时钟偏差；NTP 不通时回退 HTTPS Date 头（秒级精度，
标注来源）；全部失败记 unknown，不报错、不阻塞主链路。

偏差超阈值（默认 60 秒）时：健康接口暴露 drift 状态、记
warning 日志、走告警 fan-out 通知管理员（同一异常每日最多一条）。
文案统一提示「请检查宿主机 NTP 同步」——修复是宿主机的事，
本程序绝不擅自改系统时间。
"""
from __future__ import annotations

import asyncio
import socket
import struct
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable

import httpx
import structlog

logger = structlog.get_logger(__name__)

NTP_EPOCH_OFFSET = 2208988800  # 1900-01-01 到 1970-01-01 的秒数
DEFAULT_NTP_SERVERS = ["ntp.aliyun.com", "cn.pool.ntp.org",
                       "time.windows.com"]
DEFAULT_HTTPS_URLS = ["https://www.baidu.com", "https://www.qq.com"]
DEFAULT_THRESHOLD_SECONDS = 60.0
DEFAULT_INTERVAL_SECONDS = 86400.0
DEFAULT_TIMEOUT_SECONDS = 3.0

HINT = "请检查宿主机 NTP 同步（程序只报告偏差，不修改系统时间）"


# ---- SNTP 报文 ----

def _to_ntp_timestamp(unix_ts: float) -> bytes:
    seconds = int(unix_ts) + NTP_EPOCH_OFFSET
    fraction = int((unix_ts - int(unix_ts)) * 2**32)
    return struct.pack("!II", seconds & 0xFFFFFFFF, fraction & 0xFFFFFFFF)


def _from_ntp_timestamp(raw: bytes) -> float:
    seconds, fraction = struct.unpack("!II", raw)
    return seconds - NTP_EPOCH_OFFSET + fraction / 2**32


def build_sntp_request(now: float | None = None) -> bytes:
    """48 字节 SNTP 请求：LI=0, VN=4, Mode=3（client）。"""
    packet = bytearray(48)
    packet[0] = 0b00_100_011
    packet[40:48] = _to_ntp_timestamp(time.time() if now is None else now)
    return bytes(packet)


def parse_sntp_response(data: bytes, *, t1: float, t4: float) -> dict[str, float]:
    """解析 SNTP 响应，返回 offset（服务器-本地，秒）与往返时延。

    t1=本地发送时刻，t4=本地接收时刻（Unix 秒）；
    T2=服务器接收，T3=服务器发送（报文字段）。
    offset = ((T2-t1) + (T3-t4)) / 2，已扣除往返时延的一半。
    报文不合法抛 ValueError。
    """
    if len(data) < 48:
        raise ValueError(f"sntp response too short: {len(data)} bytes")
    mode = data[0] & 0b111
    if mode not in (4, 5):  # server / broadcast
        raise ValueError(f"sntp unexpected mode: {mode}")
    stratum = data[1]
    if stratum == 0 or stratum > 15:
        raise ValueError(f"sntp invalid stratum: {stratum}")
    t2 = _from_ntp_timestamp(data[32:40])
    t3 = _from_ntp_timestamp(data[40:48])
    if t3 <= 0:
        raise ValueError("sntp transmit timestamp is zero")
    offset = ((t2 - t1) + (t3 - t4)) / 2.0
    delay = (t4 - t1) - (t3 - t2)
    return {"offset_seconds": offset, "delay_seconds": delay,
            "stratum": float(stratum)}


def query_ntp_server(server: str, timeout: float = DEFAULT_TIMEOUT_SECONDS,
                     *, port: int = 123) -> dict[str, float]:
    """同步 SNTP 查询（在线程里跑）。失败抛 OSError/ValueError。"""
    infos = socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)
    if not infos:
        raise OSError(f"cannot resolve {server}")
    family, _type, _proto, _name, sockaddr = infos[0]
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t1 = time.time()
        sock.sendto(build_sntp_request(t1), sockaddr)
        data, _addr = sock.recvfrom(512)
        t4 = time.time()
    return parse_sntp_response(data, t1=t1, t4=t4)


async def query_https_date(url: str,
                           timeout: float = DEFAULT_TIMEOUT_SECONDS,
                           *, transport: httpx.AsyncBaseTransport | None = None,
                           now_fn: Callable[[], float] = time.time,
                           ) -> dict[str, float]:
    """HTTPS Date 头回退校验：秒级精度，offset 为近似值。"""
    # trust_env=False：直连取 Date 头，不走环境代理（代理会改写/缓存响应头）
    async with httpx.AsyncClient(timeout=timeout, transport=transport,
                                 follow_redirects=False,
                                 trust_env=False) as client:
        t1 = now_fn()
        response = await client.head(url)
        t4 = now_fn()
    date_header = response.headers.get("date")
    if not date_header:
        raise ValueError(f"no Date header from {url}")
    server_dt = parsedate_to_datetime(date_header)
    if server_dt is None:
        raise ValueError(f"unparsable Date header: {date_header!r}")
    if server_dt.tzinfo is None:
        server_dt = server_dt.replace(tzinfo=timezone.utc)
    # Date 头截断到秒，取 +0.5 秒作期望值
    server_ts = server_dt.timestamp() + 0.5
    offset = server_ts - (t1 + t4) / 2.0
    return {"offset_seconds": offset, "delay_seconds": t4 - t1}


# ---- 校验器 ----

class ClockChecker:
    """启动校验一次 + 每日定时校验；状态供健康接口读取。

    config_getter: () -> global 配置 dict（读 clock_check 子项）。
    alert_fn: async (suggestion: str) -> bool，告警 fan-out（可为 None）。
    ntp_query / https_query 可注入，便于测试 mock 网络。
    """

    def __init__(self, config_getter: Callable[[], dict[str, Any]],
                 alert_fn: Callable[[str], Awaitable[bool]] | None = None,
                 *, ntp_query=None, https_query=None,
                 now_fn: Callable[[], float] = time.time) -> None:
        self._config_getter = config_getter
        self._alert_fn = alert_fn
        self._ntp_query = ntp_query or query_ntp_server
        self._https_query = https_query or query_https_date
        self._now_fn = now_fn
        self._state: dict[str, Any] = {
            "status": "unknown",  # ok / drift / unknown
            "offset_seconds": None,
            "source": None,       # ntp:<server> / https:<url>
            "checked_at": None,
            "threshold_seconds": DEFAULT_THRESHOLD_SECONDS,
            "hint": HINT,
        }
        self._last_alert_date: str | None = None

    def _cfg(self) -> dict[str, Any]:
        try:
            settings = self._config_getter() or {}
        except Exception:  # noqa: BLE001 - 配置读失败用默认，不阻塞
            settings = {}
        cfg = settings.get("clock_check") or {}
        return cfg if isinstance(cfg, dict) else {}

    def status(self) -> dict[str, Any]:
        return dict(self._state)

    async def check_once(self) -> dict[str, Any]:
        cfg = self._cfg()
        threshold = float(cfg.get("threshold_seconds")
                          or DEFAULT_THRESHOLD_SECONDS)
        timeout = min(float(cfg.get("timeout_seconds")
                            or DEFAULT_TIMEOUT_SECONDS), 10.0)
        servers = [str(s) for s in (cfg.get("ntp_servers")
                                    or DEFAULT_NTP_SERVERS) if s]
        urls = [str(u) for u in (cfg.get("https_urls")
                                 or DEFAULT_HTTPS_URLS) if u]
        result: dict[str, float] | None = None
        source: str | None = None
        errors: list[str] = []
        for server in servers:
            try:
                result = await asyncio.to_thread(
                    self._ntp_query, server, timeout)
                source = f"ntp:{server}"
                break
            except Exception as exc:  # noqa: BLE001 - 逐台尝试，全失败再回退
                errors.append(f"{server}: {exc}")
        if result is None:
            for url in urls:
                try:
                    result = await self._https_query(url, timeout)
                    source = f"https:{url}"
                    break
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{url}: {exc}")
        checked_at = datetime.fromtimestamp(
            self._now_fn(), tz=timezone.utc).isoformat()
        if result is None:
            self._state = {
                "status": "unknown", "offset_seconds": None,
                "source": None, "checked_at": checked_at,
                "threshold_seconds": threshold, "hint": HINT,
                "errors": errors[:5],
            }
            logger.warning("clock_check.unknown", errors=errors[:5],
                           hint=HINT)
            return self.status()
        offset = float(result["offset_seconds"])
        status = "drift" if abs(offset) > threshold else "ok"
        self._state = {
            "status": status,
            "offset_seconds": round(offset, 3),
            "source": source,
            "checked_at": checked_at,
            "threshold_seconds": threshold,
            "hint": HINT,
        }
        if status == "drift":
            logger.warning(
                "clock_check.drift", offset_seconds=round(offset, 3),
                threshold_seconds=threshold, source=source, hint=HINT)
            await self._maybe_alert(offset, threshold, source)
        else:
            logger.info("clock_check.ok",
                        offset_seconds=round(offset, 3), source=source)
            self._last_alert_date = None  # 恢复正常后再次异常可重新告警
        return self.status()

    async def _maybe_alert(self, offset: float, threshold: float,
                           source: str | None) -> None:
        """同一异常状态每日最多一条告警。"""
        if self._alert_fn is None:
            return
        today = datetime.fromtimestamp(self._now_fn()).strftime("%Y-%m-%d")
        if self._last_alert_date == today:
            return
        direction = "慢" if offset > 0 else "快"
        suggestion = (
            f"宿主机时钟偏差 {abs(offset):.0f} 秒（本地比网络时间{direction}，"
            f"阈值 {threshold:.0f} 秒，来源 {source}）。{HINT}")
        try:
            sent = await self._alert_fn(suggestion)
        except Exception:  # noqa: BLE001 - 告警失败不拖垮校验
            logger.exception("clock_check.alert_failed")
            return
        if sent:
            self._last_alert_date = today

    async def run(self) -> None:
        """启动立即校验一次，之后按配置间隔（默认每日）校验。"""
        while True:
            cfg = self._cfg()
            if cfg.get("enabled", True):
                try:
                    await self.check_once()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 校验失败不拖垮主循环
                    logger.exception("clock_check.failed")
            interval = float(cfg.get("interval_seconds")
                             or DEFAULT_INTERVAL_SECONDS)
            await asyncio.sleep(max(interval, 60.0))
