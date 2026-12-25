"""常识库自动积累 · 本机飞行烟雾（in-process，不走 HTTP/认证）。

目的：在当前 checkout 配置 + 真实 MiniMax embedding + 真实数据目录（agent.db）下，
端到端跑一遍 V2 RAG 自动积累主链路：
    record_from_chat(冒险) -> aggregate_daily() 建「常识积累」提案
    -> apply_approved() 写入 rag_knowledge(source=auto_chat)
    -> search() 语义召回断言命中。

安全：不改任何密码/凭证；config 开关与数据均为事务性写入，可幂等重跑。
说明：脚本直接 import app.*，与 uvicorn 同一套配置/会话工厂，行为即线上行为。

用法：
    cd backend && ./.venv/Scripts/python.exe ../tools/rag_accum_flight_sim.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

# Windows 控制台默认 GBK，structlog/print 输出 ✓/✗/• 会炸；强制 UTF-8 字节层
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from sqlalchemy import delete, select

# 允许以 backend 为 cwd 运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.agent.proposals import ProposalService  # noqa: E402
from app.chat.schema import MemoryExtractionItem  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.models import Member, Proposal, RagCandidate, RagKnowledge  # noqa: E402
from app.db.session import SessionFactory  # noqa: E402
from app.llm.embeddings import EmbedClient  # noqa: E402
from app.rag.accumulate import RagAccumulationService  # noqa: E402
from app.rag.service import RagService  # noqa: E402
from app.services.config_service import ConfigService  # noqa: E402

CHECK_MARK = "✓"
CROSS_MARK = "✗"
PROBE_TITLE = "_flight_probe_"


async def _restore_config(config: ConfigService, embed: dict, accum: dict) -> None:
    try:
        await config.set("llm.embedding", embed, encrypted=True)
        await config.set("rag.auto_accumulation", accum)
    except Exception as exc:  # noqa: BLE001 - 还原失败只记，不上抛
        print(f"  !还原配置失败: {exc!r}")


async def _cleanup() -> tuple[dict[str, list[int]], bool]:
    """移除本次 probe 相关数据：引用 probe 候选的提案、probe 候选、probe 知识条目、flight-sim 成员。"""
    removed: dict[str, list[int]] = {"proposals": [], "candidates": []}
    async with SessionFactory() as s:
        cand_rows = list(
            (
                await s.execute(
                    select(RagCandidate).where(RagCandidate.title.like(f"{PROBE_TITLE}%"))
                )
            ).scalars().all()
        )
        cand_ids = [c.id for c in cand_rows]
        prop_ids: list[int] = []
        if cand_ids:
            rag_props = list(
                (
                    await s.execute(
                        select(Proposal).where(Proposal.source == "rag_accumulation")
                    )
                ).scalars().all()
            )
            for p in rag_props:
                try:
                    items = json.loads(p.actions_json or "[]")
                except (ValueError, TypeError):
                    items = []
                if any(isinstance(a, dict) and a.get("id") in cand_ids for a in items):
                    prop_ids.append(p.id)
            await s.execute(delete(Proposal).where(Proposal.id.in_(prop_ids)))
            await s.execute(delete(RagCandidate).where(RagCandidate.id.in_(cand_ids)))
        await s.execute(
            delete(RagKnowledge).where(RagKnowledge.title.like(f"{PROBE_TITLE}%"))
        )
        member = (
            await s.execute(
                select(Member).where(Member.username == "flight-sim-member").limit(1)
            )
        ).scalars().first()
        member_deleted = member is not None
        if member is not None:
            await s.delete(member)
        await s.commit()
    removed["proposals"] = prop_ids
    removed["candidates"] = cand_ids
    return removed, member_deleted


async def _main() -> int:
    settings = get_settings()
    print(f"[env] db={settings.database_url}")
    print(f"[env] auto_create_schema={settings.auto_create_schema}")
    if "test_agent" in settings.database_url:
        print(f"{CROSS_MARK} 运行目标是测试库，请确保环境变量指向 agent.db")
        return 2

    config = ConfigService(SessionFactory)
    await config.load()
    embed_orig = dict(config.embedding_settings())
    accum_orig = dict(config.rag_accumulation_settings())

    embed_on = dict(embed_orig)
    embed_on["enabled"] = True
    await config.set("llm.embedding", embed_on, encrypted=True)
    accum_on = dict(accum_orig)
    accum_on["enabled"] = True
    accum_on["chat_min_confidence"] = 0.8
    accum_on["proposal_cap"] = 10
    accum_on["expire_hours"] = 24
    await config.set("rag.auto_accumulation", accum_on)
    print("[config] 已临时开启 llm.embedding + rag.auto_accumulation（脚本结束自动还原）")

    try:
        # ---- 0. 幂等清理：只清理本次 probe 相关数据 ----
        removed, _member_deleted = await _cleanup()
        print(
            f"[cleanup] 移除 proposals={removed['proposals']} "
            f"candidates={removed['candidates']} knowledge(probe)"
        )

        # ---- 装配（与 main.py 一致的类，stub adapter/guard/sse）----
        embed_client = EmbedClient(config)
        # 连通性预检：失败立即报错退出，避免空向量静默
        ok, msg = await embed_client.probe()
        print(f"[embed.probe] {msg}")
        if not ok:
            print(f"{CROSS_MARK} embedding 预检失败，中止（不会写入空向量）")
            return 2

        rag_service = RagService(
            session_factory=SessionFactory, config=config, embedder=embed_client
        )
        proposal_service = ProposalService(
            session_factory=SessionFactory,
            config=config,
            adapter=None,
            guard=None,
            sse=None,
        )
        accumulation = RagAccumulationService(
            session_factory=SessionFactory,
            config=config,
            proposal_service=proposal_service,
            rag_service=rag_service,
        )
        proposal_service.accumulation = accumulation
        stats = await rag_service.stats()
        print(
            f"[embed] enabled={stats['enabled']} provider={stats['provider']} "
            f"model={stats['model']} dim(已有)={stats['embedding_dim']}"
        )

        # ---- 1. 对话通道：两条高置信 declare 入池；低置信/withdraw 不入池 ----
        async with SessionFactory() as s:
            bob = (
                await s.execute(
                    select(Member).where(Member.username == "flight-sim-member").limit(1)
                )
            ).scalars().first()
        if bob is None:
            async with SessionFactory() as s:
                bob = Member(
                    username="flight-sim-member",
                    display_name="FlightSim",
                    password_hash="x",
                    role="user",
                )
                s.add(bob)
                await s.commit()
                await s.refresh(bob)
            print(f"[seed] 创建成员 id={bob.id} username={bob.username}")

        items = [
            MemoryExtractionItem(
                intent="declare",
                key=f"{PROBE_TITLE}bedroom_temperature",
                value=f"{PROBE_TITLE}：猫在凌晨 4 点会叫我起床，平常我会起床后给卧室开空调",
                confidence=0.95,
                scope="home",
            ),
            MemoryExtractionItem(
                intent="declare",
                key=f"{PROBE_TITLE}bedtime_routine",
                value=f"{PROBE_TITLE}：睡前我家习惯把客厅灯光调到 30%，然后开启睡眠模式",
                confidence=0.9,
                scope="home",
            ),
            MemoryExtractionItem(  # 低置信：不入池
                intent="declare",
                key=f"{PROBE_TITLE}low_con",
                value=f"{PROBE_TITLE}：忘记关窗",
                confidence=0.5,
                scope="home",
            ),
            MemoryExtractionItem(  # withdraw：不入池
                intent="withdraw",
                key=f"{PROBE_TITLE}undo_routine",
                value=f"{PROBE_TITLE}：取消这个习惯",
                confidence=0.99,
                scope="home",
            ),
        ]
        for item in items:
            await accumulation.record_from_chat(None, item)
        async with SessionFactory() as s:
            probe_cands = list(
                (
                    await s.execute(
                        select(RagCandidate).where(
                            RagCandidate.title.like(f"{PROBE_TITLE}%")
                        )
                    )
                ).scalars().all()
            )
        print(f"[record_from_chat] 入池 probe 候选={len(probe_cands)}（期望 2）")
        if len(probe_cands) != 2:
            print(f"{CROSS_MARK} 期望 2 条高置信 declare 入池，实际 {len(probe_cands)}")
            return 2

        # ---- 2. aggregate_daily：建「常识积累」提案 ----
        created = await accumulation.aggregate_daily()
        print(f"[aggregate_daily] created={created}")
        if not created:
            print(f"{CROSS_MARK} aggregate 未建提案（enabled？在库已排除？无候选？）")
            return 2
        async with SessionFactory() as s:
            props = list(
                (
                    await s.execute(
                        select(Proposal).where(Proposal.source == "rag_accumulation")
                    )
                ).scalars().all()
            )
        prop = props[-1]
        actions = [a for a in json.loads(prop.actions_json or "[]") if isinstance(a, dict)]
        rag_actions = [a for a in actions if a.get("kind") == "rag_entry"]
        print(
            f"[proposal] id={prop.id} status={prop.status} rag_entries={len(rag_actions)} "
            f"expire_at={prop.expire_at.isoformat() if prop.expire_at else None}"
        )
        if prop.status != "pending" or not rag_actions:
            print(f"{CROSS_MARK} 提案未处于 pending 或缺少 rag_entry 动作")
            return 2

        # ---- 3. approve：旁路入库 + 候选落定 approved + 终态 executed ----
        approved = await proposal_service.approve(prop.id, bob)
        print(f"[approve] final status={approved.get('status')}")
        if approved.get("status") != "executed":
            print(f"{CROSS_MARK} approve 未落到 executed，退回")
            return 2
        async with SessionFactory() as s:
            approved_cands = list(
                (
                    await s.execute(
                        select(RagCandidate).where(RagCandidate.status == "approved")
                    )
                ).scalars().all()
            )
            krows = list(
                (
                    await s.execute(
                        select(RagKnowledge).where(
                            RagKnowledge.title.like(f"{PROBE_TITLE}%")
                        )
                    )
                ).scalars().all()
            )
        print(
            f"[approve] candidates(approved)={len(approved_cands)} "
            f"rag_knowledge={len(krows)} sources={[r.source for r in krows]}"
        )
        if not krows or any(r.source != "auto_chat" for r in krows):
            print(f"{CROSS_MARK} rag_knowledge 未出现 source=auto_chat 条目")
            return 2

        # ---- 4. 语义召回 ----
        hits = await rag_service.search(
            "猫在凌晨叫醒我，我要起床去开卧室空调",
            top_k=3,
            min_score=0.0,
        )
        probe_hits = [h for h in hits if h["title"].startswith(PROBE_TITLE)]
        print(
            f"[search] probe 命中={len(probe_hits)} -> "
            + str([(h["title"], h.get("score")) for h in probe_hits])
        )
        if not probe_hits:
            print(f"{CROSS_MARK} 语义召回未命中 probe 条目（embedding 未生效？）")
            return 2

        # ---- 5. 幂等：候选已 approved，二次聚合不应再建提案 ----
        second = await accumulation.aggregate_daily()
        print(f"[aggregate_daily.2] created={second}（期望 False）")
        if second:
            print(f"{CROSS_MARK} 二次聚合不应再建提案")
            return 2

        print(
            f"\n{CHECK_MARK} PASS 全链路过：record_from_chat -> aggregate_daily "
            "-> approve -> rag_knowledge(auto_chat) -> search 命中"
        )
        return 0
    finally:
        await _restore_config(config, embed_orig, accum_orig)
        print("[config] 已还原 llm.embedding + rag.auto_accumulation（写入 DB）")


def main() -> int:
    cleanup_only = "--cleanup-only" in sys.argv[1:]
    try:
        if cleanup_only:
            async def _only_cleanup() -> int:
                settings = get_settings()
                if "test_agent" in settings.database_url:
                    print(f"{CROSS_MARK} 运行目标是测试库，拒绝清理（不会动 test_agent.db）")
                    return 2
                removed, member_deleted = await _cleanup()
                print(
                    f"[cleanup-only] 移除 proposals={removed['proposals']} "
                    f"candidates={removed['candidates']} knowledge(probe) "
                    f"member={member_deleted}"
                )
                return 0

            return asyncio.run(_only_cleanup())
        return asyncio.run(_main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - 冒烟脚本兜底
        print(f"{CROSS_MARK} flight-sim exception: {exc!r}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())