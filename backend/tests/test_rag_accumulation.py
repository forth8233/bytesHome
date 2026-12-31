"""RagAccumulationService 双闭环积累 + 每日聚合确认入库 的验收测试。

覆盖计划 §验证：
- 对话通道三态：declare 达标入候选 / 未达标跳过 / withdraw 跳过；
- 候选 dedupe：同源同内容频次累加，approved/dismissed 不再累积；
- 每日聚合：空 → False；非空 → 一条 source=rag_accumulation 提案；在库查重排除；防重复提案；
- 提案审批：approve rag 提案只入库不执行动作、候选落定 approved；reject 置 dismissed；
- 普通提案 approve 走原逻辑（回归）：guard + adapter 执行 + 反馈记忆，不干扰常识通道；
- 反馈通道阈值门禁：达阈值入候选，未达阈值不入；
- config 路由：GET 形状 / POST 保存 / 非法时间 422 / 参数钳制。

约定：服务级用例不请求 client / auth_headers（避免 lifespan 启动竞争的后台 accum_task 与共享测试库交互）。
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.agent.proposals import ProposalError, ProposalService
from app.chat.schema import MemoryExtractionItem
from app.db.models import Member, Proposal, RagCandidate, RagKnowledge, UserFeedback
from app.db.session import SessionFactory
from app.llm.embeddings import EmbeddingResult
from app.rag.accumulate import RagAccumulationService, RAG_ACCUMULATION_SOURCE
from app.rag.service import RagService
from app.safety.guard import ActionGuard, action_signature
from app.services.config_service import ConfigService, DEFAULT_RAG_AUTO_ACCUMULATION


# ---------------------------------------------------------------------------
# 本地 stub（照搬 test_rag.py / test_agent.py 约定）
# ---------------------------------------------------------------------------

def _hash_vec(text: str, dim: int = 8) -> list[float]:
    vec = [0.0] * dim
    for pos, ch in enumerate(text):
        vec[(ord(ch) + pos * 11) % dim] += 1.0
    return vec


class FakeEmbedder:
    def __init__(self, dim: int = 8, fail: bool = False) -> None:
        self.dim = dim
        self.fail = fail

    async def embed_one(self, text: str, *, side: str = "query") -> EmbeddingResult:
        if self.fail:
            return EmbeddingResult(ok=False, error="boom")
        return EmbeddingResult(
            ok=True,
            vectors=[_hash_vec(text, self.dim)],
            dim=self.dim,
            provider="minimax",
            model="embo-01",
        )


class _GuardConfigLike:
    def whitelist(self):
        from app.safety.whitelist import WhitelistRules

        return WhitelistRules(
            entity_allow=("light.*", "climate.*"),
            service_allow=("light.turn_on", "climate.set_temperature"),
            param_rules={
                "climate.set_temperature": {"temperature": [16, 30]},
                "light.turn_on": {"brightness_pct": [1, 100]},
            },
        )


class StubProposalConfig:
    def global_settings(self) -> dict:
        return {
            "proposal_timeout_seconds": 900,
            "proposal_dedupe_seconds": 600,
            "feedback_reject_threshold": 2,
            "feedback_cooldown_seconds": 3600,
        }


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))
        return []


class StubMember:
    id = 1
    username = "admin"
    role = "admin"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
async def _clean_accum(created_schema):
    """每个测试独立：FK 安全清空积累相关表（绝不删 Member），复位自动积累配置为关闭态。"""
    async with SessionFactory() as session:
        await session.execute(delete(UserFeedback))
        await session.execute(delete(RagCandidate))
        await session.execute(delete(RagKnowledge))
        await session.execute(delete(Proposal))
        await session.commit()
    # 复位必须无条件执行：lifespan 未跑（纯服务单测）时无 app.state，直接另起
    # ConfigService 写库；已有 app 时同步覆写其缓存（app 缓存可能早于本复位加载）。
    reset_cfg = ConfigService(SessionFactory)
    await reset_cfg.set("rag.auto_accumulation", dict(DEFAULT_RAG_AUTO_ACCUMULATION))
    try:
        from app.main import app

        config = app.state.config_service
    except Exception:  # lifespan 未跑（纯服务单测）时无 app.state
        config = None
    if config is not None:
        await config.set("rag.auto_accumulation", dict(DEFAULT_RAG_AUTO_ACCUMULATION))
    yield


@pytest.fixture()
async def accum_config(created_schema) -> ConfigService:
    config = ConfigService(SessionFactory)
    await config.load()
    return config


async def _enable(config_service: ConfigService, **overrides) -> None:
    config_service._cache.clear()  # noqa: SLF001 - 单测直调缓存复位
    await config_service.set(
        "rag.auto_accumulation",
        dict(DEFAULT_RAG_AUTO_ACCUMULATION) | {"enabled": True} | overrides,
    )


async def _seed_member(role: str = "user") -> Member:
    """FK ON：成员作用域用例需要真实 Member 行（绝不复用测试库既有 admin 行）。"""
    async with SessionFactory() as session:
        row = Member(
            username=f"user-acc-{time.time_ns()}",
            display_name="",
            password_hash="x",
            role=role,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return row


def _make_proposals() -> tuple[ProposalService, FakeAdapter]:
    adapter = FakeAdapter()
    return (
        ProposalService(
            session_factory=SessionFactory,
            config=StubProposalConfig(),
            adapter=adapter,
            guard=ActionGuard(_GuardConfigLike()),
        ),
        adapter,
    )


def _make_accum(config, proposals, rag) -> RagAccumulationService:
    accum = RagAccumulationService(
        session_factory=SessionFactory,
        config=config,
        proposal_service=proposals,
        rag_service=rag,
    )
    proposals.accumulation = accum
    return accum


async def _set_candidate_status(status: str) -> None:
    """同 session 内取出并改状态再提交：对象不能跨 session 直改（detached 不生效）。"""
    async with SessionFactory() as s:
        c = (await s.execute(select(RagCandidate))).scalars().first()
        assert c is not None
        c.status = status
        await s.commit()


async def _pending_rag_proposal() -> Proposal | None:
    async with SessionFactory() as session:
        return (
            (
                await session.execute(
                    select(Proposal).where(Proposal.source == RAG_ACCUMULATION_SOURCE)
                )
            )
            .scalars()
            .first()
        )


async def _first_candidate() -> RagCandidate | None:
    async with SessionFactory() as session:
        return (await session.execute(select(RagCandidate))).scalars().first()


async def _seed_feedback(member_id: int, signature: str, *, count: int) -> None:
    async with SessionFactory() as session:
        session.add(
            UserFeedback(
                member_id=member_id,
                event_type="proposal",
                action_signature=signature,
                decision="approved",
                count=count,
                consecutive_rejects=0,
                last_triggered_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        await session.commit()


async def _count_for(model) -> int:
    async with SessionFactory() as session:
        return len((await session.execute(select(model))).scalars().all())


# ---------------------------------------------------------------------------
# 对话通道：declare 达标入候选 / 未达标跳过 / withdraw 跳过
# ---------------------------------------------------------------------------

async def _chat_item(**overrides) -> MemoryExtractionItem:
    base = dict(
        intent="declare",
        key="家居.客厅干净",
        value="每次做完清洁都把客厅打扫干净",
        value_type="text",
        confidence=0.98,
        scope="member",
    )
    base.update(overrides)
    return MemoryExtractionItem(**base)


async def test_record_from_chat_declare_meets_threshold_creates_candidate(
    accum_config, _clean_accum
):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    member = await _seed_member()
    await acc.record_from_chat(member.id, await _chat_item())

    c = await _first_candidate()
    assert c is not None
    assert c.status == "pending"
    assert c.title == "家居.客厅干净"
    assert c.content == "每次做完清洁都把客厅打扫干净"
    assert c.tags == "家居"
    assert c.source == "chat"
    assert c.frequency == 1
    assert c.confidence == 0.98


async def test_record_from_chat_below_threshold_skipped(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config, chat_min_confidence=0.9)

    await acc.record_from_chat(1, await _chat_item(confidence=0.85))

    assert await _first_candidate() is None


async def test_record_from_chat_withdraw_skipped(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    await acc.record_from_chat(1, await _chat_item(intent="withdraw"))

    assert await _first_candidate() is None


async def test_record_from_chat_disabled_no_candidate(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)

    await acc.record_from_chat(1, await _chat_item())

    assert await _first_candidate() is None


async def test_record_from_chat_member_scope_nullable(accum_config, _clean_accum):
    member = await _seed_member()
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    await acc.record_from_chat(member.id, await _chat_item(scope="home"))

    c = await _first_candidate()
    assert c is not None
    assert c.member_id is None


# ---------------------------------------------------------------------------
# 候选 dedupe：同源同内容频次累加；approved/dismissed 不再累积
# ---------------------------------------------------------------------------

async def test_candidate_dedupe_bumps_frequency(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    member = await _seed_member()
    await acc.record_from_chat(member.id, await _chat_item())
    await acc.record_from_chat(member.id, await _chat_item())
    await acc.record_from_chat(member.id, await _chat_item(confidence=0.99))

    async with SessionFactory() as s:
        rows = (await s.execute(select(RagCandidate))).scalars().all()
    assert len(rows) == 1
    assert rows[0].frequency == 3
    assert rows[0].confidence == 0.99
    assert rows[0].status == "pending"


async def test_candidate_approved_no_longer_bumps(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    member = await _seed_member()
    await acc.record_from_chat(member.id, await _chat_item())
    await _set_candidate_status("approved")

    await acc.record_from_chat(member.id, await _chat_item())

    async with SessionFactory() as s:
        rows = (await s.execute(select(RagCandidate))).scalars().all()
    assert len(rows) == 1
    assert rows[0].frequency == 1


async def test_candidate_dismissed_no_longer_bumps(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    member = await _seed_member()
    await acc.record_from_chat(member.id, await _chat_item())
    await _set_candidate_status("dismissed")

    await acc.record_from_chat(member.id, await _chat_item())

    async with SessionFactory() as s:
        rows = (await s.execute(select(RagCandidate))).scalars().all()
    assert len(rows) == 1
    assert rows[0].frequency == 1
    assert rows[0].status == "dismissed"


# ---------------------------------------------------------------------------
# 每日聚合：空 → False；非空 → source=rag_accumulation 提案；在库排除；防重复提案
# ---------------------------------------------------------------------------

async def test_aggregate_empty_returns_false(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    assert await acc.aggregate_daily() is False

    async with SessionFactory() as s:
        rows = (await s.execute(select(Proposal))).scalars().all()
    assert rows == []


async def test_aggregate_disabled_returns_false(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)
    member = await _seed_member()
    await acc.record_from_chat(member.id, await _chat_item())

    # 关闭状态：候选存在也不聚合
    async def _off():
        accum_config._cache.clear()  # noqa: SLF001
        await accum_config.set("rag.auto_accumulation", dict(DEFAULT_RAG_AUTO_ACCUMULATION))

    await _off()
    assert await acc.aggregate_daily() is False


async def test_aggregate_creates_rag_accumulation_proposal(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)
    member = await _seed_member()
    await acc.record_from_chat(member.id, await _chat_item())
    await acc.record_from_chat(member.id, await _chat_item())
    c = await _first_candidate()
    assert c is not None

    assert await acc.aggregate_daily() is True

    p = await _pending_rag_proposal()
    assert p is not None
    assert p.source == RAG_ACCUMULATION_SOURCE
    assert p.entity_id == ""
    assert p.status == "pending"
    assert p.entity_id == ""
    assert p.member_id is not None  # 归属确认人/候选成员，系统提案限 admin
    actions = json.loads(p.actions_json)
    assert len(actions) == 1
    assert actions[0]["kind"] == "rag_entry"
    assert actions[0]["id"] == c.id
    assert actions[0]["title"] == "家居.客厅干净"
    assert actions[0]["source"] == "chat"
    assert "请确认识别" in p.suggestion or "确认后写入常识库" in p.suggestion
    assert p.expire_at is not None


async def test_aggregate_knowledge_in_library_excluded(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)
    await acc.record_from_chat(None, await _chat_item(scope="home"))
    c = await _first_candidate()
    assert c is not None

    await rag.upsert(
        title=c.title, content=c.content, tags=c.tags, member_id=None, source="manual"
    )

    assert await acc.aggregate_daily() is False
    assert await _pending_rag_proposal() is None


async def test_aggregate_duplicate_pending_proposal_excluded(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    await acc.record_from_chat(None, await _chat_item(scope="home"))
    assert await acc.aggregate_daily() is True
    # 同一候选已进 pending 提案 → 再次聚合不重复提议
    assert await acc.aggregate_daily() is False

    async with SessionFactory() as s:
        rows = (await s.execute(select(Proposal))).scalars().all()
    assert len(rows) == 1


async def test_aggregate_cap_and_sorting(accum_config, _clean_accum):
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config, proposal_cap=1)
    await acc.record_from_chat(None, await _chat_item(key="家居.客厅干净", scope="home"))
    await acc.record_from_chat(None, await _chat_item(key="家居.客房干净", scope="home"))
    await acc.record_from_chat(None, await _chat_item(key="家居.客房干净", scope="home"))

    assert await acc.aggregate_daily() is True

    p = await _pending_rag_proposal()
    assert p is not None
    actions = json.loads(p.actions_json)
    assert len(actions) == 1
    assert actions[0]["title"] == "家居.客房干净"  # 频次 2 > 频次 1


# ---------------------------------------------------------------------------
# approve rag 提案：只入库不执行动作，候选落定 approved
# ---------------------------------------------------------------------------

async def test_approve_rag_accumulation_applies_global_knowledge(accum_config, _clean_accum):
    proposals, adapter = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)
    await acc.record_from_chat(None, await _chat_item(scope="home"))
    assert await acc.aggregate_daily() is True

    p = await _pending_rag_proposal()
    assert p is not None
    updated = await proposals.approve(p.id, StubMember)
    assert updated["status"] == "executed"
    assert updated["source"] == RAG_ACCUMULATION_SOURCE
    assert adapter.calls == []  # 常识提案绝不执行设备动作

    async with SessionFactory() as s:
        rows = (await s.execute(select(RagKnowledge))).scalars().all()
    assert len(rows) == 1
    assert rows[0].source == "auto_chat"
    assert rows[0].member_id is None
    assert rows[0].title == "家居.客厅干净"
    assert rows[0].content == "每次做完清洁都把客厅打扫干净"
    # 候选落定 approved
    cand = await _first_candidate()
    assert cand is not None
    assert cand.status == "approved"


async def test_approve_rag_accumulation_member_private(accum_config, _clean_accum):
    member = await _seed_member()
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)
    await acc.record_from_chat(member.id, await _chat_item(scope="member"))
    assert await acc.aggregate_daily() is True

    p = await _pending_rag_proposal()
    assert p is not None
    await proposals.approve(p.id, StubMember)

    async with SessionFactory() as s:
        rows = (await s.execute(select(RagKnowledge))).scalars().all()
    assert len(rows) == 1
    assert rows[0].member_id == member.id
    assert rows[0].source == "auto_chat"


async def test_approve_rag_accumulation_feedback_scoped_knowledge(accum_config, _clean_accum):
    member = await _seed_member(role="admin")
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config, feedback_accumulate_threshold=1)
    entity_id = "light.room"
    signature = action_signature("light.turn_on", entity_id, {"brightness_pct": 100})
    await _seed_feedback(member.id, signature, count=1)

    # 用普通提案动作触发 feedback 候选（approve 后 maybe_feedback_candidate）
    fed_proposal, _ = await proposals.create(
        entity_id=entity_id,
        event_type="proposal",
        actions=[
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": entity_id,
                "data": {"brightness_pct": 100},
            }
        ],
        thought="test",
        suggestion="打开房间灯",
        risk_level="low",
        risk_source="manual",
        trace_id="fb-test",
        member_id=member.id,
    )
    assert fed_proposal is not None
    await proposals.approve(fed_proposal["id"], member)

    c = await _first_candidate()
    assert c is not None
    assert c.source == "feedback"
    assert c.member_id == member.id
    assert await acc.aggregate_daily() is True

    p = await _pending_rag_proposal()
    assert p is not None
    await proposals.approve(p.id, member)

    async with SessionFactory() as s:
        rows = (await s.execute(select(RagKnowledge))).scalars().all()
    assert len(rows) == 1
    assert rows[0].source == "auto_feedback"
    assert rows[0].member_id == member.id


async def test_reject_rag_accumulation_dismisses_candidate(accum_config, _clean_accum):
    member = await _seed_member()
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)
    await acc.record_from_chat(member.id, await _chat_item(scope="member"))
    assert await acc.aggregate_daily() is True

    p = await _pending_rag_proposal()
    assert p is not None
    updated = await proposals.reject(p.id, member, reason="不需要这条")
    assert updated["status"] == "rejected"

    c = await _first_candidate()
    assert c is not None
    assert c.status == "dismissed"
    assert await _count_for(RagKnowledge) == 0


# ---------------------------------------------------------------------------
# 普通提案 approve 走原逻辑（回归）：guard + adapter 执行 + 反馈记忆
# ---------------------------------------------------------------------------

async def test_normal_approve_still_executes_via_adapter(accum_config, _clean_accum):
    member = await _seed_member(role="admin")
    proposals, adapter = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    _make_accum(accum_config, proposals, rag)
    await _enable(accum_config)

    created, _ = await proposals.create(
        entity_id="light.room",
        event_type="proposal",
        actions=[
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.room",
                "data": {"brightness_pct": 100},
            }
        ],
        thought="test",
        suggestion="打开房间灯",
        risk_level="low",
        risk_source="manual",
        trace_id="normal-test",
        member_id=None,
    )
    assert created is not None

    updated = await proposals.approve(created["id"], member)
    assert updated["status"] == "executed"
    assert adapter.calls == [("light", "turn_on", {"entity_id": "light.room", "brightness_pct": 100})]
    # 普通提案走 guard 后写入反馈记忆，而非候选表
    assert await _count_for(RagCandidate) == 0
    assert await _count_for(RagKnowledge) == 0
    async with SessionFactory() as s:
        fb = (await s.execute(select(UserFeedback))).scalars().all()
    assert len(fb) == 1
    assert fb[0].decision == "approved"


# ---------------------------------------------------------------------------
# 反馈通道：达阈值入候选 / 未达阈值不入
# ---------------------------------------------------------------------------

async def test_feedback_threshold_met_enters_candidate(accum_config, _clean_accum):
    member = await _seed_member(role="admin")
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config, feedback_accumulate_threshold=3)

    entity_id = "light.room"
    signature = action_signature("light.turn_on", entity_id, {"brightness_pct": 100})
    await _seed_feedback(member.id, signature, count=3)

    created, _ = await proposals.create(
        entity_id=entity_id,
        event_type="proposal",
        actions=[
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": entity_id,
                "data": {"brightness_pct": 100},
            }
        ],
        thought="test",
        suggestion="打开房间灯",
        risk_level="low",
        risk_source="manual",
        trace_id="fb-3",
        member_id=member.id,
    )
    assert created is not None
    await proposals.approve(created["id"], member)

    c = await _first_candidate()
    from app.rag.accumulate import _feedback_dedupe_key

    assert c is not None
    assert c.source == "feedback"
    assert c.member_id == member.id
    assert c.frequency == 1
    assert c.dedupe_key == _feedback_dedupe_key(signature)


async def test_feedback_below_threshold_no_candidate(accum_config, _clean_accum):
    member = await _seed_member(role="admin")
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config, feedback_accumulate_threshold=3)

    entity_id = "light.room"
    signature = action_signature("light.turn_on", entity_id, {"brightness_pct": 100})
    # approve 会把 count +1（record_feedback），故此处理想末态 2 < 阈值 3
    await _seed_feedback(member.id, signature, count=1)

    created, _ = await proposals.create(
        entity_id=entity_id,
        event_type="proposal",
        actions=[
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": entity_id,
                "data": {"brightness_pct": 100},
            }
        ],
        thought="test",
        suggestion="打开房间灯",
        risk_level="low",
        risk_source="manual",
        trace_id="fb-2",
        member_id=member.id,
    )
    assert created is not None
    await proposals.approve(created["id"], member)

    assert await _first_candidate() is None


async def test_feedback_disabled_accum_no_candidate(accum_config, _clean_accum):
    member = await _seed_member(role="admin")
    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    # 不 _enable：accumulation 保持默认关闭，验证 enabled 门禁下反馈通道静默

    entity_id = "light.room"
    signature = action_signature("light.turn_on", entity_id, {"brightness_pct": 100})
    await _seed_feedback(member.id, signature, count=1)
    # 再用一条已处理完的普通提案，明示 maybe_feedback_candidate 在关闭时静默
    created, _ = await proposals.create(
        entity_id=entity_id,
        event_type="proposal",
        actions=[
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": entity_id,
                "data": {"brightness_pct": 100},
            }
        ],
        thought="test",
        suggestion="打开房间灯",
        risk_level="low",
        risk_source="manual",
        trace_id="fb-off",
        member_id=member.id,
    )
    assert created is not None
    await proposals.approve(created["id"], member)

    assert await _first_candidate() is None


# ---------------------------------------------------------------------------
# config 路由：GET 形状 / POST 保存 / 非法时间 422 / 参数钳制
# ---------------------------------------------------------------------------

async def test_config_route_get_shape(client, auth_headers):
    resp = client.get("/api/config/rag-auto-accumulation", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"settings", "defaults"}
    assert body["settings"]["enabled"] is False
    assert body["settings"]["daily_time"] == "20:00"
    assert body["settings"]["confirm_member_id"] == ""
    assert body["defaults"]["proposal_cap"] == 10


async def test_config_route_post_saves(client, auth_headers):
    resp = client.post(
        "/api/config/rag-auto-accumulation",
        headers=auth_headers,
        json={
            "enabled": True,
            "daily_time": "22:30",
            "chat_min_confidence": 0.92,
            "feedback_accumulate_threshold": 5,
            "proposal_cap": 15,
            "expire_hours": 48,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["saved"] is True
    assert body["settings"]["enabled"] is True
    assert body["settings"]["daily_time"] == "22:30"
    assert body["settings"]["confirm_member_id"] == ""

    got = client.get("/api/config/rag-auto-accumulation", headers=auth_headers)
    settings = got.json()["settings"]
    assert settings["chat_min_confidence"] == 0.92
    assert settings["proposal_cap"] == 15
    assert settings["expire_hours"] == 48


async def test_config_route_post_bad_time_422(client, auth_headers):
    resp = client.post(
        "/api/config/rag-auto-accumulation",
        headers=auth_headers,
        json={"enabled": True, "daily_time": "25:61"},
    )
    assert resp.status_code == 422


async def test_config_route_post_clamps_values(client, auth_headers):
    resp = client.post(
        "/api/config/rag-auto-accumulation",
        headers=auth_headers,
        json={
            "enabled": True,
            "daily_time": "8:5",
            "chat_min_confidence": 5.0,
            "feedback_accumulate_threshold": 0,
            "proposal_cap": 999,
            "expire_hours": -3,
        },
    )
    assert resp.status_code == 200
    body = resp.json()["settings"]
    assert body["daily_time"] == "08:05"
    assert body["chat_min_confidence"] == 1.0
    assert body["feedback_accumulate_threshold"] == 1
    assert body["proposal_cap"] == 50
    assert body["expire_hours"] == 1


# ---------------------------------------------------------------------------
# run_daily：到点聚合一次（mock 时间），CancelledError 结束循环
# ---------------------------------------------------------------------------

async def test_run_daily_aggregates_at_daily_time(accum_config, _clean_accum):
    import app.rag.accumulate as accumulate_mod

    proposals, _ = _make_proposals()
    rag = RagService(SessionFactory, accum_config, FakeEmbedder())
    acc = _make_accum(accum_config, proposals, rag)
    await _enable(accum_config, daily_time="00:30")
    await acc.record_from_chat(1, await _chat_item())

    from unittest.mock import patch

    async def _cancelled_sleep(_seconds: float):
        raise asyncio.CancelledError

    # _next_moment 返回过去时刻（今天 00:30 已过），到点立即聚合一次；
    # asyncio.sleep 抛 CancelledError 让 while True 干净退出。
    with patch.object(
        accumulate_mod, "_next_moment", return_value=datetime(2020, 1, 1, 0, 30)
    ) as mocked, patch.object(
        accumulate_mod.asyncio, "sleep", side_effect=_cancelled_sleep
    ):
        with pytest.raises(asyncio.CancelledError):
            await acc.run_daily(interval_seconds=0.1)

    mocked.assert_called_with(0, 30)

    p = await _pending_rag_proposal()
    assert p is not None
    assert p.source == RAG_ACCUMULATION_SOURCE

