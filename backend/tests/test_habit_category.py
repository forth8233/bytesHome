from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.chat.memory_extract import extract_and_store_memory
from app.db.base import Base
from app.db.models import Member, MemberPreference
from app.llm.client import LLMResult
from app.memory.service import DOMAIN_CATEGORY, infer_category


def test_infer_category_prefers_declared_and_falls_back_to_domain() -> None:
    assert infer_category("climate.空调温度", "lifestyle") == "lifestyle"
    assert infer_category("climate.空调温度", " Environment ") == "environment"
    assert infer_category("climate.空调温度", "") == "environment"
    assert infer_category("energy.充电时段", "bogus") == "energy"
    assert infer_category("custom.未知偏好", "") == ""


def test_domain_category_matches_backfill_migration() -> None:
    migration = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "a2b3c4d5e6f7_backfill_preference_category.py"
    ).read_text(encoding="utf-8")
    for prefix, category in DOMAIN_CATEGORY.items():
        assert f'"{prefix}": "{category}"' in migration


class _ExtractionLLM:
    async def structured_with_fallback(self, messages, model_cls, **kwargs):
        return LLMResult(
            ok=True,
            parsed_ok=True,
            provider="stub",
            model="extract",
            content="{}",
            data={
                "memory_items": [
                    {
                        "key": "climate.空调温度",
                        "value": "空调喜欢开到 26℃",
                        "value_type": "number",
                        "value_json": "26",
                        "confidence": 0.9,
                        "scope": "member",
                        "category": "environment",
                    },
                    {
                        "key": "climate.卧室温度",
                        "value": "24",
                        "value_type": "number",
                        "value_json": "24",
                        "confidence": 0.8,
                        "scope": "member",
                    },
                    {
                        "key": "custom.未知偏好",
                        "value": "随便",
                        "value_type": "text",
                        "confidence": 0.5,
                        "scope": "member",
                    },
                ]
            },
            duration_ms=1,
        )


@pytest.fixture()
async def isolated_factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def test_extracted_habits_get_category(isolated_factory) -> None:
    async with isolated_factory() as session:
        member = Member(username="admin", display_name="Administrator", password_hash="x")
        session.add(member)
        await session.commit()
        await session.refresh(member)

    await extract_and_store_memory(
        _ExtractionLLM(), isolated_factory, member, "空调我喜欢开到 26 ℃"
    )

    async with isolated_factory() as session:
        rows = (
            await session.scalars(
                select(MemberPreference).order_by(MemberPreference.key)
            )
        ).all()
        by_key = {row.key: row.category for row in rows}
    assert by_key == {
        "climate.空调温度": "environment",
        "climate.卧室温度": "environment",
        "custom.未知偏好": "",
    }
