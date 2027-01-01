"""微信 ClawBot 渠道适配器：腾讯官方 iLink 协议直连（不依赖 OpenClaw）。

协议依据 @tencent-weixin/openclaw-weixin 公开源码（v2.4.10，
src/api/api.ts、src/api/types.ts、src/auth/login-qr.ts、
src/monitor/monitor.ts、src/messaging/send.ts），未实测——
无真实微信账号扫码验证。官方只支持私聊、不支持群聊，
这是个人助理通道；需微信 8.0.70+「我→设置→插件」启用微信 ClawBot。

- 扫码登录：POST /ilink/bot/get_bot_qrcode?bot_type=3
  body {local_token_list:[...]} → {qrcode, qrcode_img_content}；
  GET /ilink/bot/get_qrcode_status?qrcode=... 长轮询（约 35 秒），
  status: wait/scaned/confirmed/expired/scaned_but_redirect/
  need_verifycode/verify_code_blocked/binded_redirect；
  confirmed 返回 bot_token / ilink_bot_id / baseurl / ilink_user_id。
- 收消息：POST /ilink/bot/getupdates {get_updates_buf, base_info}
  长轮询（服务端 hold 最长约 35 秒），响应游标 get_updates_buf 推进并持久化；
  errcode/ret = -14 为登录态失效（stale token），停轮询并提示重新扫码。
- 发消息：POST /ilink/bot/sendmessage {msg:{from_user_id:"", to_user_id,
  client_id, message_type:2, message_state:2,
  item_list:[{type:1, text_item:{text}}], context_token}, base_info}；
  回复必须原样带入站消息的 context_token（按用户缓存并持久化）。
- 鉴权头：AuthorizationType: ilink_bot_token、Authorization: Bearer <bot_token>、
  X-WECHAT-UIN: 随机 uint32 十进制字符串的 Base64、
  iLink-App-Id / iLink-App-ClientVersion（0x00MMNNPP 编码）。
- 入站 item 类型：1 文本、2 图片、3 语音（voice_item.text 为微信转写）、
  4 文件、5 视频。语音有转写文本直接进链路；无转写/图片/文件一期降级提示，
  不下载 CDN 媒体（避免未实测的解密链路冒充可用）。

入站消息统一进 dispatcher：未绑定账号只回绑定提示，不执行任何指令。
bot_token / context_token 只存加密配置，日志不打印。
"""

from __future__ import annotations

import asyncio
import base64
import secrets
import time
import uuid
from typing import Any, Awaitable, Callable

import httpx
import structlog

from app.channels.base import ChannelAdapter, InboundMessage, OutboundMessage

logger = structlog.get_logger(__name__)

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
BOT_TYPE = "3"
ILINK_APP_ID = "bot"
# iLink-App-ClientVersion: 0x00MMNNPP，按协议参考实现版本 2.4.10 编码
ILINK_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)
BASE_INFO = {"channel_version": "1.0.0", "bot_agent": "bytesHome/1.0"}
STALE_TOKEN_ERRCODE = -14
LONG_POLL_TIMEOUT = 40.0  # 服务端 hold 约 35 秒，客户端留余量
QR_POLL_TIMEOUT = 40.0
MAX_QR_REFRESH = 3
_SEND_MIN_INTERVAL = 0.35
_MAX_SEND_ATTEMPTS = 3

PersistCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


def random_wechat_uin() -> str:
    """X-WECHAT-UIN：随机 uint32 → 十进制字符串 → Base64。"""
    return base64.b64encode(str(secrets.randbits(32)).encode()).decode()


def build_headers(bot_token: str = "") -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": random_wechat_uin(),
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": ILINK_CLIENT_VERSION,
    }
    if bot_token:
        headers["Authorization"] = f"Bearer {bot_token}"
    return headers


def extract_inbound_text(message: dict[str, Any]) -> tuple[str, str]:
    """入站 WeixinMessage → (文本, 媒体类型)。语音优先用微信转写文本。"""
    for item in message.get("item_list") or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == 1:
            text = str((item.get("text_item") or {}).get("text") or "").strip()
            if text:
                return text, "text"
        elif item_type == 3:
            text = str((item.get("voice_item") or {}).get("text") or "").strip()
            if text:
                return text, "voice_transcribed"
            return "", "voice"
        elif item_type == 2:
            return "", "image"
        elif item_type == 4:
            return "", "file"
        elif item_type == 5:
            return "", "video"
    return "", "unknown"


def parse_inbound(name: str, message: dict[str, Any]) -> InboundMessage | None:
    if not isinstance(message, dict):
        return None
    if message.get("message_type") == 2:  # BOT 自己发的，不回环
        return None
    from_user = str(message.get("from_user_id") or "")
    if not from_user:
        return None
    text, media = extract_inbound_text(message)
    if not text:
        return None
    return InboundMessage(
        channel=name,
        external_id=from_user,
        chat_id=from_user,  # 官方只支持私聊，会话即对方用户
        text=text,
        message_id=str(message.get("message_id") or ""),
        raw={"media": media,
             "context_token_present": bool(message.get("context_token"))},
    )


