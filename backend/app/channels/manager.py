from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import structlog

from app.channels.dispatcher import ChannelDispatcher
from app.channels.feishu import FeishuAdapter
from app.channels.qq import QQAdapter
from app.channels.wecom import WeComAdapter
from app.channels.weixin_claw import (
    DEFAULT_BASE_URL as WEIXIN_CLAW_BASE_URL,
    MAX_QR_REFRESH,
    WeixinClawAdapter,
    WeixinClawClient,
)

logger = structlog.get_logger(__name__)

FEISHU_KEY = "channels.feishu"
QQ_KEY = "channels.qq"
WECOM_KEY = "channels.wecom"
WEIXIN_CLAW_KEY = "channels.weixin_claw"
ASR_KEY = "channels.asr"

# 实例名规则：feishu / feishu_2 …（第一个应用沿用旧名，兼容存量绑定数据）
FEISHU_NAME = re.compile(r"feishu(?:_\d+)?")
# 各渠道实例名规则与配置键：名字跟随行保存，绑定数据按实例名路由
CHANNEL_KINDS: dict[str, dict[str, Any]] = {
    "feishu": {"key": FEISHU_KEY, "name_re": FEISHU_NAME},
    "qq": {"key": QQ_KEY, "name_re": re.compile(r"qq(?:_\d+)?")},
    "wecom": {"key": WECOM_KEY, "name_re": re.compile(r"wecom(?:_\d+)?")},
    "weixin_claw": {
        "key": WEIXIN_CLAW_KEY,
        "name_re": re.compile(r"weixin_claw(?:_\d+)?"),
    },
}


def feishu_instances(raw: Any) -> list[dict[str, Any]]:
    """channels.feishu 的存量是单应用 dict，新格式是实例列表，这里统一成列表。"""
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def channel_instances(raw: Any) -> list[dict[str, Any]]:
    """各渠道实例配置统一成列表（单 dict 兼容存量）。"""
    return feishu_instances(raw)


def _kind_name(kind: str, index: int) -> str:
    return kind if index == 1 else f"{kind}_{index}"


def _kind_instance_name(kind: str, cfg: dict[str, Any], index: int) -> str:
    name = str(cfg.get("name") or "").strip()
    pattern = CHANNEL_KINDS[kind]["name_re"]
    return name if pattern.fullmatch(name) else _kind_name(kind, index)


