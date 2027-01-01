"""企业微信（WeCom）渠道适配器：官方 API，两种模式。

个人微信没有官方 API；非官方 hook/协议库有封号风险，本项目明确不做。
企业微信走官方两条路（均未实测——无真实企业凭据验证）：
1. 群机器人 webhook：只发不收，推送通知/提案提醒到企微群；
2. 自建应用：双向。收消息走回调（需公网可达 URL + Token/EncodingAESKey
   验签解密），发消息走 /cgi-bin/message/send，access_token 缓存刷新。

回调加解密按官方 WXBizMsgCrypt 规范：
EncodingAESKey(43 字符) + "=" base64 解码得 32 字节 AES key，
AES-256-CBC，IV = key 前 16 字节，明文 = 随机 16 字节 + 消息长度
(4 字节大端) + 消息 XML + corpid，PKCS7 填充（块长 32）。
签名 = sha1(sort(token, timestamp, nonce, encrypt) 拼接)。

入站消息统一进 dispatcher：未绑定账号只回绑定提示，不执行任何指令。
凭据只存配置，日志不打印 corpsecret / token / EncodingAESKey。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import struct
import time
import xml.etree.ElementTree as ET
from typing import Any

import httpx
import structlog

from app.channels.base import ChannelAdapter, InboundMessage, OutboundMessage

logger = structlog.get_logger(__name__)

API_BASE = "https://qyapi.weixin.qq.com/cgi-bin"
_SEND_MIN_INTERVAL = 0.35
_MAX_SEND_ATTEMPTS = 3


class WeComCryptoError(Exception):
    pass


def _aes_key(encoding_aes_key: str) -> bytes:
    key = base64.b64decode(str(encoding_aes_key or "") + "=")
    if len(key) != 32:
        raise WeComCryptoError("EncodingAESKey 解码后不是 32 字节")
    return key


def _pkcs7_pad(data: bytes, block: int = 32) -> bytes:
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        raise WeComCryptoError("明文为空")
    pad = data[-1]
    if pad < 1 or pad > 32 or data[-pad:] != bytes([pad]) * pad:
        raise WeComCryptoError("PKCS7 填充校验失败")
    return data[:-pad]


def _aes_cbc_encrypt(key: bytes, plaintext: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return encryptor.update(_pkcs7_pad(plaintext)) + encryptor.finalize()


def _aes_cbc_decrypt(key: bytes, ciphertext: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    return _pkcs7_unpad(decryptor.update(ciphertext) + decryptor.finalize())


def signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    joined = "".join(sorted([str(token), str(timestamp), str(nonce), str(encrypt)]))
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()


def verify_signature(token: str, timestamp: str, nonce: str,
                     encrypt: str, msg_signature: str) -> bool:
    return secrets.compare_digest(
        signature(token, timestamp, nonce, encrypt), str(msg_signature or ""))


def encrypt_message(encoding_aes_key: str, corpid: str, message: str,
                    random_bytes: bytes | None = None) -> str:
    """明文 XML → base64 密文（回调回复/测试向量用）。"""
    key = _aes_key(encoding_aes_key)
    msg = message.encode("utf-8")
    plaintext = (random_bytes or secrets.token_bytes(16)) \
        + struct.pack(">I", len(msg)) + msg + str(corpid).encode("utf-8")
    return base64.b64encode(_aes_cbc_encrypt(key, plaintext)).decode("ascii")


def decrypt_message(encoding_aes_key: str, corpid: str, encrypt_b64: str) -> str:
    """base64 密文 → 明文 XML，并校验尾部 corpid。"""
    key = _aes_key(encoding_aes_key)
    try:
        ciphertext = base64.b64decode(str(encrypt_b64 or ""))
    except Exception as exc:  # noqa: BLE001
        raise WeComCryptoError("密文不是合法 base64") from exc
    plaintext = _aes_cbc_decrypt(key, ciphertext)
    if len(plaintext) < 20:
        raise WeComCryptoError("明文过短")
    msg_len = struct.unpack(">I", plaintext[16:20])[0]
    msg = plaintext[20:20 + msg_len]
    tail = plaintext[20 + msg_len:].decode("utf-8", errors="replace")
    if corpid and tail != corpid:
        raise WeComCryptoError("corpid 校验失败")
    return msg.decode("utf-8")


def parse_callback_xml(xml_text: str) -> dict[str, str]:
    """回调明文 XML → 字段 dict（只取一层文本节点）。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise WeComCryptoError("回调 XML 解析失败") from exc
    return {child.tag: (child.text or "") for child in root}


