"""宿主机时钟偏差校验：SNTP 解析/偏差计算、阈值、回退、告警去重。

全部 mock 网络，不发真实请求。
"""
import struct

import httpx
import pytest

from app.services.clock_check import (
    NTP_EPOCH_OFFSET,
    ClockChecker,
    build_sntp_request,
    parse_sntp_response,
    query_https_date,
)


def _ntp_ts(unix_ts: float) -> bytes:
    seconds = int(unix_ts) + NTP_EPOCH_OFFSET
    fraction = int((unix_ts - int(unix_ts)) * 2**32)
    return struct.pack("!II", seconds & 0xFFFFFFFF, fraction & 0xFFFFFFFF)


def _response(t2: float, t3: float, *, stratum: int = 2,
              mode: int = 4) -> bytes:
    packet = bytearray(48)
    packet[0] = (4 << 3) | mode
    packet[1] = stratum
    packet[32:40] = _ntp_ts(t2)
    packet[40:48] = _ntp_ts(t3)
    return bytes(packet)


def test_build_request_shape():
    packet = build_sntp_request(1_700_000_000.5)
    assert len(packet) == 48
    assert packet[0] & 0b111 == 3  # client mode
    assert (packet[0] >> 3) & 0b111 == 4  # version 4


def test_parse_offset_accounts_for_delay():
    # 本地慢 120 秒：t1=1000 发出，服务器 t2=1120.05 收到、
    # t3=1120.06 发回，本地 t4=1000.11 收到（往返 0.11，处理 0.01）
    result = parse_sntp_response(_response(1120.05, 1120.06),
                                 t1=1000.0, t4=1000.11)
    assert result["offset_seconds"] == pytest.approx(120.0, abs=0.01)
    assert result["delay_seconds"] == pytest.approx(0.10, abs=0.01)


def test_parse_rejects_bad_packets():
    with pytest.raises(ValueError):
        parse_sntp_response(b"\x00" * 10, t1=0, t4=0)
    with pytest.raises(ValueError):  # stratum 0 = 未同步/kiss-o-death
        parse_sntp_response(_response(100.0, 100.0, stratum=0), t1=0, t4=0)
    with pytest.raises(ValueError):  # mode 不是 server
        parse_sntp_response(_response(100.0, 100.0, mode=3), t1=0, t4=0)


def _checker(*, ntp=None, https=None, alerts=None, cfg=None,
             now=1_700_000_000.0):
    async def alert_fn(suggestion):
        alerts.append(suggestion)
        return True

    return ClockChecker(
        lambda: {"clock_check": cfg or {}},
        alert_fn=alert_fn if alerts is not None else None,
        ntp_query=ntp, https_query=https, now_fn=lambda: now)


@pytest.mark.asyncio
async def test_ok_within_threshold_no_alert():
    alerts = []
    checker = _checker(
        ntp=lambda server, timeout: {"offset_seconds": 0.42,
                                     "delay_seconds": 0.03},
        alerts=alerts)
    state = await checker.check_once()
    assert state["status"] == "ok"
    assert state["offset_seconds"] == pytest.approx(0.42)
    assert state["source"].startswith("ntp:")
    assert alerts == []


@pytest.mark.asyncio
async def test_drift_over_threshold_alerts_once_per_day():
    alerts = []
    checker = _checker(
        ntp=lambda server, timeout: {"offset_seconds": 360.0,
                                     "delay_seconds": 0.03},
        alerts=alerts)
    state = await checker.check_once()
    assert state["status"] == "drift"
    assert len(alerts) == 1
    assert "请检查宿主机 NTP 同步" in alerts[0]
    # 同日再查仍异常：不重复轰炸
    await checker.check_once()
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_drift_alerts_again_after_recovery():
    alerts = []
    offsets = iter([360.0, 0.1, 360.0])
    checker = _checker(
        ntp=lambda server, timeout: {"offset_seconds": next(offsets),
                                     "delay_seconds": 0.03},
        alerts=alerts)
    await checker.check_once()
    await checker.check_once()  # 恢复正常，清除去重
    await checker.check_once()
    assert len(alerts) == 2


@pytest.mark.asyncio
async def test_threshold_configurable():
    checker = _checker(
        ntp=lambda server, timeout: {"offset_seconds": 30.0,
                                     "delay_seconds": 0.03},
        cfg={"threshold_seconds": 10.0})
    assert (await checker.check_once())["status"] == "drift"


@pytest.mark.asyncio
async def test_ntp_all_fail_falls_back_to_https():
    def bad_ntp(server, timeout):
        raise OSError("udp blocked")

    async def good_https(url, timeout):
        return {"offset_seconds": -2.0, "delay_seconds": 0.2}

    checker = _checker(ntp=bad_ntp, https=good_https)
    state = await checker.check_once()
    assert state["status"] == "ok"
    assert state["source"].startswith("https:")
    assert state["offset_seconds"] == pytest.approx(-2.0)


@pytest.mark.asyncio
async def test_all_fail_unknown_no_raise_no_alert():
    alerts = []

    def bad_ntp(server, timeout):
        raise OSError("udp blocked")

    async def bad_https(url, timeout):
        raise httpx.ConnectError("no network")

    checker = _checker(ntp=bad_ntp, https=bad_https, alerts=alerts)
    state = await checker.check_once()
    assert state["status"] == "unknown"
    assert state["offset_seconds"] is None
    assert state["errors"]
    assert alerts == []


@pytest.mark.asyncio
async def test_https_date_parsing():
    # 服务器 Date 比本地快 90 秒（本地 now 固定）
    local_now = 1_700_000_000.0
    from email.utils import formatdate

    def handler(request):
        return httpx.Response(
            200, headers={"date": formatdate(local_now + 90, usegmt=True)})

    result = await query_https_date(
        "https://example.invalid", 3.0,
        transport=httpx.MockTransport(handler),
        now_fn=lambda: local_now)
    # Date 截断到秒 +0.5 期望值，偏差约 90.5
    assert result["offset_seconds"] == pytest.approx(90.5, abs=0.01)
