"""V2.3 M1–M6 空间中心管理测试。"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import spatial
from app.db.base import Base
from app.db.models import Member, MemberPreference, Space, utcnow


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _member(session, name="dad"):
    m = Member(username=name, display_name=name, password_hash="x", role="admin")
    session.add(m)
    await session.commit()
    await session.refresh(m)
    return m


async def test_m1_hierarchy_relations_and_ha_sync(session):
    home = await spatial.create_space(session, name="家", space_type="home")
    floor = await spatial.create_space(session, name="一楼", space_type="floor",
                                       parent_space_id=home["id"])
    room = await spatial.create_space(session, name="客厅", space_type="room",
                                      parent_space_id=floor["id"], ha_area_id="living")
    zone = await spatial.create_space(session, name="沙发区", space_type="zone",
                                      parent_space_id=room["id"])
    virtual = await spatial.create_space(session, name="公共区域", space_type="virtual")
    assert zone["parent_space_id"] == room["id"] and virtual["physical"] is False
    with pytest.raises(HTTPException):
        await spatial.create_space(session, name="错", space_type="zone",
                                   parent_space_id=home["id"])
    rel = await spatial.add_relation(session, room["id"], virtual["id"], "member_of",
                                     source="inferred", confidence=0.8)
    assert rel["verified"] is False and rel["usable_as_authority"] is False
    # HA 改名不破坏稳定 ID/名称；删除生成冲突
    result = await spatial.sync_ha_areas(session, [{"area_id": "living", "name": "大客厅"}])
    assert result["renamed"][0]["space_id"] == room["id"]
    kept = await session.get(Space, room["id"])
    assert kept.name == "客厅"
    result2 = await spatial.sync_ha_areas(session, [])
    assert result2["conflicts"][0]["type"] == "ha_area_missing"
    placement = await spatial.upsert_placement(
        session, device_id="ac1", entity_id="climate.living",
        physical_space_id=room["id"], control_scope=[room["id"]],
        observation_scope=[room["id"]], load_type="hvac", verified_by_user=True)
    assert placement["control_scope"] == [room["id"]]
    assert spatial.occupancy_state(positive_evidence=False, minutes_since_activity=999,
                                   sensors_online=False) == "unknown"


async def test_m2_capability_catalog_and_unknown_load(session):
    room = await spatial.create_space(session, name="客厅")
    cap = await spatial.register_capability(
        session, device_id="ac1", entity_id="climate.living", load_type="hvac",
        constraints={"temperature": {"min": 16, "max": 30}}, reversible=True,
        availability="available", space_ids=[room["id"]], verified=True)
    assert cap["capability_type"] == "temperature.set_target" and cap["auto_controllable"]
    assert spatial.validate_capability_params(cap, "set_temperature",
                                              {"temperature": 35})
    unknown = await spatial.register_capability(
        session, device_id="sw1", entity_id="switch.mystery", load_type="unknown",
        availability="available", space_ids=[room["id"]])
    assert unknown["risk_class"] == "unknown" and not unknown["auto_controllable"]
    matched = await spatial.match_capabilities(session, capability_type="switch.toggle",
                                               space_id=room["id"])
    assert matched[0]["candidate"] is False
    assert spatial.observation_quality("temperature", "unavailable", utcnow()) == "invalid"
    assert spatial.observation_quality(
        "temperature", 26, utcnow() - timedelta(hours=2)) == "stale"
    summary = await spatial.space_environment_summary(session, room["id"])
    assert summary["domains"]["safety"]["status"] == "not_configured"


async def test_m3_goal_gap_shadow_and_precedence(session):
    member = await _member(session)
    room = await spatial.create_space(session, name="卧室")
    await spatial.register_capability(
        session, device_id="ac1", entity_id="climate.bed", load_type="hvac",
        reversible=True, availability="available", space_ids=[room["id"]])
    goal = await spatial.create_goal(
        session, space_id=room["id"], domain="temperature", metric="temperature",
        target_min=22, target_max=25, deadband=0.5, member_id=member.id)
    assert spatial.calculate_gap(25.4, goal)["status"] == "within"  # 死区防振荡
    assert spatial.calculate_gap(28, goal)["direction"] == "decrease"
    inferred = await spatial.create_goal(
        session, space_id=room["id"], domain="temperature", metric="temperature",
        target_value=20, source="inferred_suggestion")
    assert inferred["approval_status"] == "pending"  # 推断不自动生效
    result = await spatial.assess_domain(
        session, room["id"], "temperature",
        {"temperature": {"value": 28, "observed_at": utcnow()}},
        shadow=True, profile_hint={"temperature": 20})
    assert result["shadow"] and result["candidates"]
    assert result["precedence"] == "explicit_goal_over_profile"
    stats = await spatial.shadow_stats(session, room["id"])
    assert stats["assessments"] == 1 and stats["with_candidates"] == 1
    stale = await spatial.assess_domain(
        session, room["id"], "temperature",
        {"temperature": {"value": 28, "observed_at": utcnow() - timedelta(hours=3)}},
        shadow=True)
    assert stale["gaps"][0]["status"] == "stale" and not stale["candidates"]


async def test_m4_gap_to_proposal_confirm_chain(session):
    member = await _member(session)
    room = await spatial.create_space(session, name="客厅")
    await spatial.register_capability(
        session, device_id="ac1", entity_id="climate.living", load_type="hvac",
        reversible=True, availability="available", space_ids=[room["id"]])
    await spatial.create_goal(session, space_id=room["id"], domain="temperature",
                              metric="temperature", target_max=25, member_id=member.id)
    calls = {}

    class FakeProposalService:
        async def create(self, **kw):
            calls.update(kw)
            return {"id": 1, "status": "pending", "grade": kw["grade"]}, "created"

    result = await spatial.create_environment_proposal(
        session, FakeProposalService(), space_id=room["id"], domain="temperature",
        observations={"temperature": {"value": 29, "observed_at": utcnow()}},
        member_id=member.id)
    assert result["created"] and calls["grade"] == "L2b"
    assert calls["timeout_default"] == "skip" and calls["actions"]


async def test_m5_policy_and_coordination(session):
    member = await _member(session)
    room = await spatial.create_space(session, name="客厅")
    with pytest.raises(HTTPException):
        await spatial.create_policy(session, member=member, source="learning")
    policy = await spatial.create_policy(
        session, member=member, name="晚间温度", space_ids=[room["id"]],
        domains=["temperature"], capability_types=["temperature.set_target"],
        allowed_actions=["set_temperature"], time_windows=["18:00-23:00"],
        max_frequency_per_day=3)
    now = utcnow().replace(hour=20, minute=0)
    ok = spatial.evaluate_policy(policy, space_id=room["id"], domain="temperature",
                                 capability_type="temperature.set_target",
                                 action="set_temperature", now=now)
    assert ok["allowed"]
    late = spatial.evaluate_policy(policy, space_id=room["id"], domain="temperature",
                                   capability_type="temperature.set_target",
                                   action="set_temperature",
                                   now=now.replace(hour=3))
    assert not late["allowed"] and "outside_time_window" in late["reasons"]
    paused = await spatial.set_policy_status(session, policy["id"], "paused",
                                             member_id=member.id)
    assert not spatial.evaluate_policy(
        paused, space_id=room["id"], domain="temperature",
        capability_type="temperature.set_target", action="set_temperature",
        now=now)["allowed"]
    assert spatial.coordinate_members(
        [{"value": 22, "explicit": True}, {"value": 28, "explicit": True}]
    )["decision"] == "ask"
    compromise = spatial.coordinate_members([{"value": 24}, {"value": 26}])
    assert compromise["decision"] == "compromise" and compromise["target"] == 25
    cross = spatial.coordinate_cross_space([
        {"device_id": "ac1", "space_id": 1, "priority": 1, "affected_space_ids": [1, 2]},
        {"device_id": "ac1", "space_id": 2, "priority": 5, "affected_space_ids": [2]}])
    assert cross["decisions"][0]["winner_space_id"] == 2
    assert cross["permission_expanded"] is False and cross["conflicts"]


async def test_m6_skills_privacy_lifecycle(session):
    member = await _member(session)
    assert not spatial.learning_isolation_check("policy")["learning_may_modify"]
    with pytest.raises(HTTPException):
        await spatial.register_skill(session, skill_key="bad",
                                     permissions=["direct_ha_control"])
    skill = await spatial.register_skill(
        session, skill_key="comfort", permissions=["read_state", "submit_proposal"],
        domains=["temperature"], member_id=member.id)
    skill["enabled"] = True
    assert not spatial.validate_skill_request(
        skill, {"direct_ha_call": True})["accepted"]
    assert spatial.validate_skill_request(
        skill, {"candidate_actions": [{"capability_id": 1}]})["accepted"]
    session.add(MemberPreference(member_id=member.id, key="climate.temp", value="25"))
    await session.commit()
    exported = await spatial.export_member_data(session, member.id)
    assert exported["preferences"]
    deleted = await spatial.delete_member_profile(session, member.id, actor_id=member.id)
    assert deleted["deleted"]["preferences"] == 1
    report = await spatial.environment_report(session)
    assert report["days"] == 30
    cleanup = await spatial.lifecycle_cleanup(session)
    assert "shadow_deleted" in cleanup


def test_v23_api_spaces_and_capabilities(client, auth_headers):
    resp = client.get("/api/spaces", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    resp = client.post("/api/spaces", headers=auth_headers,
                       json={"name": "V23测试房", "space_type": "room"})
    assert resp.status_code == 200, resp.text
    space_id = resp.json()["id"]
    resp = client.get(f"/api/spaces/{space_id}/domains", headers=auth_headers)
    assert resp.status_code == 200 and "temperature" in resp.json()["domains"]
    resp = client.get("/api/capabilities", headers=auth_headers)
    assert resp.status_code == 200
    resp = client.post("/api/policies", headers=auth_headers,
                       json={"name": "测试策略", "domains": ["temperature"]})
    assert resp.status_code == 200, resp.text
    policy_id = resp.json()["id"]
    resp = client.post(f"/api/policies/{policy_id}/revoke", headers=auth_headers)
    assert resp.json()["status"] == "revoked"
