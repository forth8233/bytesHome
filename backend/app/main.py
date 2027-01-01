import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.agent.auto_policy import AutoPolicyService
from app.agent.context import ContextBuilder
from app.agent.proposals import ProposalService
from app.agent.reasoner import Reasoner
from app.agent.wiring import run_periodic_wiring
from app.api.routers import (
    audit,
    auth,
    auto_policy,
    channels,
    chat,
    config_router,
    events,
    fastpath,
    health,
    household,
    members,
    memories,
    proposals,
    rag,
    scenes,
    spatial,
    sse,
    stats,
    timers,
    voice,
)
from app.channels.manager import ChannelManager, ChannelNotifier
from app.chat.service import ChatService
from app.core.config import app_version, get_settings
from app.core.logging import configure_logging
from app.db.session import SessionFactory, engine, init_db
from app.events.bus import EventBus
from app.events.log_sink import EventLogSink
from app.events.pipeline import EventPipeline
from app.fastpath.engine import FastPathEngine
from app.fastpath.scheduler import ScheduleRunner
from app.ha.adapter import HAAdapter
from app.llm.client import LLMClient
from app.llm.embeddings import EmbedClient
from app.memory.service import run_periodic_decay
from app.memory.space_ingest import SpaceMemorySink
from app.notify.notifier import HANotifier, MultiNotifier
from app.notify.sse import SSEHub
from app.rag.accumulate import RagAccumulationService
from app.rag.service import RagService
from app.safety.guard import ActionGuard
from app.services.bootstrap import bootstrap
from app.services.config_service import ConfigService

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.secret_key_is_default:
        if settings.app_env.lower() in ("prod", "production"):
            raise RuntimeError(
                "APP_SECRET_KEY is still the default value; set a strong "
                "APP_SECRET_KEY before starting in production")
        logger.error("app.secret_key_default",
                     hint="set APP_SECRET_KEY; JWT/encryption derive from it")
    if settings.auto_create_schema:
        await init_db()

    config = ConfigService(SessionFactory)
    await config.load()
    await bootstrap(config)

    adapter = HAAdapter(config, call_timeout_seconds=settings.ha_call_timeout_seconds)
    bus = EventBus()
    await bus.start()
    pipeline = EventPipeline(config, adapter.registry, bus,
                             session_factory=SessionFactory)
    await pipeline.start()
    log_sink = EventLogSink(SessionFactory, bus.subscribe("persist"))
    await log_sink.start()
    space_memory_sink = SpaceMemorySink(
        SessionFactory, bus.subscribe("space_memory"), registry=adapter.registry
    )
    await space_memory_sink.start()
    adapter.event_sink = pipeline.handle
    # on_reconnect 在 start 前赋值（首次连接对账不丢）；通知器就绪后经 app.state 取
    async def _reconcile_early(states):
        from sqlalchemy import select as _select

        from app.agent.watchdog import reconcile_on_reconnect
        from app.db.models import Member as _Member

        notifier = getattr(app.state, "multi_notifier", None)

        async def _notify(entity_id, kind):
            if notifier is None:
                return False
            async with SessionFactory() as _s:
                admin = await _s.scalar(
                    _select(_Member).where(_Member.role == "admin").limit(1))
            if admin is None:
                return False
            return bool(await notifier.notify_alert(
                admin, entity_id=entity_id,
                suggestion=f"重连对账：{kind} 告警仍在持续", risk_level="high"))

        async with SessionFactory() as _session:
            await reconcile_on_reconnect(_session, states, notify=_notify)

    adapter.on_reconnect = _reconcile_early
    await adapter.start()

    sse_hub = SSEHub()
    guard = ActionGuard(config, SessionFactory, state_cache=adapter.cache)
    auto_policy_service = AutoPolicyService(SessionFactory, config=config)
    proposal_service = ProposalService(
        session_factory=SessionFactory,
        config=config,
        adapter=adapter,
        guard=guard,
        sse=sse_hub,
    )
    embed_client = EmbedClient(config)
    rag_service = RagService(
        session_factory=SessionFactory,
        config=config,
        embedder=embed_client,
    )
    builder = ContextBuilder(
        session_factory=SessionFactory,
        cache=adapter.cache,
        registry=adapter.registry,
        rag_service=rag_service,
    )
    fast_path = FastPathEngine(
        session_factory=SessionFactory,
        config=config,
        adapter=adapter,
        guard=guard,
        proposals=proposal_service,
        sse=sse_hub,
    )
    try:
        from app.fastpath.voice_import import seed_pdf_entries

        async with SessionFactory() as _seed_session:
            await seed_pdf_entries(_seed_session)
            await _seed_session.commit()
    except Exception:  # noqa: BLE001 - seed 失败不阻塞启动
        logger.exception("app.lexicon_seed_failed")
    await fast_path.reload()
    chat_service = ChatService(
        session_factory=SessionFactory,
        config=config,
        adapter=adapter,
        guard=guard,
        proposals=proposal_service,
        client=LLMClient(config),
        sse=sse_hub,
        fast_path=fast_path,
        rag_service=rag_service,
        timeout_seconds=settings.chat_timeout_seconds,
        slow_path_limit_per_minute=settings.chat_slow_path_limit_per_minute,
    )
    channel_manager = ChannelManager(
        config=config,
        session_factory=SessionFactory,
        chat_service=chat_service,
        proposals=proposal_service,
    )
    channel_notifier = ChannelNotifier(
        session_factory=SessionFactory, manager=channel_manager, config=config
    )
    # 常识积累：构造需在 channel_notifier 之后（notify_fn），chat_service 已构造改为后注入属性
    accumulation = RagAccumulationService(
        session_factory=SessionFactory,
        config=config,
        proposal_service=proposal_service,
        rag_service=rag_service,
        notify_fn=channel_notifier.notify_proposal,
    )
    proposal_service.accumulation = accumulation
    chat_service._accumulation = accumulation
    reasoner = Reasoner(
        config=config,
        queue=bus.subscribe("reasoner"),
        builder=builder,
        client=LLMClient(config),
        guard=guard,
        proposals=proposal_service,
        session_factory=SessionFactory,
        sse=sse_hub,
        notifier=(multi_notifier := MultiNotifier(HANotifier(config, adapter), channel_notifier)),
        adapter=adapter,
        auto_policy=auto_policy_service,
    )
    proposal_service.notifier = multi_notifier
    proposal_service.context_sink = (
        lambda mid, sid, acts: fast_path.remember_external(mid, sid, acts))
    await reasoner.start()
    await channel_manager.start()
    sweeper = asyncio.create_task(proposal_service.run_sweeper(), name="proposal-sweeper")
    schedule_runner = ScheduleRunner(
        session_factory=SessionFactory,
        adapter=adapter,
        guard=guard,
        channel_notifier=channel_notifier,
    )
    schedule_runner.context_sink = (
        lambda mid, sid, acts: fast_path.remember_external(mid, sid, acts))
    sched_task = asyncio.create_task(schedule_runner.run(), name="scheduled-task-runner")
    decay_task = asyncio.create_task(
        run_periodic_decay(SessionFactory), name="space-profile-decay"
    )
    # 7.6 重启恢复：executing 提案回读判定置 executed/failed，不重发
    try:
        await proposal_service.recover_executing()
    except Exception:  # noqa: BLE001 恢复失败不阻塞启动，审计/日志可见
        logger.exception("proposal.recover_executing_failed")
    # 周期评估含 M1 睡前收尾信号组装与周报定时发送（默认关/影子，失败隔离）
    wiring_task = asyncio.create_task(
        run_periodic_wiring(
            SessionFactory, adapter, config,
            proposal_service=proposal_service, notifier=multi_notifier,
            guard=guard,
            # M5 独立通道：IM 直连（不经 HA）；配置未声明时明示不可用
            independent_channel=channel_notifier,
        ),
        name="proactive-wiring",
    )
    accum_task = asyncio.create_task(accumulation.run_daily(), name="rag-accumulate-daily")
    # 心跳看门狗接线：周期 beat，health 暴露 last_beat/alert_due
    from app.agent.watchdog import Heartbeat

    async def _heartbeat_sender(payload):
        logger.info("app.heartbeat", ts=payload.get("ts"))
        return True

    _m0 = config.global_settings().get("m0") or {}
    heartbeat = Heartbeat(
        _heartbeat_sender,
        interval_seconds=float(_m0.get("heartbeat_interval_seconds", 60)))
    heartbeat._alert_after = float(
        _m0.get("heartbeat_alert_after_seconds", 180))
    heartbeat_task = asyncio.create_task(heartbeat.run(), name="heartbeat")
    from app.services.retention import run_retention_loop

    retention_task = asyncio.create_task(
        run_retention_loop(SessionFactory, config), name="retention-prune")
    # 宿主机时钟偏差校验：启动查一次 + 每日查，只报告不改系统时间；
    # 偏差超阈值走告警 fan-out 给管理员（每日最多一条），不阻塞主链路
    from app.services.clock_check import ClockChecker

    async def _clock_alert(suggestion: str) -> bool:
        from sqlalchemy import select as _select

        from app.db.models import Member as _Member

        async with SessionFactory() as _s:
            admin = await _s.scalar(
                _select(_Member).where(_Member.role == "admin").limit(1))
        if admin is None:
            return False
        return bool(await multi_notifier.notify_alert(
            admin, entity_id="system.clock", suggestion=suggestion,
            risk_level="medium"))

    clock_checker = ClockChecker(config.global_settings,
                                 alert_fn=_clock_alert)
    clock_task = asyncio.create_task(clock_checker.run(),
                                     name="clock-check")

    app.state.config_service = config
    app.state.ha_adapter = adapter
    app.state.event_bus = bus
    app.state.event_pipeline = pipeline
    app.state.event_log_sink = log_sink
    app.state.space_memory_sink = space_memory_sink
    app.state.sse_hub = sse_hub
    app.state.action_guard = guard
    app.state.proposal_service = proposal_service
    app.state.auto_policy_service = auto_policy_service
    app.state.chat_service = chat_service
    app.state.fast_path = fast_path
    app.state.rag_service = rag_service
    app.state.reasoner = reasoner
    app.state.channel_manager = channel_manager
    app.state.schedule_runner = schedule_runner
    app.state.session_factory = SessionFactory
    app.state.multi_notifier = multi_notifier
    app.state.channel_notifier = channel_notifier
    app.state.accumulation_service = accumulation
    app.state.heartbeat = heartbeat
    app.state.clock_checker = clock_checker
    logger.info("app.started", auto_create_schema=settings.auto_create_schema)
    try:
        yield
    finally:
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass
        sched_task.cancel()
        try:
            await sched_task
        except asyncio.CancelledError:
            pass
        decay_task.cancel()
        try:
            await decay_task
        except asyncio.CancelledError:
            pass
        wiring_task.cancel()
        try:
            await wiring_task
        except asyncio.CancelledError:
            pass
        retention_task.cancel()
        try:
            await retention_task
        except asyncio.CancelledError:
            pass
        accum_task.cancel()
        try:
            await accum_task
        except asyncio.CancelledError:
            pass
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        clock_task.cancel()
        try:
            await clock_task
        except asyncio.CancelledError:
            pass
        await channel_manager.stop()
        await reasoner.stop()
        await adapter.stop()
        adapter.event_sink = None
        await pipeline.stop()
        await space_memory_sink.stop()
        await log_sink.stop()
        await bus.stop()
        await engine.dispose()
        logger.info("app.stopped")


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(title="Home Agent", version=app_version(), lifespan=lifespan)

    if settings.cors_origin_list:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origin_list,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid4().hex
        structlog.contextvars.bind_contextvars(
            request_id=request_id, path=request.url.path, method=request.method
        )
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.clear_contextvars()
        response.headers["x-request-id"] = request_id
        return response

    @application.exception_handler(HTTPException)
    async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        message = exc.detail if isinstance(exc.detail, str) else "request failed"
        detail = None if isinstance(exc.detail, str) else exc.detail
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.status_code, "message": message, "detail": detail},
        )

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = ".".join(str(part) for part in (first.get("loc") or ())
                        if part not in ("body", "query", "path"))
        reason = str(first.get("msg") or "validation error")
        message = f"参数校验失败：{loc} {reason}".strip() if loc else f"参数校验失败：{reason}"
        return JSONResponse(
            status_code=422,
            content={"code": 422, "message": message, "detail": errors},
        )

    from sqlalchemy.exc import IntegrityError, OperationalError

    @application.exception_handler(IntegrityError)
    async def integrity_handler(_request: Request, exc: IntegrityError) -> JSONResponse:
        logger.warning("app.integrity_conflict", error=str(exc.orig)[:200])
        return JSONResponse(status_code=409, content={
            "code": 409, "message": "resource conflict", "detail": None})

    @application.exception_handler(OperationalError)
    async def db_busy_handler(_request: Request, exc: OperationalError) -> JSONResponse:
        text = str(exc.orig).lower()
        if "locked" in text or "busy" in text:
            return JSONResponse(status_code=503, content={
                "code": 503, "message": "database busy, retry later",
                "detail": None})
        logger.exception("app.db_operational_error", error=str(exc)[:200])
        return JSONResponse(status_code=500, content={
            "code": 500, "message": "internal server error", "detail": None})

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("app.unhandled_error", error=str(exc))
        return JSONResponse(
            status_code=500, content={"code": 500, "message": "internal server error", "detail": None}
        )

    application.include_router(health.router)
    application.include_router(auth.router)
    application.include_router(members.router)
    application.include_router(config_router.router)
    application.include_router(events.router)
    application.include_router(memories.router)
    application.include_router(memories.habits_router)
    application.include_router(audit.router)
    application.include_router(timers.router)
    application.include_router(chat.router)
    application.include_router(channels.router)
    application.include_router(fastpath.router)
    application.include_router(voice.router)
    application.include_router(scenes.router)
    application.include_router(proposals.router)
    application.include_router(auto_policy.router)
    application.include_router(rag.router)
    application.include_router(sse.router)
    application.include_router(stats.router)
    application.include_router(household.router)
    application.include_router(spatial.router)

    @application.get("/")
    async def root() -> dict[str, str]:
        return {"service": "home-agent", "version": app_version()}

    return application


app = create_app()