def extract_encrypt(xml_text: str) -> str:
    fields = parse_callback_xml(xml_text)
    encrypt = fields.get("Encrypt") or ""
    if not encrypt:
        raise WeComCryptoError("回调 XML 缺少 Encrypt 节点")
    return encrypt


class WeComAdapter(ChannelAdapter):
    """一个企业微信实例：自建应用（双向）与/或群机器人 webhook（只发）。"""

    def __init__(self, *, name: str, dispatcher,
                 corpid: str = "", corpsecret: str = "", agent_id: str = "",
                 callback_token: str = "", encoding_aes_key: str = "",
                 webhook_url: str = "",
                 http_client: httpx.AsyncClient | None = None) -> None:
        self.name = name
        self._dispatcher = dispatcher
        self._corpid = corpid
        self._corpsecret = corpsecret
        self._agent_id = agent_id
        self._callback_token = callback_token
        self._encoding_aes_key = encoding_aes_key
        self._webhook_url = webhook_url
        self._http = http_client or httpx.AsyncClient(timeout=15.0)
        self._owns_http = http_client is None
        self._token = ""
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._connected = False
        self._error: str | None = None
        self._send_lock = asyncio.Lock()
        self._last_send_at = 0.0
        self.counters = {"received": 0, "sent": 0, "send_failed": 0,
                         "callback_rejected": 0}

    @property
    def app_enabled(self) -> bool:
        return bool(self._corpid and self._corpsecret and self._agent_id)

    @property
    def webhook_enabled(self) -> bool:
        return bool(self._webhook_url)

    async def start(self) -> None:
        # 自建应用收消息靠回调（被动），群机器人只发；start 只做配置自检，
        # 不主动连企微，避免无凭据时误报连接异常。
        if not self.app_enabled and not self.webhook_enabled:
            self._connected = False
            self._error = "未配置自建应用（corpid/corpsecret/agentid）或群机器人 webhook"
            return
        self._connected = True
        self._error = None

    async def stop(self) -> None:
        self._connected = False
        if self._owns_http:
            await self._http.aclose()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": "wecom",
            "connected": self._connected,
            "error": self._error,
            "app_enabled": self.app_enabled,
            "webhook_enabled": self.webhook_enabled,
            "callback_configured": bool(self._callback_token
                                        and self._encoding_aes_key),
            **self.counters,
        }

    async def chat_name(self, chat_id: str) -> str | None:
        return None

    # ---------- access_token ----------

    async def _access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if not force and self._token and time.monotonic() < self._token_expires_at - 60:
                return self._token
            response = await self._http.get(
                f"{API_BASE}/gettoken",
                params={"corpid": self._corpid, "corpsecret": self._corpsecret},
            )
            response.raise_for_status()
            body = response.json()
            if body.get("errcode"):
                raise RuntimeError(
                    f"WeCom gettoken errcode={body.get('errcode')} "
                    f"{str(body.get('errmsg') or '')[:120]}")
            token = str(body.get("access_token") or "")
            if not token:
                raise RuntimeError("WeCom gettoken 未返回 access_token")
            self._token = token
            self._token_expires_at = time.monotonic() + float(
                body.get("expires_in") or 7200)
            return token

    # ---------- 回调（自建应用收消息） ----------

    def handle_callback_verify(self, *, msg_signature: str, timestamp: str,
                               nonce: str, echostr: str) -> str:
        """GET 回调验证：验签后解密 echostr 并原样返回明文。"""
        if not verify_signature(self._callback_token, timestamp, nonce,
                                echostr, msg_signature):
            self.counters["callback_rejected"] += 1
            raise WeComCryptoError("回调签名校验失败")
        return decrypt_message(self._encoding_aes_key, self._corpid, echostr)

    def handle_callback_message(self, *, msg_signature: str, timestamp: str,
                                nonce: str, body_xml: str) -> str:
        """POST 回调：验签解密 → 入站消息进 dispatcher；返回 "success"。"""
        encrypt = extract_encrypt(body_xml)
        if not verify_signature(self._callback_token, timestamp, nonce,
                                encrypt, msg_signature):
            self.counters["callback_rejected"] += 1
            raise WeComCryptoError("回调签名校验失败")
        plain_xml = decrypt_message(self._encoding_aes_key, self._corpid, encrypt)
        fields = parse_callback_xml(plain_xml)
        if fields.get("MsgType") == "text" and fields.get("Content"):
            external_id = str(fields.get("FromUserName") or "")
            if external_id:
                self.counters["received"] += 1
                self._dispatcher.submit(InboundMessage(
                    channel=self.name,
                    external_id=external_id,
                    chat_id=external_id,  # 自建应用私聊：会话即成员 userid
                    text=str(fields["Content"]).strip(),
                    message_id=str(fields.get("MsgId") or ""),
                    raw={"msg_type": "text"},
                ))
        return "success"

    # ---------- 发送 ----------

    async def send(self, chat_id: str, message: OutboundMessage) -> bool:
        if not message.text:
            return False
        async with self._send_lock:
            wait = _SEND_MIN_INTERVAL - (time.monotonic() - self._last_send_at)
            if wait > 0:
                await asyncio.sleep(wait)
            if self.app_enabled and chat_id:
                ok = await self._send_app_message(chat_id, message.text)
            elif self.webhook_enabled:
                ok = await self._send_webhook(message.text)
            else:
                ok = False
            self._last_send_at = time.monotonic()
        if ok:
            self.counters["sent"] += 1
        else:
            self.counters["send_failed"] += 1
        return ok

    async def send_webhook(self, message: OutboundMessage) -> bool:
        """群机器人推送（通知/提案提醒）；未配置 webhook 返回 False。"""
        if not self.webhook_enabled or not message.text:
            return False
        ok = await self._send_webhook(message.text)
        if ok:
            self.counters["sent"] += 1
        else:
            self.counters["send_failed"] += 1
        return ok

    async def _send_app_message(self, touser: str, text: str) -> bool:
        for attempt in range(1, _MAX_SEND_ATTEMPTS + 1):
            try:
                token = await self._access_token(force=attempt == 2)
                response = await self._http.post(
                    f"{API_BASE}/message/send",
                    params={"access_token": token},
                    json={
                        "touser": touser,
                        "msgtype": "text",
                        "agentid": int(self._agent_id)
                        if str(self._agent_id).isdigit() else self._agent_id,
                        "text": {"content": text[:2048]},
                    },
                )
                body = response.json() if response.content else {}
                errcode = body.get("errcode", 0)
                if response.status_code < 400 and not errcode:
                    return True
                # 40014/42001 token 失效：刷新后重试
                if errcode in (40014, 42001) and attempt < _MAX_SEND_ATTEMPTS:
                    continue
                if response.status_code == 429 and attempt < _MAX_SEND_ATTEMPTS:
                    await asyncio.sleep(min(2.0 * attempt, 5.0))
                    continue
                logger.warning("wecom.send_failed", channel=self.name,
                               errcode=errcode,
                               errmsg=str(body.get("errmsg") or "")[:160])
                return False
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("wecom.send_error", channel=self.name,
                               error=str(exc)[:200])
                if attempt < _MAX_SEND_ATTEMPTS:
                    await asyncio.sleep(min(1.0 * attempt, 3.0))
        return False

    async def _send_webhook(self, text: str) -> bool:
        for attempt in range(1, _MAX_SEND_ATTEMPTS + 1):
            try:
                response = await self._http.post(
                    self._webhook_url,
                    json={"msgtype": "text",
                          "text": {"content": text[:2048]}},
                )
                body = response.json() if response.content else {}
                if response.status_code < 400 and not body.get("errcode"):
                    return True
                if response.status_code == 429 and attempt < _MAX_SEND_ATTEMPTS:
                    await asyncio.sleep(min(2.0 * attempt, 5.0))
                    continue
                logger.warning("wecom.webhook_failed", channel=self.name,
                               errcode=body.get("errcode"),
                               errmsg=str(body.get("errmsg") or "")[:160])
                return False
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("wecom.webhook_error", channel=self.name,
                               error=str(exc)[:200])
                if attempt < _MAX_SEND_ATTEMPTS:
                    await asyncio.sleep(min(1.0 * attempt, 3.0))
        return False
