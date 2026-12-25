"""V2.3 从 HA 区域/楼层导入空间：预览只读、导入只新建、重复导入不产生重复项。"""
from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import spatial
from app.db.base import Base
from app.db.models import AuditLog, Space

FLOORS = [
    {"floor_id": "yi_lou", "name": "一楼", "level": 1, "aliases": ["小智"]},
    {"floor_id": "er_lou", "name": "二楼", "level": None},
]
AREAS = [
    {"area_id": "ke_ting", "name": "客厅", "floor_id": "yi_lou"},
    {"area_id": "wo_shi", "name": "卧室", "floor_id": "yi_lou", "aliases": ["主卧"]},
    {"area_id": "chu_fang", "name": "厨房", "floor_id": None},
    {"area_id": "yan_fa", "name": "研发中心", "floor_id": "unknown_floor"},
]


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _count(session) -> int:
    return int(await session.scalar(select(func.count()).select_from(Space)))


async def test_plan_is_read_only_and_classifies(session):
    before = await _count(session)
    plan = await spatial.plan_ha_import(session, AREAS, FLOORS)
    assert await _count(session) == before  # 预览不写库
    assert plan["summary"] == {"new_floors": 2, "new_areas": 4,
                               "existing": 0, "name_conflicts": 0}
    by_area = {row["ha_area_id"]: row for row in plan["areas"]}
    assert by_area["ke_ting"]["floor_name"] == "一楼"
    assert by_area["chu_fang"]["floor_status"] == "none"
    assert by_area["yan_fa"]["floor_status"] == "unknown"  # 楼层注册表里没有
    assert by_area["wo_shi"]["aliases"] == ["主卧"]
    assert plan["floors"][0]["aliases"] == ["小智"]


async def test_import_creates_floors_then_rooms_and_is_idempotent(session):
    result = await spatial.import_ha_areas(session, AREAS, FLOORS, member_id=None)
    assert len(result["created"]["floors"]) == 2
    assert len(result["created"]["areas"]) == 4
    spaces = (await session.execute(select(Space).order_by(Space.id))).scalars().all()
    by_area = {s.ha_area_id: s for s in spaces if s.ha_area_id}
    floors = {s.ha_floor_id: s for s in spaces if s.space_type == "floor"}
    assert by_area["ke_ting"].parent_space_id == floors["yi_lou"].id
    assert by_area["wo_shi"].parent_space_id == floors["yi_lou"].id
    assert by_area["chu_fang"].parent_space_id is None  # HA 未分配楼层
    assert by_area["yan_fa"].parent_space_id is None  # 楼层未知，不猜
    assert by_area["ke_ting"].space_type == "room" and by_area["ke_ting"].physical is True
    audit = (await session.execute(
        select(AuditLog).where(AuditLog.action == "space.ha_import"))).scalars().all()
    assert len(audit) == 1

    # 第二次导入：什么都不新建，也不写审计
    total = await _count(session)
    again = await spatial.import_ha_areas(session, AREAS, FLOORS, member_id=None)
    assert again["created"] == {"floors": [], "areas": []}
    assert again["summary"]["existing"] == 6
    assert await _count(session) == total
    audit = (await session.execute(
        select(AuditLog).where(AuditLog.action == "space.ha_import"))).scalars().all()
    assert len(audit) == 1


async def test_import_never_touches_existing_spaces(session):
    room = await spatial.create_space(session, name="客厅", space_type="room")
    other = await spatial.create_space(session, name="书房", space_type="room",
                                       ha_area_id="shu_fang")
    plan = await spatial.plan_ha_import(session, AREAS, FLOORS)
    statuses = {row["ha_area_id"]: row["status"] for row in plan["areas"]}
    assert statuses["ke_ting"] == "name_conflict"  # 同名但未关联：不静默关联
    assert "shu_fang" not in statuses  # 不在本次 HA 数据里
    assert any(m["ha_id"] == "shu_fang" for m in plan["missing_in_ha"])

    await spatial.import_ha_areas(session, AREAS, FLOORS, member_id=None)
    kept = await session.get(Space, room["id"])
    assert kept.name == "客厅" and kept.ha_area_id is None  # 没被关联、没被改名
    linked = await session.get(Space, other["id"])
    assert linked.ha_area_id == "shu_fang"  # HA 里已不存在：只报告，不删除
    new_room = (await session.execute(
        select(Space).where(Space.ha_area_id == "ke_ting"))).scalars().first()
    assert new_room is None  # 重名的区域没有另建


async def test_import_keeps_ha_rename_out_of_existing_space(session):
    room = await spatial.create_space(session, name="客厅", space_type="room",
                                      ha_area_id="ke_ting")
    result = await spatial.import_ha_areas(
        session, [{"area_id": "ke_ting", "name": "大客厅", "floor_id": "yi_lou"}], FLOORS)
    assert result["created"]["areas"] == []
    kept = await session.get(Space, room["id"])
    assert kept.name == "客厅"  # HA 改名不覆盖 Agent 里的名称


async def test_api_preview_and_import(client, auth_headers, monkeypatch):
    adapter = client.app.state.ha_adapter

    async def _unavailable():
        from app.ha.client_rest import HAClientError
        raise HAClientError("HA websocket is not connected")

    monkeypatch.setattr(adapter, "list_areas_and_floors", _unavailable)
    resp = client.get("/api/spaces/ha-import/preview", headers=auth_headers)
    assert resp.status_code == 503, resp.text
    resp = client.post("/api/spaces/ha-import", headers=auth_headers)
    assert resp.status_code == 503, resp.text

    areas = [{"area_id": "api_area_1", "name": "接口导入房", "floor_id": "api_floor_1"}]
    floors = [{"floor_id": "api_floor_1", "name": "接口导入层", "level": 3}]

    async def _fake():
        return areas, floors

    monkeypatch.setattr(adapter, "list_areas_and_floors", _fake)
    before = client.get("/api/spaces", headers=auth_headers).json()["items"]
    preview = client.get("/api/spaces/ha-import/preview", headers=auth_headers)
    assert preview.status_code == 200, preview.text
    assert preview.json()["summary"]["new_areas"] == 1
    after_preview = client.get("/api/spaces", headers=auth_headers).json()["items"]
    assert len(after_preview) == len(before)  # 预览不写库

    resp = client.post("/api/spaces/ha-import", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["created"]["areas"]) == 1
    items = client.get("/api/spaces", headers=auth_headers).json()["items"]
    assert len(items) == len(before) + 2
    room = next(s for s in items if s["ha_area_id"] == "api_area_1")
    floor = next(s for s in items if s["ha_floor_id"] == "api_floor_1"
                 and s["space_type"] == "floor")
    assert room["parent_space_id"] == floor["id"]


async def test_api_requires_admin(client, auth_headers):
    assert client.get("/api/spaces/ha-import/preview").status_code in (401, 403)
    assert client.post("/api/spaces/ha-import").status_code in (401, 403)
