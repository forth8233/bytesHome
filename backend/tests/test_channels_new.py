"""QQ / 企业微信 / 微信 ClawBot 渠道：协议层单测（mock 网关帧/REST/iLink）。

无真实凭据，全部未实测；这里只验证协议组装、状态机与权限约束。
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from app.channels.base import InboundMessage, OutboundMessage
from app.channels.dispatcher import ChannelDispatcher
from app.channels.qq import QQAdapter, parse_qq_event, send_path_for_chat
from app.channels.wecom import (
    WeComAdapter,
    WeComCryptoError,
    decrypt_message,
    encrypt_message,
    signature,
    verify_signature,
)
from app.channels.weixin_claw import (
    WeixinClawAdapter,
    WeixinClawClient,
    build_headers,
    parse_inbound,
    random_wechat_uin,
)


@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch):
    for var in ("http_proxy", "https_proxy", "all_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)


class _Dispatcher:
    def __init__(self):
        self.messages = []

    def submit(self, message):
        self.messages.append(message)
        return True


# ---------------- QQ ----------------

def test_qq_parse_events():
    msg = parse_qq_event("qq", "C2C_MESSAGE_CREATE", {
        "id": "m1", "content": "关客厅灯",
        "author": {"user_openid": "u-openid", "username": "杰"}})
    assert msg.channel == "qq"
    assert msg.external_id == "u-openid"
    assert msg.chat_id == "c2c:u-openid"
    assert msg.text == "关客厅灯"

    msg = parse_qq_event("qq_2", "GROUP_AT_MESSAGE_CREATE", {
        "id": "m2", "content": "<@12345> 空调调到26度",
        "group_openid": "g-openid",
        "author": {"member_openid": "mem-openid"}})
    assert msg.chat_id == "group:g-openid"
    assert msg.external_id == "mem-openid"
    assert msg.text == "空调调到26度"

    # 机器人自己的消息 / 无关事件不入站
    assert parse_qq_event("qq", "C2C_MESSAGE_CREATE", {
        "content": "hi", "author": {"user_openid": "x", "bot": True}}) is None
    assert parse_qq_event("qq", "GUILD_CREATE", {"content": "hi"}) is None
    assert parse_qq_event("qq", "C2C_MESSAGE_CREATE", {
        "content": "  ", "author": {"user_openid": "x"}}) is None


def test_qq_send_paths():
    assert send_path_for_chat("c2c:u1") == "/v2/users/u1/messages"
    assert send_path_for_chat("group:g1") == "/v2/groups/g1/messages"
    assert send_path_for_chat("channel:c1") == "/channels/c1/messages"
    assert send_path_for_chat("dm:guild1") == "/dms/guild1/messages"
    assert send_path_for_chat("u1") == "/v2/users/u1/messages"


@pytest.mark.asyncio
async def test_qq_token_and_send_with_passive_reply():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url),
                      json.loads(request.content or b"{}"),
                      request.headers.get("authorization")))
        if "getAppAccessToken" in str(request.url):
            return httpx.Response(200, json={
                "access_token": "tok-1", "expires_in": 7200})
        return httpx.Response(200, json={"id": "sent-1"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher = _Dispatcher()
    adapter = QQAdapter(name="qq", app_id="app1", app_secret="secret",
                        dispatcher=dispatcher, http_client=http)
    adapter._handle_event("C2C_MESSAGE_CREATE", {
        "id": "in-1", "content": "关灯",
        "author": {"user_openid": "u1"}})
    assert dispatcher.messages[0].text == "关灯"

    ok = await adapter.send("c2c:u1", OutboundMessage(text="已关灯"))
    assert ok is True
    token_call, send_call = calls
    assert token_call[2] == {"appId": "app1", "clientSecret": "secret"}
    assert send_call[1].endswith("/v2/users/u1/messages")
    assert send_call[3] == "QQBot tok-1"
    # 被动回复带入站 msg_id + msg_seq
    assert send_call[2]["msg_id"] == "in-1"
    assert send_call[2]["msg_seq"] == 1
    assert send_call[2]["msg_type"] == 0
    await http.aclose()


@pytest.mark.asyncio
async def test_qq_send_retries_on_429_and_401():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if "getAppAccessToken" in str(request.url):
            return httpx.Response(200, json={
                "access_token": f"tok-{attempts['n']}", "expires_in": 7200})
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(401, json={"message": "token expired"})
        if attempts["n"] == 2:
            return httpx.Response(429, json={"message": "rate limited"})
        return httpx.Response(200, json={"id": "ok"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = QQAdapter(name="qq", app_id="a", app_secret="s",
                        dispatcher=_Dispatcher(), http_client=http)
    # 缩短限流/退避等待
    import app.channels.qq as qq_module
    original_sleep = asyncio.sleep
    qq_module.asyncio.sleep = lambda *_: original_sleep(0)
    try:
        ok = await adapter.send("c2c:u1", OutboundMessage(text="hi"))
    finally:
        qq_module.asyncio.sleep = original_sleep
    assert ok is True
    assert attempts["n"] == 3
    await http.aclose()


# ---------------- 企业微信 ----------------

# 官方示例形态的测试向量（自构造：固定 key/corpid/随机前缀，验证加解密互逆与签名）
_AES_KEY = base64.b64encode(bytes(range(32))).decode().rstrip("=")
assert len(_AES_KEY) == 43


def test_wecom_crypto_roundtrip_and_signature():
    xml = ("<xml><ToUserName>corp1</ToUserName><FromUserName>zhangsan</FromUserName>"
           "<MsgType>text</MsgType><Content>关客厅灯</Content><MsgId>1</MsgId></xml>")
    encrypt = encrypt_message(_AES_KEY, "corp1", xml, random_bytes=b"0123456789abcdef")
    assert decrypt_message(_AES_KEY, "corp1", encrypt) == xml
    with pytest.raises(WeComCryptoError):
        decrypt_message(_AES_KEY, "other-corp", encrypt)

    sig = signature("token123", "1700000000", "nonce1", encrypt)
    assert verify_signature("token123", "1700000000", "nonce1", encrypt, sig)
    assert not verify_signature("token123", "1700000000", "nonce1", encrypt, "bad")


@pytest.mark.asyncio
async def test_wecom_callback_and_send():
    dispatcher = _Dispatcher()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), json.loads(request.content or b"{}")
                      if request.method == "POST" else {}))
        if "gettoken" in str(request.url):
            return httpx.Response(200, json={
                "errcode": 0, "access_token": "wtok", "expires_in": 7200})
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = WeComAdapter(
        name="wecom", dispatcher=dispatcher, corpid="corp1",
        corpsecret="s3cret", agent_id="1000002", callback_token="token123",
        encoding_aes_key=_AES_KEY,
        webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1",
        http_client=http)

    # 回调验证 echostr
    echo_encrypt = encrypt_message(_AES_KEY, "corp1", "echo-plain")
    sig = signature("token123", "1700000000", "n1", echo_encrypt)
    assert adapter.handle_callback_verify(
        msg_signature=sig, timestamp="1700000000", nonce="n1",
        echostr=echo_encrypt) == "echo-plain"
    with pytest.raises(WeComCryptoError):
        adapter.handle_callback_verify(
            msg_signature="bad", timestamp="1700000000", nonce="n1",
            echostr=echo_encrypt)

    # 回调消息解密进 dispatcher
    xml = ("<xml><FromUserName>zhangsan</FromUserName><MsgType>text</MsgType>"
           "<Content>确认 #7</Content><MsgId>9</MsgId></xml>")
    encrypt = encrypt_message(_AES_KEY, "corp1", xml)
    sig = signature("token123", "1700000001", "n2", encrypt)
    result = adapter.handle_callback_message(
        msg_signature=sig, timestamp="1700000001", nonce="n2",
        body_xml=f"<xml><Encrypt>{encrypt}</Encrypt></xml>")
    assert result == "success"
    assert dispatcher.messages[0].external_id == "zhangsan"
    assert dispatcher.messages[0].text == "确认 #7"

    # 自建应用发消息 + 群机器人 webhook
    assert await adapter.send("zhangsan", OutboundMessage(text="已执行")) is True
    assert await adapter.send_webhook(OutboundMessage(text="提案提醒")) is True
    send_call = [c for c in calls if "message/send" in c[0]][0]
    assert send_call[1]["touser"] == "zhangsan"
    assert send_call[1]["agentid"] == 1000002
    webhook_call = [c for c in calls if "webhook/send" in c[0]][0]
    assert webhook_call[1] == {"msgtype": "text", "text": {"content": "提案提醒"}}
    await http.aclose()


# ---------------- 微信 ClawBot ----------------

def test_weixin_headers_and_parse():
    headers = build_headers("bot-token-1")
    assert headers["AuthorizationType"] == "ilink_bot_token"
    assert headers["Authorization"] == "Bearer bot-token-1"
    uin = base64.b64decode(headers["X-WECHAT-UIN"]).decode()
    assert uin.isdigit() and int(uin) < 2**32
    assert base64.b64decode(random_wechat_uin()).decode().isdigit()

    msg = parse_inbound("weixin_claw", {
        "message_type": 1, "from_user_id": "wxid_user", "message_id": 123,
        "context_token": "ctx-1",
        "item_list": [{"type": 1, "text_item": {"text": "关客厅灯"}}]})
    assert msg.external_id == "wxid_user"
    assert msg.chat_id == "wxid_user"
    assert msg.text == "关客厅灯"
    # 语音转写文本可直接用；机器人自己的消息不回环
    msg = parse_inbound("weixin_claw", {
        "message_type": 1, "from_user_id": "u",
        "item_list": [{"type": 3, "voice_item": {"text": "空调26度"}}]})
    assert msg.text == "空调26度"
    assert parse_inbound("weixin_claw", {
        "message_type": 2, "from_user_id": "bot",
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}) is None
    assert parse_inbound("weixin_claw", {
        "message_type": 1, "from_user_id": "u",
        "item_list": [{"type": 2, "image_item": {}}]}) is None


@pytest.mark.asyncio
async def test_weixin_client_qrcode_and_send_context_token():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}") \
            if request.method == "POST" else {}
        calls.append((request.method, str(request.url), body,
                      dict(request.headers)))
        if "get_bot_qrcode" in str(request.url):
            return httpx.Response(200, json={
                "qrcode": "qr-1", "qrcode_img_content": "https://wx.example/qr"})
        if "get_qrcode_status" in str(request.url):
            return httpx.Response(200, json={
                "status": "confirmed", "bot_token": "bt-1",
                "ilink_bot_id": "bot@im.bot", "ilink_user_id": "wxid_me",
                "baseurl": "https://ilinkai.weixin.qq.com"})
        if "sendmessage" in str(request.url):
            return httpx.Response(200, json={"ret": 0, "message_id": 999})
        return httpx.Response(404, json={})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = WeixinClawClient(bot_token="bt-1", http_client=http)
    qr = await client.fetch_qrcode(["old-token"])
    assert qr["qrcode"] == "qr-1"
    assert "bot_type=3" in calls[0][1]
    assert calls[0][2] == {"local_token_list": ["old-token"]}

    status = await client.poll_qrcode_status("qr-1")
    assert status["status"] == "confirmed"
    assert status["bot_token"] == "bt-1"

    await client.send_text("wxid_user", "已关灯", context_token="ctx-abc")
    _method, url, body, headers = calls[-1]
    assert url.endswith("/ilink/bot/sendmessage")
    assert headers["authorizationtype"] == "ilink_bot_token"
    assert headers["authorization"] == "Bearer bt-1"
    assert "x-wechat-uin" in headers
    assert body["msg"]["to_user_id"] == "wxid_user"
    assert body["msg"]["message_type"] == 2
    assert body["msg"]["message_state"] == 2
    assert body["msg"]["item_list"] == [
        {"type": 1, "text_item": {"text": "已关灯"}}]
    # context_token 原样透传
    assert body["msg"]["context_token"] == "ctx-abc"
    assert body["base_info"]["bot_agent"] == "bytesHome/1.0"
    await http.aclose()


@pytest.mark.asyncio
async def test_weixin_long_poll_cursor_and_stale_token():
    polls = []
    persisted = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if "getupdates" in str(request.url):
            polls.append(body["get_updates_buf"])
            if len(polls) == 1:
                return httpx.Response(200, json={
                    "ret": 0, "get_updates_buf": "buf-2",
                    "msgs": [{
                        "message_type": 1, "from_user_id": "wxid_user",
                        "message_id": 1, "context_token": "ctx-1",
                        "item_list": [{"type": 1,
                                       "text_item": {"text": "关灯"}}],
                    }]})
            return httpx.Response(200, json={
                "ret": -14, "errcode": -14, "errmsg": "session timeout"})
        return httpx.Response(200, json={"ret": 0})

    async def persist(name, updates):
        persisted.append((name, updates))

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher = _Dispatcher()
    adapter = WeixinClawAdapter(
        name="weixin_claw", dispatcher=dispatcher, bot_token="bt-1",
        get_updates_buf="buf-1", persist=persist, http_client=http)
    await adapter._run()  # 第二轮 stale token 后应停轮询返回
    assert polls == ["buf-1", "buf-2"]  # 游标推进
    assert dispatcher.messages[0].text == "关灯"
    assert persisted and persisted[0][1]["get_updates_buf"] == "buf-2"
    assert persisted[0][1]["context_tokens"] == {"wxid_user": "ctx-1"}
    status = adapter.status()
    assert status["needs_relogin"] is True
    assert "重新扫码" in status["error"]
    await http.aclose()


@pytest.mark.asyncio
async def test_weixin_login_state_machine(monkeypatch):
    """扫码状态机：wait → need_verifycode → confirmed 落凭据。"""
    from app.channels import manager as manager_module

    class FakeConfig:
        def __init__(self):
            self.store = {
                "channels.weixin_claw": [
                    {"name": "weixin_claw", "enabled": False,
                     "push_enabled": True, "remark": ""}]}

        def get(self, key, default=None):
            return self.store.get(key, default)

        async def set(self, key, value, **kwargs):
            self.store[key] = value

        def global_settings(self):
            return {}

    config = FakeConfig()
    manager = manager_module.ChannelManager.__new__(
        manager_module.ChannelManager)
    manager._config = config
    manager._weixin_logins = {}
    manager._weixin_login_tasks = {}

    statuses = [
        {"status": "wait"},
        {"status": "need_verifycode"},
        {"status": "confirmed", "bot_token": "bt-new",
         "ilink_bot_id": "bot@im.bot", "ilink_user_id": "wxid_me",
         "baseurl": "https://ilinkai.weixin.qq.com"},
    ]

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def fetch_qrcode(self, local_token_list=None):
            return {"qrcode": "qr-1",
                    "qrcode_img_content": "https://wx.example/qr"}

        async def poll_qrcode_status(self, qrcode, base_url=None,
                                     verify_code=""):
            return statuses.pop(0)

        async def aclose(self):
            pass

    monkeypatch.setattr(manager_module, "WeixinClawClient", FakeClient)
    applied = []

    async def fake_apply():
        applied.append(True)
        return {}

    manager.apply = fake_apply
    state = await manager.start_weixin_login("weixin_claw")
    assert state["qrcode_url"] == "https://wx.example/qr"
    assert "qrcode" not in state  # 二维码凭据不回前端

    for _ in range(100):
        if manager._weixin_logins["weixin_claw"]["state"] == "need_verifycode":
            break
        await asyncio.sleep(0.01)
    manager.submit_weixin_verify_code("weixin_claw", "123456")
    await manager._weixin_login_tasks["weixin_claw"]
    assert manager._weixin_logins["weixin_claw"]["state"] == "confirmed"
    saved = config.store["channels.weixin_claw"][0]
    assert saved["bot_token"] == "bt-new"
    assert saved["enabled"] is True
    assert applied == [True]


# ---------------- 未绑定权限约束（新渠道同样受 dispatcher 约束） ----------------

class _StubAdapter:
    def __init__(self, name):
        self.name = name
        self.sent = []

    async def send(self, chat_id, message):
        self.sent.append((chat_id, message.text))
        return True

    def status(self):
        return {"name": self.name, "connected": True}


class _StubConfig:
    def global_settings(self):
        return {"channel_rate_limit_per_minute": 20}


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["qq", "wecom", "weixin_claw"])
async def test_unbound_user_cannot_execute(channel):
    chat_calls = []

    class Chat:
        async def chat(self, *a, **kw):
            chat_calls.append(a)
            return {"reply": "ok", "session_id": 1}

    dispatcher = ChannelDispatcher(
        session_factory=None, chat_service=Chat(), proposals=None,
        config=_StubConfig())
    adapter = _StubAdapter(channel)
    dispatcher.register(adapter)

    async def no_member(msg):
        return None

    dispatcher._resolve_member = no_member
    await dispatcher._process(InboundMessage(
        channel=channel, external_id="stranger", chat_id="c1",
        text="关客厅灯"))
    assert chat_calls == []  # 未绑定绝不进对话/执行链路
    assert adapter.sent and "还没有绑定" in adapter.sent[0][1]
    assert dispatcher.counters["unbound"] == 1
    assert dispatcher.pending()[0]["channel"] == channel
