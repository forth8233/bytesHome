from __future__ import annotations

import importlib.util
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import FamilyEvent, Member, Space
from app.memory.service import MemoryService


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _make_member(session, username="dad") -> Member:
    member = Member(username=username, display_name="爸爸", password_hash="x")
    session.add(member)
    await session.commit()
    await session.refresh(member)
    return member


async def test_member_person_model_defaults(session) -> None:
    member = await _make_member(session)
    assert member.relation == "other"
    assert member.birth_year is None
    assert member.age_group == "adult"
    assert member.home_room_id is None
    assert member.is_resident is True


async def test_space_and_family_event(session) -> None:
    member = await _make_member(session, "grandpa")
    member.relation = "parent"
    member.age_group = "elderly"
    space = Space(
        name="一楼南卧",
        floor="1F",
        room_type="elderly",
        primary_member_id=member.id,
        entity_prefix="bedroom_south",
    )
    session.add(space)
    await session.commit()
    await session.refresh(space)
    member.home_room_id = space.id
    event = FamilyEvent(
        title="结婚纪念日",
        event_date=date(2020, 5, 20),
        recurrence="yearly",
        remind_days_before=3,
        member_ids_json=f"[{member.id}]",
    )
    session.add(event)
    await session.commit()
    await session.refresh(event)
    assert space.room_type == "elderly"
    assert member.home_room_id == space.id
    assert event.remind_days_before == 3
    assert event.note == ""


async def test_preference_category_write_and_serialize(session) -> None:
    member = await _make_member(session)
    service = MemoryService(session)
    result = await service.upsert_preference(
        member.id,
        "climate.睡觉温度",
        "25度",
        category="environment",
        valid_until=datetime(2027, 1, 1),
    )
    assert result["category"] == "environment"
    assert result["valid_until"] == "2027-01-01T00:00:00"
    assert result["evidence_count"] == 0

    # 空 category 兼容存量
    result = await service.upsert_preference(member.id, "misc.备注", "随便")
    assert result["category"] == ""


async def test_preference_invalid_category_rejected(session) -> None:
    member = await _make_member(session)
    service = MemoryService(session)
    with pytest.raises(HTTPException) as exc:
        await service.upsert_preference(
            member.id, "climate.温度", "25度", category="bogus"
        )
    assert exc.value.status_code == 422


def _load_migration():
    path = (
        Path(__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "a1b2c3d4e5f6_family_memory_phase1.py"
    )
    spec = importlib.util.spec_from_file_location("family_memory_phase1", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_upgrade_downgrade(tmp_path) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = _load_migration()
    assert migration.down_revision == "f7a0c6e4b2d8"

    engine = create_engine(f"sqlite:///{tmp_path}/mig.db")
    with engine.begin() as conn:
        # 迁移前最小 schema（member / member_preference 旧列）
        conn.execute(
            text(
                "CREATE TABLE member (id INTEGER PRIMARY KEY, "
                "username VARCHAR(64), password_hash VARCHAR(255))"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE member_preference (id INTEGER PRIMARY KEY, "
                "member_id INTEGER, key VARCHAR(128), value TEXT)"
            )
        )
        conn.execute(text("INSERT INTO member VALUES (1, 'dad', 'x')"))
        for i, key in enumerate(
            ["climate.温度", "light.亮度", "scene.睡觉", "routine.起床", "misc.其他"],
            start=1,
        ):
            conn.execute(
                text(
                    "INSERT INTO member_preference VALUES (:i, 1, :k, 'v')"
                ),
                {"i": i, "k": key},
            )

        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            migration.upgrade()

        inspector = inspect(conn)
        tables = set(inspector.get_table_names())
        assert {"space", "family_event"} <= tables
        member_cols = {c["name"] for c in inspector.get_columns("member")}
        assert {"relation", "birth_year", "age_group", "home_room_id", "is_resident"} <= member_cols
        pref_cols = {c["name"] for c in inspector.get_columns("member_preference")}
        assert {"category", "valid_until", "evidence_count"} <= pref_cols

        rows = conn.execute(
            text("SELECT key, category FROM member_preference ORDER BY id")
        ).all()
        assert rows == [
            ("climate.温度", "environment"),
            ("light.亮度", "environment"),
            ("scene.睡觉", "device"),
            ("routine.起床", "routine"),
            ("misc.其他", ""),
        ]
        defaults = conn.execute(
            text("SELECT relation, age_group, is_resident FROM member WHERE id = 1")
        ).one()
        assert defaults == ("other", "adult", 1)

        with Operations.context(ctx):
            migration.downgrade()

        inspector = inspect(conn)
        tables = set(inspector.get_table_names())
        assert "space" not in tables
        assert "family_event" not in tables
        member_cols = {c["name"] for c in inspector.get_columns("member")}
        assert "relation" not in member_cols
        assert "home_room_id" not in member_cols
        pref_cols = {c["name"] for c in inspector.get_columns("member_preference")}
        assert "category" not in pref_cols
    engine.dispose()
