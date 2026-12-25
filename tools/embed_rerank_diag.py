"""MiniMax embo-01 3x3 相关度矩阵诊断：判定首条查询 0 命中是语义边界还是实现缺陷。

只经本地 DB 读加密配置（ConfigService 解密于内存），直连 MiniMax。
绝不打印 api_key / 任何提示文本以外字段。用法：
  backend/.venv/Scripts/python.exe tools/embed_rerank_diag.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "backend"))

import httpx  # noqa: E402  (确保 httpx 可用路径先行)


async def main() -> int:
    from app.db.session import SessionFactory
    from app.llm.embeddings import EmbedClient
    from app.rag.vectors import cos_sim
    from app.services.config_service import ConfigService

    config = ConfigService(SessionFactory)
    await config.load()
    ec = EmbedClient(config)
    enabled = ec.enabled()
    print(f"embedding enabled={enabled}")
    if not enabled:
        print("未启用 embedding，脚本拒绝继续", file=sys.stderr)
        return 1

    entries = [
        ("客厅灯休息模式", "晚上十点后客厅灯保持低亮度，不要全亮，避免打扰入睡。"),
        ("客厅空调", "夏天客厅空调制冷目标 26 度，人不在家时自动调高到 28 度省电。"),
        ("阳台雨感浇水", "下雨天暂停阳台自动浇水，雨停两小时后恢复。"),
    ]
    queries = [
        ("客厅灯晚上开灯不要太亮", 0),
        ("夏天怎么设置空调温度", 1),
        ("下雨天阳台还浇水吗", 2),
    ]

    db_r = await ec.embed([c for _, c in entries], side="db")
    if not db_r.ok:
        print(f"db 侧 embedding 失败: {db_r.error}", file=sys.stderr)
        return 1
    print(f"db vectors dim={db_r.dim} count={len(db_r.vectors)}")

    print(f"{'查询':<28} | {'目标':<8} | " + " | ".join(t for t, _ in entries))
    print("-" * 90)
    for q, expect_idx in queries:
        qr = await ec.embed_one(q, side="query")
        if not qr.ok:
            print(f"query 侧失败: {qr.error}", file=sys.stderr)
            continue
        scores = [round(cos_sim(qr.vectors[0], v), 4) for v in db_r.vectors]
        target = entries[expect_idx][0]
        mark = "  <<< 目标" if scores[expect_idx] == max(scores) and scores[expect_idx] >= 0.35 else ""
        print(f"{q:<28} | {target:<8} | " + " | ".join(f"{s:<6}" for s in scores) + mark)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))