class ChannelManager:
    """按配置装配适配器，并把它们挂在 dispatcher 上。

    配置改动（/api/channels）后调用 apply() 热重启，不需要重启进程。
    """

    def __init__(self, *, config, session_factory, chat_service, proposals) -> None:
        self._config = config
        self._session_factory = session_factory
        self._chat = chat_service
        self._proposals = proposals
        self.dispatcher = ChannelDispatcher(
            session_factory=session_factory,
            chat_service=chat_service,
            proposals=proposals,
            config=config,
        )
        self._wire_label_resolver()
        self._tasks: list[asyncio.Task] = []
        self._generation = 0
        # 热重启串行化：stop 旧适配器（线程/事件循环收尾）与 start 新适配器
        # 之间必须互斥。若两次 apply 交叠，新线程可能在新事件循环就绪前抓到
        # 正在被旧线程 teardown 的循环，触发 lark-oapi 的
        # "This event loop is already running"（表现为「连接异常」）。
        self._apply_lock = asyncio.Lock()
        # 微信 ClawBot 扫码登录进行中状态：instance name -> 状态 dict
        self._weixin_logins: dict[str, dict[str, Any]] = {}
        self._weixin_login_tasks: dict[str, asyncio.Task] = {}

    def _wire_label_resolver(self) -> None:
        """把「飞书渠道 → 可读名称」解析器接到 ChatService，供会话列表展示来源。

        展示优先级：渠道备注名(remark) > 飞书群名(API) > 渠道实例名(feishu_2)，
        绝不回退成 chat_id 这类对用户不直观的标识。
        """

        async def _resolve(channel: str, channel_ref: str) -> str | None:
            kind = next((k for k in CHANNEL_KINDS
                         if channel == k or channel.startswith(f"{k}_")), None)
            if kind is None:
                return None
            # 优先：渠道实例的备注名（用户在配置里起的名字，如「客厅群」）
            for index, cfg in enumerate(
                channel_instances(self._config.get(CHANNEL_KINDS[kind]["key"])),
                start=1,
            ):
                if _kind_instance_name(kind, cfg, index) == channel:
                    remark = str(cfg.get("remark") or "").strip()
                    if remark:
                        return remark
                    break
            # 没有备注名时：飞书群名（API，带 TTL 缓存；失败/无名称则用实例名）
            if channel_ref:
                adapter = self.dispatcher.adapters().get(channel)
                if adapter is not None:
                    name = await adapter.chat_name(channel_ref)
                    if name:
                        return name
            # 最后回退到实例名本身（feishu / feishu_2 …），直观且不占空间
            return channel

        self._chat.set_channel_label_resolver(_resolve)

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        await self.dispatcher.start()
        await self.apply()

    async def stop(self) -> None:
        async with self._apply_lock:
            await self._stop_adapters()
        await self.dispatcher.stop()

    async def apply(self) -> dict[str, Any]:
        """按当前配置重建适配器（先停旧的，再起新的）。

        全程持锁串行化：并发触发（如 ASR 保存与手动 reload 同时进来）不会让
        两次重建的线程/事件循环收尾与新建交叠，从根上消除 lark-oapi 的
        "This event loop is already running" 竞态。
        """
        async with self._apply_lock:
            self._generation += 1
            generation = self._generation
            await self._stop_adapters()
            adapters: list = []
            transcriber = self._build_transcriber()
            for index, cfg in enumerate(
                feishu_instances(self._config.get(FEISHU_KEY)), start=1
            ):
                if not cfg.get("enabled") or not str(cfg.get("app_id") or "").strip():
                    continue
                adapters.append(
                    FeishuAdapter(
                        name=_instance_name(cfg, index),
                        app_id=str(cfg.get("app_id") or ""),
                        app_secret=str(cfg.get("app_secret") or ""),
                        dispatcher=self.dispatcher,
                        transcriber=transcriber,
                    )
                )
            for index, cfg in enumerate(
                channel_instances(self._config.get(QQ_KEY)), start=1
            ):
                if not cfg.get("enabled") or not str(cfg.get("app_id") or "").strip():
                    continue
                adapters.append(QQAdapter(
                    name=_kind_instance_name("qq", cfg, index),
                    app_id=str(cfg.get("app_id") or ""),
                    app_secret=str(cfg.get("app_secret") or ""),
                    dispatcher=self.dispatcher,
                ))
            for index, cfg in enumerate(
                channel_instances(self._config.get(WECOM_KEY)), start=1
            ):
                if not cfg.get("enabled"):
                    continue
                adapters.append(WeComAdapter(
                    name=_kind_instance_name("wecom", cfg, index),
                    dispatcher=self.dispatcher,
                    corpid=str(cfg.get("corpid") or ""),
                    corpsecret=str(cfg.get("corpsecret") or ""),
                    agent_id=str(cfg.get("agent_id") or ""),
                    callback_token=str(cfg.get("callback_token") or ""),
                    encoding_aes_key=str(cfg.get("encoding_aes_key") or ""),
                    webhook_url=str(cfg.get("webhook_url") or ""),
                ))
            for index, cfg in enumerate(
                channel_instances(self._config.get(WEIXIN_CLAW_KEY)), start=1
            ):
                if not cfg.get("enabled"):
                    continue
                adapters.append(WeixinClawAdapter(
                    name=_kind_instance_name("weixin_claw", cfg, index),
                    dispatcher=self.dispatcher,
                    bot_token=str(cfg.get("bot_token") or ""),
                    base_url=str(cfg.get("base_url") or WEIXIN_CLAW_BASE_URL),
                    get_updates_buf=str(cfg.get("get_updates_buf") or ""),
                    context_tokens=dict(cfg.get("context_tokens") or {}),
                    persist=self._persist_weixin_state,
                ))

            for adapter in adapters:
                self.dispatcher.register(adapter)
                self._tasks.append(
                    asyncio.create_task(
                        self._start_adapter(adapter, generation),
                        name=f"channel-start-{adapter.name}-{generation}",
                    )
                )
            logger.info(
                "channel.manager.apply",
                generation=generation,
                adapters=[a.name for a in adapters],
            )
            return self.status()

    async def _start_adapter(self, adapter, generation: int) -> None:
        try:
            await adapter.start()
        except Exception:  # noqa: BLE001 - 单渠道启动失败不影响其它渠道
            logger.exception("channel.start_failed", channel=adapter.name)
            return
        if generation != self._generation:  # 启动期间配置又变了
            await adapter.stop()
            return
        logger.info("channel.started", channel=adapter.name, status=adapter.status())

    async def _stop_adapters(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        adapters = self.dispatcher.adapters()
        for adapter in adapters.values():
            try:
                await adapter.stop()
            except Exception:  # noqa: BLE001
                logger.exception("channel.stop_failed", channel=adapter.name)
        self.dispatcher.unregister_all()

    # ---------- 状态 ----------

    def _build_transcriber(self):
        """按 channels.asr 配置装配转写器；未启用返回 None（语音降级为提示）。"""
        from app.services.asr import build_transcriber

        try:
            return build_transcriber(self._config.get(ASR_KEY))
        except Exception:  # noqa: BLE001 - 配置坏不能拖垮渠道装配
            logger.exception("channel.asr.build_failed")
            return None

    def asr_status(self) -> dict[str, Any]:
        cfg = dict(self._config.get(ASR_KEY) or {})
        cfg.pop("api_key", None)  # 密钥绝不进状态视图
        transcriber = self._build_transcriber()
        instances = {}
        for name, adapter in self.dispatcher.adapters().items():
            if not name.startswith("feishu"):
                continue
            stat = adapter.status()
            instances[name] = {
                "transcribed": stat.get("transcribed", 0),
                "transcribe_failed": stat.get("transcribe_failed", 0),
                "error": stat.get("asr_error"),
            }
        return {"enabled": transcriber is not None, "config": cfg, "instances": instances}

    def status(self) -> dict[str, Any]:
        instances = self._feishu_instances_view()
        return {
            "feishu": {
                "instances": instances,
                "push_enabled_any": any(item["push_enabled"] for item in instances),
            },
            "qq": {"instances": self._qq_instances_view()},
            "wecom": {"instances": self._wecom_instances_view()},
            "weixin_claw": {"instances": self._weixin_claw_instances_view()},
            "asr": self.asr_status(),
            "dispatcher": self.dispatcher.stats(),
            "channels": [
                adapter.status() for adapter in self.dispatcher.adapters().values()
            ],
            # 未绑定账号的最近来信，管理员照着 open_id 一键绑定
            "pending": self.dispatcher.pending(),
        }

    def _feishu_instances_view(self) -> list[dict[str, Any]]:
        live = {
            adapter.name
            for adapter in self.dispatcher.adapters().values()
            if adapter.name.startswith("feishu")
        }
        views = []
        for index, cfg in enumerate(feishu_instances(self._config.get(FEISHU_KEY)), start=1):
            name = _instance_name(cfg, index)
            views.append(
                {
                    "name": name,
                    "live": name in live,
                    "enabled": bool(cfg.get("enabled")),
                    "app_id": str(cfg.get("app_id") or ""),
                    "app_secret_set": bool(cfg.get("app_secret")),
                    "push_enabled": bool(cfg.get("push_enabled", True)),
                    "remark": str(cfg.get("remark") or ""),
                }
            )
        return views

    def _live_names(self, kind: str) -> set[str]:
        return {
            adapter.name
            for adapter in self.dispatcher.adapters().values()
            if adapter.name == kind or adapter.name.startswith(f"{kind}_")
        }

    def _qq_instances_view(self) -> list[dict[str, Any]]:
        live = self._live_names("qq")
        views = []
        for index, cfg in enumerate(
            channel_instances(self._config.get(QQ_KEY)), start=1
        ):
            name = _kind_instance_name("qq", cfg, index)
            views.append({
                "name": name,
                "live": name in live,
                "enabled": bool(cfg.get("enabled")),
                "app_id": str(cfg.get("app_id") or ""),
                "app_secret_set": bool(cfg.get("app_secret")),
                "push_enabled": bool(cfg.get("push_enabled", True)),
                "remark": str(cfg.get("remark") or ""),
            })
        return views

    def _wecom_instances_view(self) -> list[dict[str, Any]]:
        live = self._live_names("wecom")
        views = []
        for index, cfg in enumerate(
            channel_instances(self._config.get(WECOM_KEY)), start=1
        ):
            name = _kind_instance_name("wecom", cfg, index)
            views.append({
                "name": name,
                "live": name in live,
                "enabled": bool(cfg.get("enabled")),
                "corpid": str(cfg.get("corpid") or ""),
                "corpsecret_set": bool(cfg.get("corpsecret")),
                "agent_id": str(cfg.get("agent_id") or ""),
                "callback_token_set": bool(cfg.get("callback_token")),
                "encoding_aes_key_set": bool(cfg.get("encoding_aes_key")),
                "webhook_url_set": bool(cfg.get("webhook_url")),
                "push_enabled": bool(cfg.get("push_enabled", True)),
                "remark": str(cfg.get("remark") or ""),
                "callback_path": f"/api/channels/wecom/callback/{name}",
            })
        return views

    def _weixin_claw_instances_view(self) -> list[dict[str, Any]]:
        live = self._live_names("weixin_claw")
        adapters = self.dispatcher.adapters()
        views = []
        for index, cfg in enumerate(
            channel_instances(self._config.get(WEIXIN_CLAW_KEY)), start=1
        ):
            name = _kind_instance_name("weixin_claw", cfg, index)
            adapter = adapters.get(name)
            adapter_status = adapter.status() if adapter is not None else {}
            login = self._weixin_logins.get(name) or {}
            views.append({
                "name": name,
                "live": name in live,
                "enabled": bool(cfg.get("enabled")),
                "logged_in": bool(cfg.get("bot_token"))
                and not adapter_status.get("needs_relogin"),
                "needs_relogin": bool(adapter_status.get("needs_relogin"))
                or not bool(cfg.get("bot_token")),
                "ilink_bot_id": str(cfg.get("ilink_bot_id") or ""),
                "ilink_user_id": str(cfg.get("ilink_user_id") or ""),
                "push_enabled": bool(cfg.get("push_enabled", True)),
                "remark": str(cfg.get("remark") or ""),
                "login_state": login.get("state", ""),
                "login_qrcode_url": login.get("qrcode_url", ""),
                "login_message": login.get("message", ""),
            })
        return views

    def configured_instance_names(self) -> set[str]:
        """全部渠道已配置实例名（身份绑定校验用）。"""
        names: set[str] = set()
        for kind, spec in CHANNEL_KINDS.items():
            for index, cfg in enumerate(
                channel_instances(self._config.get(spec["key"])), start=1
            ):
                names.add(_kind_instance_name(kind, cfg, index))
        return names

    async def _persist_weixin_state(self, name: str, updates: dict[str, Any]) -> None:
        """长轮询游标/context_token 持久化（加密配置，不进日志）。"""
        instances = channel_instances(self._config.get(WEIXIN_CLAW_KEY))
        changed = False
        for index, cfg in enumerate(instances, start=1):
            if _kind_instance_name("weixin_claw", cfg, index) == name:
                cfg.update(updates)
                changed = True
        if changed:
            await self._config.set(WEIXIN_CLAW_KEY, instances, encrypted=True)

    # ---------- 微信 ClawBot 扫码登录 ----------

    async def start_weixin_login(self, name: str) -> dict[str, Any]:
        """发起扫码登录：取二维码并后台轮询状态，配置页展示二维码。"""
        instances = channel_instances(self._config.get(WEIXIN_CLAW_KEY))
        target = None
        for index, cfg in enumerate(instances, start=1):
            if _kind_instance_name("weixin_claw", cfg, index) == name:
                target = cfg
                break
        if target is None:
            raise ValueError(f"未配置的微信 ClawBot 实例：{name}")
        existing = self._weixin_login_tasks.get(name)
        if existing is not None and not existing.done():
            return dict(self._weixin_logins.get(name) or {})
        local_tokens = [
            str(cfg.get("bot_token") or "")
            for cfg in instances if cfg.get("bot_token")
        ][:10]
        client = WeixinClawClient()
        try:
            qr = await client.fetch_qrcode(local_tokens)
        finally:
            await client.aclose()
        state = {
            "state": "wait",
            "qrcode": str(qr.get("qrcode") or ""),
            "qrcode_url": str(qr.get("qrcode_img_content") or ""),
            "message": "用手机微信扫描二维码（需已启用微信 ClawBot 插件）",
            "verify_code": "",
            "refresh_count": 1,
            "base_url": WEIXIN_CLAW_BASE_URL,
        }
        self._weixin_logins[name] = state
        self._weixin_login_tasks[name] = asyncio.create_task(
            self._poll_weixin_login(name), name=f"weixin-login-{name}")
        return {k: v for k, v in state.items() if k != "qrcode"}

    def submit_weixin_verify_code(self, name: str, code: str) -> dict[str, Any]:
        state = self._weixin_logins.get(name)
        if state is None:
            raise ValueError("当前没有进行中的扫码登录")
        state["verify_code"] = str(code or "").strip()
        state["state"] = "wait"
        state["message"] = "配对码已提交，等待确认"
        return {k: v for k, v in state.items() if k != "qrcode"}

    async def _poll_weixin_login(self, name: str) -> None:
        state = self._weixin_logins[name]
        client = WeixinClawClient()
        try:
            while True:
                resp = await client.poll_qrcode_status(
                    state["qrcode"], base_url=state["base_url"],
                    verify_code=state.get("verify_code") or "")
                status = str(resp.get("status") or "wait")
                if status == "wait":
                    state["state"] = "wait"
                elif status == "scaned":
                    state["state"] = "scaned"
                    state["message"] = "已扫码，正在验证"
                    state["verify_code"] = ""
                elif status == "need_verifycode":
                    state["state"] = "need_verifycode"
                    state["message"] = "请输入手机微信显示的数字配对码"
                    # 等用户在配置页提交配对码后再继续轮询
                    while not state.get("verify_code"):
                        await asyncio.sleep(1.0)
                elif status in ("expired", "verify_code_blocked"):
                    state["refresh_count"] = int(state.get("refresh_count") or 1) + 1
                    if state["refresh_count"] > MAX_QR_REFRESH:
                        state["state"] = "failed"
                        state["message"] = "二维码多次失效，请稍后重新发起扫码"
                        return
                    qr = await client.fetch_qrcode()
                    state["qrcode"] = str(qr.get("qrcode") or "")
                    state["qrcode_url"] = str(qr.get("qrcode_img_content") or "")
                    state["state"] = "wait"
                    state["verify_code"] = ""
                    state["message"] = "二维码已刷新，请重新扫描"
                elif status == "scaned_but_redirect":
                    host = str(resp.get("redirect_host") or "")
                    if host:
                        state["base_url"] = f"https://{host}"
                elif status == "binded_redirect":
                    state["state"] = "confirmed"
                    state["message"] = "已连接过，无需重复扫码"
                    return
                elif status == "confirmed":
                    bot_token = str(resp.get("bot_token") or "")
                    if not bot_token or not resp.get("ilink_bot_id"):
                        state["state"] = "failed"
                        state["message"] = "登录失败：服务器未返回 bot_token/ilink_bot_id"
                        return
                    await self._save_weixin_credentials(name, resp)
                    state["state"] = "confirmed"
                    state["message"] = "微信 ClawBot 已连接"
                    state["qrcode_url"] = ""
                    await self.apply()
                    return
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            state["state"] = "failed"
            state["message"] = f"扫码登录失败：{type(exc).__name__}: {exc}"[:300]
            logger.warning("weixin_claw.login_failed", channel=name,
                           error=state["message"])
        finally:
            await client.aclose()

    async def _save_weixin_credentials(self, name: str, resp: dict[str, Any]) -> None:
        instances = channel_instances(self._config.get(WEIXIN_CLAW_KEY))
        for index, cfg in enumerate(instances, start=1):
            if _kind_instance_name("weixin_claw", cfg, index) == name:
                cfg["bot_token"] = str(resp.get("bot_token") or "")
                cfg["ilink_bot_id"] = str(resp.get("ilink_bot_id") or "")
                cfg["ilink_user_id"] = str(resp.get("ilink_user_id") or "")
                if resp.get("baseurl"):
                    cfg["base_url"] = str(resp["baseurl"])
                cfg["enabled"] = True
        await self._config.set(WEIXIN_CLAW_KEY, instances, encrypted=True)

    # ---------- 配置写入 ----------

    def asr_config(self) -> dict[str, Any]:
        """channels.asr 的当前配置（含密钥，仅后端内部使用）。"""
        return dict(self._config.get(ASR_KEY) or {})

    async def save_asr_config(self, config: dict[str, Any]) -> None:
        await self._config.set(ASR_KEY, config, encrypted=True)

    async def save_feishu_instances(
        self, instances: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """保存飞书应用列表。

        app_secret 传 None 表示沿用旧值，避免前端回显时误清空；
        实例名按位置固定（第 1 个 = feishu，第 n 个 = feishu_n），
        已绑定到 channel_identity 的名字不因增删应用而错位。
        """
        current = feishu_instances(self._config.get(FEISHU_KEY))
        payload: list[dict[str, Any]] = []
        for index, item in enumerate(instances):
            old = current[index] if index < len(current) else {}
            secret = item.get("app_secret")
            secret = secret.strip() if isinstance(secret, str) else ""
            # 名字跟随行本身：优先沿用提交里的名字，其次旧行的名字，最后按位置补
            name = str(item.get("name") or "").strip()
            if not FEISHU_NAME.fullmatch(name):
                name = str(old.get("name") or "").strip()
            payload.append(
                {
                    "name": name or _feishu_name(index + 1),
                    "enabled": bool(item.get("enabled")),
                    "app_id": str(item.get("app_id") or "").strip(),
                    "app_secret": secret or str(old.get("app_secret") or ""),
                    "push_enabled": bool(item.get("push_enabled", True)),
                    "remark": str(item.get("remark") or ""),
                }
            )
        await self._config.set(FEISHU_KEY, payload, encrypted=True)
        return self._feishu_instances_view()

    async def _save_instances(
        self, kind: str, instances: list[dict[str, Any]],
        fields: list[str], secret_fields: list[str],
        preserve_fields: list[str] | None = None,
    ) -> None:
        """通用实例保存：密钥留空沿用旧值，名字跟随行，preserve 字段不被表单覆盖。"""
        spec = CHANNEL_KINDS[kind]
        current = channel_instances(self._config.get(spec["key"]))
        payload: list[dict[str, Any]] = []
        for index, item in enumerate(instances):
            old = current[index] if index < len(current) else {}
            name = str(item.get("name") or "").strip()
            if not spec["name_re"].fullmatch(name):
                name = str(old.get("name") or "").strip()
            row: dict[str, Any] = {
                "name": name or _kind_name(kind, index + 1),
                "enabled": bool(item.get("enabled")),
                "push_enabled": bool(item.get("push_enabled", True)),
                "remark": str(item.get("remark") or ""),
            }
            for field_name in fields:
                row[field_name] = str(item.get(field_name) or "").strip()
            for field_name in secret_fields:
                secret = item.get(field_name)
                secret = secret.strip() if isinstance(secret, str) else ""
                row[field_name] = secret or str(old.get(field_name) or "")
            for field_name in preserve_fields or []:
                if field_name in old:
                    row[field_name] = old[field_name]
            payload.append(row)
        await self._config.set(spec["key"], payload, encrypted=True)

    async def save_qq_instances(self, instances: list[dict[str, Any]]) -> list[dict[str, Any]]:
        await self._save_instances(
            "qq", instances, fields=["app_id"], secret_fields=["app_secret"])
        return self._qq_instances_view()

    async def save_wecom_instances(self, instances: list[dict[str, Any]]) -> list[dict[str, Any]]:
        await self._save_instances(
            "wecom", instances,
            fields=["corpid", "agent_id"],
            secret_fields=["corpsecret", "callback_token",
                           "encoding_aes_key", "webhook_url"])
        return self._wecom_instances_view()

    async def save_weixin_claw_instances(
        self, instances: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        # bot_token/游标/context_token 由扫码与长轮询维护，表单保存不得覆盖
        await self._save_instances(
            "weixin_claw", instances, fields=[], secret_fields=[],
            preserve_fields=["bot_token", "ilink_bot_id", "ilink_user_id",
                             "base_url", "get_updates_buf", "context_tokens"])
        return self._weixin_claw_instances_view()


def _feishu_name(index: int) -> str:
    return "feishu" if index == 1 else f"feishu_{index}"


def _instance_name(cfg: dict[str, Any], index: int) -> str:
    """实例名跟随配置行保存，增删应用不会让已绑定的渠道名错位；旧行没有名字时按位置补。"""
    name = str(cfg.get("name") or "").strip()
    return name if FEISHU_NAME.fullmatch(name) else _feishu_name(index)


class ChannelNotifier:
    """把提案 / 告警推到已绑定的 IM 渠道，按成员限流。"""

    def __init__(self, *, session_factory, manager: ChannelManager, config) -> None:
        self._session_factory = session_factory
        self._manager = manager
        self._config = config
        self._last_push: dict[int, float] = {}

    async def notify_proposal(self, member, proposal: dict[str, Any]) -> bool:
        if not self._push_allowed(member, "proposal"):
            return False
        from app.channels.render import render_proposal_push

        return await self._fan_out(member, render_proposal_push(proposal))

    async def notify_alert(
        self, member, *, entity_id: str, suggestion: str, risk_level: str = "high"
    ) -> bool:
        if not self._push_allowed(member, "alert"):
            return False
        from app.channels.render import render_alert_push

        return await self._fan_out(
            member,
            render_alert_push(
                entity_id=entity_id, suggestion=suggestion, risk_level=risk_level
            ),
        )

    async def send_to(
        self, channel: str, chat_id: str, message: "OutboundMessage"
    ) -> bool:
        """向指定渠道/会话主动发一条消息（消息来源明确时使用，如定时执行回执）。

        不做成员级 fan-out，直接投递到 (channel, chat_id)；channel 是实例名
        （feishu / feishu_2 …），chat_id 是会话内标识。实际不可用返回 False，不抛错。
        """
        if not channel or not chat_id:
            return False
        adapter = self._manager.dispatcher.adapters().get(channel)
        if adapter is None:
            return False
        return await self._manager.dispatcher._send(channel, chat_id, message)

    async def push_to_member(self, member, message: "OutboundMessage") -> bool:
        """按成员的所有启用渠道 fan-out 推送（接收人明确、来源不限定单渠道时用）。"""
        return await self._fan_out(member, message)

    def _push_allowed(self, member, kind: str) -> bool:
        if not self._config.get("channels.push_enabled", True):
            return False
        key = "channels.notify_min_interval_seconds"
        interval = float(
            self._config.get(
                key,
                self._config.global_settings().get("notify_min_interval_seconds", 300),
            )
        )
        if kind == "alert":
            interval = min(interval, 60.0)
        now = time.monotonic()
        last = self._last_push.get(member.id, 0.0)
        if now - last < interval:
            return False
        self._last_push[member.id] = now
        return True

    async def _fan_out(self, member, message) -> bool:
        from sqlalchemy import select

        from app.db.models import ChannelIdentity

        dispatcher = self._manager.dispatcher
        async with self._session_factory() as session:
            identities = (
                await session.execute(
                    select(ChannelIdentity).where(
                        ChannelIdentity.member_id == member.id,
                        ChannelIdentity.enabled.is_(True),
                    )
                )
            ).scalars().all()
        sent = False
        # identity.channel 是实例名（feishu_2 / qq / weixin_claw …），
        # 推送开关按各渠道实例配置取
        instances: dict[str, dict[str, Any]] = {}
        for kind, spec in CHANNEL_KINDS.items():
            for index, cfg in enumerate(
                channel_instances(self._config.get(spec["key"])), start=1
            ):
                instances[_kind_instance_name(kind, cfg, index)] = cfg
        for identity in identities:
            adapter = dispatcher.adapters().get(identity.channel)
            if adapter is None:
                continue
            cfg = instances.get(identity.channel) or {}
            if not cfg.get("push_enabled", True):
                continue
            if await dispatcher.push(identity.channel, identity.external_id, message):
                sent = True
        # 企业微信群机器人 webhook：群通知通道（只发不收），与成员私聊推送并行
        for name, adapter in dispatcher.adapters().items():
            if not (name == "wecom" or name.startswith("wecom_")):
                continue
            cfg = instances.get(name) or {}
            if not cfg.get("push_enabled", True):
                continue
            send_webhook = getattr(adapter, "send_webhook", None)
            if send_webhook is not None and await send_webhook(message):
                sent = True
        return sent
