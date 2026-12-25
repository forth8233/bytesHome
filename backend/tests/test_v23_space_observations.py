"""V2.3 空间环境观测接入：HA 状态 → 环境域观测（只读、按区域归属、单位换算）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import spatial
from app.db.base import Base
from app.db.models import utcnow
from app.services.space_observations import collect_space_observations

AREA = "yan_fa_zhong_xin"


def _state(entity_id, state, device_class, unit=None, updated=None):
    attrs = {"device_class": device_class}
    if unit is not None:
        attrs["unit_of_measurement"] = unit
    row = {"entity_id": entity_id, "state": state, "attributes": attrs}
    if updated is not None:
        row["last_updated"] = updated
    return row


def test_collect_observations_maps_area_and_converts_fahrenheit():
    space = SimpleNamespace(ha_area_id=AREA, entity_prefix="")
    now = utcnow()
    ts = now.isoformat() + "+00:00"

    def area_of(eid):
        return AREA if "t2_" in eid else "ke_ting"

    states = [
        _state("sensor.t2_temperature", "74.48", "temperature", "°F", ts),
        _state("sensor.t2_relative_humidity", "59.6", "humidity", "%", ts),
        _state("sensor.t2_unknown", "unavailable", "temperature", "°C", ts),
        _state("sensor.t2_co2", "unknown", "carbon_dioxide", "ppm", ts),
        _state("sensor.ke_ting_temperature", "26", "temperature", "°C", ts),  # 别的区域
        _state("light.ke_ting", "on", "temperature", None, ts),  # 不是 sensor
        _state("sensor.t2_bad_unit", "300", "temperature", "K", ts),  # 未知单位不猜
    ]
    obs = collect_space_observations(space, states, area_of)
    temp = obs["temperature"]["temperature"]
    assert temp["value"] == pytest.approx((74.48 - 32) * 5 / 9, abs=0.01)
    assert temp["unit"] == "°C" and temp["entity_id"] == "sensor.t2_temperature"
    assert obs["temperature"]["humidity"]["value"] == pytest.approx(59.6)
    assert obs["air"]["humidity"]["value"] == pytest.approx(59.6)
    assert "co2" not in obs["air"]  # unknown 不算观测
    assert "bad_unit" not in str(obs)


def test_collect_observations_latest_wins_and_prefix_fallback():
    space = SimpleNamespace(ha_area_id=None, entity_prefix="yan_fa")
    older = (utcnow() - timedelta(minutes=5)).isoformat() + "+00:00"
    newer = utcnow().isoformat() + "+00:00"
    states = [
        _state("sensor.yan_fa_temperature_old", "22", "temperature", "°C", older),
        _state("sensor.yan_fa_temperature_new", "24", "temperature", "°C", newer),
        _state("sensor.other_temperature", "30", "temperature", "°C", newer),
    ]
    obs = collect_space_observations(space, states, lambda _eid: "other")
    assert obs["temperature"]["temperature"]["value"] == 24
    assert obs["temperature"]["temperature"]["entity_id"] == "sensor.yan_fa_temperature_new"


async def _session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


async def test_assess_domain_reports_observations_with_quality():
    engine, factory = await _session()
    try:
        async with factory() as session:
            space = await spatial.create_space(session, name="研发中心", space_type="room",
                                               ha_area_id=AREA)
            now = utcnow()
            result = await spatial.assess_domain(
                session, space["id"], "temperature",
                {"temperature": {"value": 23.6, "unit": "°C", "observed_at": now,
                                 "entity_id": "sensor.t2_temperature"},
                 "humidity": {"value": 59.6, "unit": "%", "observed_at": now}},
                now=now, shadow=False)
            assert result["status"] == "assessed"
            by_metric = {row["metric"]: row for row in result["observations"]}
            assert by_metric["temperature"]["quality"] == "valid"
            assert by_metric["humidity"]["quality"] == "valid"
            stale = await spatial.assess_domain(
                session, space["id"], "temperature",
                {"temperature": {"value": 23.6, "observed_at": now - timedelta(hours=1)}},
                now=now, shadow=False)
            assert stale["observations"][0]["quality"] == "stale"
    finally:
        await engine.dispose()


def test_api_environment_includes_sensor_observations(client, auth_headers, monkeypatch):
    adapter = client.app.state.ha_adapter

    class FakeRest:
        async def get_states(self):
            ts = datetime.now(timezone.utc).isoformat()
            return [
                {"entity_id": "sensor.obs_test_temperature", "state": "74.48",
                 "attributes": {"device_class": "temperature", "unit_of_measurement": "°F"},
                 "last_updated": ts},
                {"entity_id": "sensor.obs_test_humidity", "state": "59.6",
                 "attributes": {"device_class": "humidity", "unit_of_measurement": "%"},
                 "last_updated": ts},
            ]

    monkeypatch.setattr(adapter, "rest", FakeRest())
    monkeypatch.setattr(adapter.registry, "entities", {
        "sensor.obs_test_temperature": {"entity_id": "sensor.obs_test_temperature",
                                        "area_id": "obs_area_test"},
        "sensor.obs_test_humidity": {"entity_id": "sensor.obs_test_humidity",
                                     "area_id": "obs_area_test"},
    })
    monkeypatch.setattr(adapter.registry, "devices", {})
    created = client.post("/api/spaces", headers=auth_headers,
                          json={"name": "观测测试空间", "space_type": "room",
                                "ha_area_id": "obs_area_test"})
    assert created.status_code == 200, created.text
    space_id = created.json()["id"]
    resp = client.get(f"/api/spaces/{space_id}/environment", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    domains = resp.json()["domains"]
    temp = domains["temperature"]
    assert temp["status"] == "assessed"
    by_metric = {row["metric"]: row for row in temp["observations"]}
    assert by_metric["temperature"]["value"] == pytest.approx(23.6, abs=0.01)
    assert by_metric["temperature"]["quality"] == "valid"
    assert by_metric["humidity"]["value"] == pytest.approx(59.6)
    assert domains["light"]["status"] == "not_configured"

    single = client.get(f"/api/spaces/{space_id}/domains/temperature/assessment",
                        headers=auth_headers)
    assert single.status_code == 200, single.text
    assert single.json()["observations"]


def test_collect_binary_safety_sensor_observations():
    from types import SimpleNamespace
    from app.services.space_observations import collect_space_observations

    space = SimpleNamespace(ha_area_id="area_safety", entity_prefix="")
    states = [
        {"entity_id": "binary_sensor.kitchen_smoke", "state": "on",
         "attributes": {"device_class": "smoke"},
         "last_changed": "2026-12-25T10:00:00Z"},
        {"entity_id": "binary_sensor.kitchen_door", "state": "off",
         "attributes": {"device_class": "door"},
         "last_changed": "2026-12-25T10:00:00Z"},
        {"entity_id": "binary_sensor.motion_only", "state": "on",
         "attributes": {"device_class": "motion"}},
    ]
    out = collect_space_observations(
        space, states, lambda entity_id: "area_safety")
    safety = out["safety"]
    assert safety["smoke"]["value"] == 1.0
    assert safety["door"]["value"] == 0.0
    assert "motion_only" not in str(safety)
