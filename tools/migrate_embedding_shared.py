#!/usr/bin/env python3
"""把 llm.embedding 原地迁移为「显式共用」标记（provider='' 等全空）。

读取期 embedding_settings() 将空 provider 解释为完全跟随主 LLM
（服务商/模型/接口地址/密钥全部继承主 LLM），实现「只配 LLM 就行」。

用法（backend 目录下的虚拟环境，确保可导入 app）：
  ./.venv/Scripts/python.exe ../tools/migrate_embedding_shared.py
"""
import asyncio
import sys
from pathlib import Path

# 允许本脚本从 tools/ 直接运行：把 backend 加入 sys.path
BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))


async def _migrate() -> None:
    from app.db.session import SessionFactory
    from app.services.config_service import ConfigService

    config = ConfigService(SessionFactory)
    await config.load()
    current = dict(config.get("llm.embedding") or {})
    shared_before = bool(config.embedding_settings().get("shared"))
    migrated = {**current, "provider": "", "model": "", "api_base": "", "api_key": ""}
    await config.set("llm.embedding", migrated, encrypted=True)
    shared_after = bool(config.embedding_settings().get("shared"))
    print(f"llm.embedding migrated: shared_before={shared_before} shared_after={shared_after}")


if __name__ == "__main__":
    asyncio.run(_migrate())