class WeixinClawClient:
    """iLink HTTP 协议客户端（可注入 http_client 做协议层单测）。"""

    def __init__(self, *, base_url: str = DEFAULT_BASE_URL, bot_token: str = "",
                 http_client: httpx.AsyncClient | None = None) -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.bot_token = bot_token
        self._http = http_client or httpx.AsyncClient(timeout=20.0)
        self._owns_http = http_client is None

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def fetch_qrcode(self, local_token_list: list[str] | None = None) -> dict[str, Any]:
        response = await self._http.post(
            f"{self.base_url}/ilink/bot/get_bot_qrcode",
            params={"bot_type": BOT_TYPE},
            json={"local_token_list": local_token_list or []},
            headers=build_headers(),
        )
        response.raise_for_status()
        return response.json()

    async def poll_qrcode_status(self, qrcode: str, *,
                                 base_url: str | None = None,
                                 verify_code: str = "") -> dict[str, Any]:
        params: dict[str, str] = {"qrcode": qrcode}
        if verify_code:
            params["verify_code"] = verify_code
        base = (base_url or self.base_url).rstrip("/")
        try:
            response = await self._http.get(
                f"{base}/ilink/bot/get_qrcode_status",
                params=params,
                headers=build_headers(),
                timeout=QR_POLL_TIMEOUT,
            )
        except httpx.TimeoutException:
            return {"status": "wait"}
        response.raise_for_status()
        return response.json()

    async def get_updates(self, get_updates_buf: str) -> dict[str, Any]:
        try:
            response = await self._http.post(
                f"{self.base_url}/ilink/bot/getupdates",
                json={"get_updates_buf": get_updates_buf or "",
                      "base_info": BASE_INFO},
                headers=build_headers(self.bot_token),
                timeout=LONG_POLL_TIMEOUT,
            )
        except httpx.TimeoutException:
            # 长轮询客户端超时是正常控制流，返回空响应重试
            return {"ret": 0, "msgs": [], "get_updates_buf": get_updates_buf}
        response.raise_for_status()
        return response.json()

    async def send_text(self, to_user_id: str, text: str,
                        context_token: str = "") -> dict[str, Any]:
        msg: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": f"byteshome-{uuid.uuid4().hex}",
            "message_type": 2,   # BOT
            "message_state": 2,  # FINISH
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        }
        if context_token:
            msg["context_token"] = context_token
        response = await self._http.post(
            f"{self.base_url}/ilink/bot/sendmessage",
            json={"msg": msg, "base_info": BASE_INFO},
            headers=build_headers(self.bot_token),
        )
        response.raise_for_status()
        body = response.json()
        if body.get("ret"):
            raise RuntimeError(
                f"sendmessage ret={body.get('ret')} "
                f"errmsg={str(body.get('errmsg') or '')[:120]}")
        return body

    async def notify_start(self) -> None:
        try:
            await self._http.post(
                f"{self.base_url}/ilink/bot/msg/notifystart",
                json={"base_info": BASE_INFO},
                headers=build_headers(self.bot_token), timeout=10.0)
        except httpx.HTTPError:
            pass

    async def notify_stop(self) -> None:
        try:
            await self._http.post(
                f"{self.base_url}/ilink/bot/msg/notifystop",
                json={"base_info": BASE_INFO},
                headers=build_headers(self.bot_token), timeout=10.0)
        except httpx.HTTPError:
            pass


