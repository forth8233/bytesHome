"""QQ 机器人渠道适配器：QQ 开放平台官方机器人 API。

协议（官方文档，未实测——无真实 AppID/AppSecret 验证）：
- 换 token：POST https://bots.qq.com/app/getAppAccessToken
  {appId, clientSecret} → {access_token, expires_in}，过期前自动刷新；
- 网关：GET https://api.sgroup.qq.com/gateway/bot（Authorization: QQBot <token>）
  → {url, shards, session_start_limit}，WebSocket 连接后收 Hello(op=10)，
  发 Identify(op=2)，心跳 op=1 / ACK op=11，事件 op=0（t=事件名，d=数据）；
- 事件：C2C_MESSAGE_CREATE（私聊）、GROUP_AT_MESSAGE_CREATE（群 @）、
  AT_MESSAGE_CREATE（频道 @）、DIRECT_MESSAGE_CREATE（频道私信）；
- 发消息 REST：私聊 /v2/users/{openid}/messages、群 /v2/groups/{group_openid}/messages、
  频道 /channels/{channel_id}/messages、频道私信 /dms/{guild_id}/messages，
  被动回复带 msg_id + msg_seq。

入站消息统一进 dispatcher：未绑定账号只回绑定提示，不执行任何指令。
提案确认卡片在 QQ 无对应形态，降级为文本（render 的 text 已含
「确认 #编号 / 拒绝 #编号」指令说明）。
凭据只存配置，日志不打印 AppSecret / access_token。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

import httpx
import structlog

from app.channels.base import ChannelAdapter, InboundMessage, OutboundMessage

logger = structlog.get_logger(__name__)

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_BASE = "https://api.sgroup.qq.com"

# intents 位：频道公开消息 / 频道私信 / 群与私聊（GROUP_AND_C2C_EVENT）
INTENT_PUBLIC_GUILD_MESSAGES = 1 << 30
INTENT_DIRECT_MESSAGE = 1 << 12
INTENT_GROUP_AND_C2C = 1 << 25
DEFAULT_INTENTS = (
    INTENT_PUBLIC_GUILD_MESSAGES | INTENT_DIRECT_MESSAGE | INTENT_GROUP_AND_C2C
)

_AT_TAG_RE = re.compile(r"<@!?\d+>\s*")
_SEND_MIN_INTERVAL = 0.35  # 同实例发送限流（秒），避免触发平台频控
_MAX_SEND_ATTEMPTS = 3


def clean_qq_content(content: str) -> str:
    """去掉群/频道 @ 机器人的 <@id> 标签与首尾空白。"""
    return _AT_TAG_RE.sub("", str(content or "")).strip()


def parse_qq_event(name: str, event_type: str, data: dict[str, Any]) -> InboundMessage | None:
    """官方网关事件 → 归一化入站消息；非文本/无关事件返回 None。"""
    if not isinstance(data, dict):
        return None
    content = clean_qq_content(data.get("content") or "")
    if not content:
        return None
    author = data.get("author") or {}
    external_id = str(
        author.get("user_openid") or author.get("member_openid")
        or author.get("id") or ""
    )
    if not external_id or author.get("bot"):
        return None
    if event_type == "C2C_MESSAGE_CREATE":
        chat_id = f"c2c:{external_id}"
    elif event_type == "GROUP_AT_MESSAGE_CREATE":
        group_openid = str(data.get("group_openid") or "")
        if not group_openid:
            return None
        chat_id = f"group:{group_openid}"
    elif event_type == "AT_MESSAGE_CREATE":
        channel_id = str(data.get("channel_id") or "")
        if not channel_id:
            return None
        chat_id = f"channel:{channel_id}"
    elif event_type == "DIRECT_MESSAGE_CREATE":
        guild_id = str(data.get("guild_id") or "")
        if not guild_id:
            return None
        chat_id = f"dm:{guild_id}"
    else:
        return None
    return InboundMessage(
        channel=name,
        external_id=external_id,
        chat_id=chat_id,
        text=content,
        display_name=str(author.get("username") or "")[:64],
        message_id=str(data.get("id") or ""),
        raw={"event_type": event_type},
    )


def send_path_for_chat(chat_id: str) -> str | None:
    """chat_id 编码 → REST 发送路径。"""
    kind, _, target = str(chat_id or "").partition(":")
    if not target:
        # 主动推送时 chat_id 可能是 external_id（私聊 openid）
        return f"/v2/users/{chat_id}/messages" if chat_id else None
    paths = {
        "c2c": f"/v2/users/{target}/messages",
        "group": f"/v2/groups/{target}/messages",
        "channel": f"/channels/{target}/messages",
        "dm": f"/dms/{target}/messages",
    }
    return paths.get(kind)


class QQAdapter(ChannelAdapter):
    """一个 QQ 机器人应用实例：网关长连接收消息，REST 发消息。"""

    def __init__(self, *, name: str, app_id: str, app_secret: str, dispatcher,
                 http_client: httpx.AsyncClient | None = None) -> None:
        self.name = name
        self._app_id = app_id
        self._app_secret = app_secret
        self._dispatcher = dispatcher
        self._http = http_client or httpx.AsyncClient(timeout=15.0)
        self._owns_http = http_client is None
        self._token = ""
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._connected = False
        self._error: str | None = None
        self._seq: int | None = None
        self._session_id = ""
        self._last_msg_id: dict[str, str] = {}
        self._msg_seq: dict[str, int] = {}
        self._send_lock = asyncio.Lock()
        self._last_send_at = 0.0
        self.counters = {"received": 0, "sent": 0, "send_failed": 0, "reconnects": 0}

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name=f"qq-{self.name}")

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._connected = False
        if self._owns_http:
            await self._http.aclose()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": "qq",
            "connected": self._connected,
            "error": self._error,
            **self.counters,
        }

    async def chat_name(self, chat_id: str) -> str | None:
        return None

    # ---------- token ----------

    async def _access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if not force and self._token and time.monotonic() < self._token_expires_at - 60:
                return self._token
            response = await self._http.post(
                TOKEN_URL,
                json={"appId": self._app_id, "clientSecret": self._app_secret},
            )
            response.raise_for_status()
            body = response.json()
            token = str(body.get("access_token") or "")
            if not token:
                raise RuntimeError("QQ getAppAccessToken 未返回 access_token")
            self._token = token
            self._token_expires_at = time.monotonic() + float(
                body.get("expires_in") or 7200)
            return token

    async def _auth_headers(self, *, force_token: bool = False) -> dict[str, str]:
        token = await self._access_token(force=force_token)
        return {"Authorization": f"QQBot {token}",
                "Content-Type": "application/json"}

    # ---------- 网关 ----------

    async def _gateway_url(self) -> str:
        response = await self._http.get(
            f"{API_BASE}/gateway/bot", headers=await self._auth_headers())
        response.raise_for_status()
        url = str((response.json() or {}).get("url") or "")
        if not url:
            raise RuntimeError("QQ gateway/bot 未返回 url")
        return url

    async def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                await self._connect_once()
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 断线重连，错误进状态视图
                self._connected = False
                self._error = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning("qq.gateway_error", channel=self.name,
                               error=self._error)
            if self._stop.is_set():
                break
            self.counters["reconnects"] += 1
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60.0)

    async def _connect_once(self) -> None:
        import websockets

        url = await self._gateway_url()
        token = await self._access_token()
        async with websockets.connect(url, ping_interval=None) as ws:
            heartbeat_interval = 30.0
            heartbeat_task: asyncio.Task | None = None
            try:
                async for raw in ws:
                    frame = json.loads(raw)
                    op = frame.get("op")
                    if frame.get("s") is not None:
                        self._seq = frame["s"]
                    if op == 10:  # Hello
                        heartbeat_interval = float(
                            (frame.get("d") or {}).get("heartbeat_interval") or 30000
                        ) / 1000.0
                        await ws.send(json.dumps({
                            "op": 2,
                            "d": {
                                "token": f"QQBot {token}",
                                "intents": DEFAULT_INTENTS,
                                "shard": [0, 1],
                                "properties": {"$os": "linux",
                                               "$browser": "bytesHome",
                                               "$device": "bytesHome"},
                            },
                        }))
                        heartbeat_task = asyncio.create_task(
                            self._heartbeat(ws, heartbeat_interval))
                    elif op == 0:  # Dispatch
                        event_type = str(frame.get("t") or "")
                        data = frame.get("d") or {}
                        if event_type == "READY":
                            self._session_id = str(data.get("session_id") or "")
                            self._connected = True
                            self._error = None
                            logger.info("qq.connected", channel=self.name)
                            continue
                        self._handle_event(event_type, data)
                    elif op == 7:  # Reconnect
                        return
                    elif op == 9:  # Invalid session
                        self._session_id = ""
                        self._seq = None
                        return
            finally:
                self._connected = False
                if heartbeat_task is not None:
                    heartbeat_task.cancel()

    async def _heartbeat(self, ws, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            await ws.send(json.dumps({"op": 1, "d": self._seq}))

    def _handle_event(self, event_type: str, data: dict[str, Any]) -> None:
        message = parse_qq_event(self.name, event_type, data)
        if message is None:
            return
        self.counters["received"] += 1
        if message.message_id:
            self._last_msg_id[message.chat_id] = message.message_id
            self._msg_seq[message.chat_id] = 0
        self._dispatcher.submit(message)

    # ---------- 发送 ----------

    async def send(self, chat_id: str, message: OutboundMessage) -> bool:
        path = send_path_for_chat(chat_id)
        if path is None or not message.text:
            return False
        payload: dict[str, Any] = {"content": message.text[:4000], "msg_type": 0}
        last_msg_id = self._last_msg_id.get(chat_id)
        if last_msg_id:
            # 被动回复：带入站 msg_id，msg_seq 递增防重
            seq = self._msg_seq.get(chat_id, 0) + 1
            self._msg_seq[chat_id] = seq
            payload["msg_id"] = last_msg_id
            payload["msg_seq"] = seq
        async with self._send_lock:
            wait = _SEND_MIN_INTERVAL - (time.monotonic() - self._last_send_at)
            if wait > 0:
                await asyncio.sleep(wait)
            ok = await self._send_with_retry(path, payload)
            self._last_send_at = time.monotonic()
        if ok:
            self.counters["sent"] += 1
        else:
            self.counters["send_failed"] += 1
        return ok

    async def _send_with_retry(self, path: str, payload: dict[str, Any]) -> bool:
        for attempt in range(1, _MAX_SEND_ATTEMPTS + 1):
            try:
                response = await self._http.post(
                    f"{API_BASE}{path}", json=payload,
                    headers=await self._auth_headers(force_token=attempt > 1
                                                     and attempt == 2))
                if response.status_code < 400:
                    return True
                if response.status_code == 401 and attempt < _MAX_SEND_ATTEMPTS:
                    continue  # token 失效：下一轮强制刷新
                if response.status_code == 429 and attempt < _MAX_SEND_ATTEMPTS:
                    await asyncio.sleep(min(2.0 * attempt, 5.0))
                    continue
                logger.warning("qq.send_failed", channel=self.name,
                               status=response.status_code,
                               body=response.text[:200])
                return False
            except httpx.HTTPError as exc:
                logger.warning("qq.send_error", channel=self.name,
                               error=str(exc)[:200])
                if attempt < _MAX_SEND_ATTEMPTS:
                    await asyncio.sleep(min(1.0 * attempt, 3.0))
        return False