class WeixinClawAdapter(ChannelAdapter):
    """一个微信 ClawBot 实例：长轮询收私聊，sendmessage 回复。"""

    def __init__(self, *, name: str, dispatcher, bot_token: str = "",
                 base_url: str = DEFAULT_BASE_URL,
                 get_updates_buf: str = "",
                 context_tokens: dict[str, str] | None = None,
                 persist: PersistCallback | None = None,
                 http_client: httpx.AsyncClient | None = None) -> None:
        self.name = name
        self._dispatcher = dispatcher
        self._client = WeixinClawClient(
            base_url=base_url, bot_token=bot_token, http_client=http_client)
        self._buf = get_updates_buf or ""
        self._context_tokens: dict[str, str] = dict(context_tokens or {})
        self._persist = persist
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._connected = False
        self._needs_relogin = not bool(bot_token)
        self._error: str | None = None
        self._send_lock = asyncio.Lock()
        self._last_send_at = 0.0
        self.counters = {"received": 0, "sent": 0, "send_failed": 0,
                         "poll_errors": 0, "media_degraded": 0}

    @property
    def client(self) -> WeixinClawClient:
        return self._client

    async def start(self) -> None:
        if self._task is not None:
            return
        if not self._client.bot_token:
            self._needs_relogin = True
            self._error = "未扫码登录：请在配置页扫码绑定微信 ClawBot"
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name=f"weixin-claw-{self.name}")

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
        await self._client.notify_stop()
        await self._client.aclose()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": "weixin_claw",
            "connected": self._connected,
            "error": self._error,
            "needs_relogin": self._needs_relogin,
            "logged_in": bool(self._client.bot_token) and not self._needs_relogin,
            **self.counters,
        }

    async def chat_name(self, chat_id: str) -> str | None:
        return None

    async def _save_state(self) -> None:
        if self._persist is None:
            return
        try:
            await self._persist(self.name, {
                "get_updates_buf": self._buf,
                "context_tokens": dict(self._context_tokens),
            })
        except Exception:  # noqa: BLE001 - 持久化失败不打断收消息
            logger.exception("weixin_claw.persist_failed", channel=self.name)

    async def _run(self) -> None:
        await self._client.notify_start()
        failures = 0
        while not self._stop.is_set():
            try:
                resp = await self._client.get_updates(self._buf)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 断线退避重连
                failures += 1
                self.counters["poll_errors"] += 1
                self._connected = False
                self._error = f"{type(exc).__name__}: {exc}"[:300]
                logger.warning("weixin_claw.poll_error", channel=self.name,
                               error=self._error, failures=failures)
                await self._sleep(30.0 if failures >= 3 else 2.0)
                if failures >= 3:
                    failures = 0
                continue
            ret = resp.get("ret") or 0
            errcode = resp.get("errcode") or 0
            if ret or errcode:
                if STALE_TOKEN_ERRCODE in (ret, errcode):
                    # 登录态失效：停轮询，状态提示重新扫码，不刷屏重试
                    self._connected = False
                    self._needs_relogin = True
                    self._error = "微信登录态已失效，请在配置页重新扫码绑定"
                    logger.warning("weixin_claw.stale_token", channel=self.name)
                    return
                failures += 1
                self.counters["poll_errors"] += 1
                self._error = (f"getupdates ret={ret} errcode={errcode} "
                               f"{str(resp.get('errmsg') or '')[:120]}")
                await self._sleep(30.0 if failures >= 3 else 2.0)
                if failures >= 3:
                    failures = 0
                continue
            failures = 0
            self._connected = True
            self._needs_relogin = False
            self._error = None
            new_buf = resp.get("get_updates_buf")
            buf_changed = bool(new_buf) and new_buf != self._buf
            if buf_changed:
                self._buf = str(new_buf)
            handled_any = False
            for raw_msg in resp.get("msgs") or []:
                handled_any = True
                await self._handle_inbound(raw_msg)
            if buf_changed or handled_any:
                await self._save_state()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _handle_inbound(self, raw_msg: dict[str, Any]) -> None:
        if not isinstance(raw_msg, dict) or raw_msg.get("message_type") == 2:
            return
        from_user = str(raw_msg.get("from_user_id") or "")
        if not from_user:
            return
        context_token = str(raw_msg.get("context_token") or "")
        if context_token:
            self._context_tokens[from_user] = context_token
        message = parse_inbound(self.name, raw_msg)
        if message is None:
            # 媒体降级：一期不下载 CDN 图片/语音文件，明确提示改发文字
            _text, media = extract_inbound_text(raw_msg)
            if media in ("voice", "image", "file", "video"):
                self.counters["media_degraded"] += 1
                await self.send(from_user, OutboundMessage(
                    text="这类消息我暂时还处理不了，请改发文字；"
                         "语音消息带微信转写文本时可以直接用。"))
            return
        self.counters["received"] += 1
        self._dispatcher.submit(message)

    async def send(self, chat_id: str, message: OutboundMessage) -> bool:
        if not chat_id or not message.text or not self._client.bot_token:
            return False
        context_token = self._context_tokens.get(chat_id, "")
        async with self._send_lock:
            wait = _SEND_MIN_INTERVAL - (time.monotonic() - self._last_send_at)
            if wait > 0:
                await asyncio.sleep(wait)
            ok = False
            for attempt in range(1, _MAX_SEND_ATTEMPTS + 1):
                try:
                    await self._client.send_text(
                        chat_id, message.text[:4000], context_token)
                    ok = True
                    break
                except Exception as exc:  # noqa: BLE001
                    logger.warning("weixin_claw.send_failed", channel=self.name,
                                   error=str(exc)[:200], attempt=attempt)
                    if attempt < _MAX_SEND_ATTEMPTS:
                        await asyncio.sleep(min(1.0 * attempt, 3.0))
            self._last_send_at = time.monotonic()
        if ok:
            self.counters["sent"] += 1
        else:
            self.counters["send_failed"] += 1
        return ok
