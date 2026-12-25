from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agent.auto_policy import AutoPolicyService
from app.db.models import AutoPolicy
from app.db.session import SessionFactory
from app.safety.guard import ActionGuard, GuardResult


@pytest.fixture(autouse=True)
async def _clear_auto_policy(created_schema):
    """每个测试独立：清空 auto_policy 表，避免 session 级 DB 污染。"""
    from sqlalchemy import delete

    async with SessionFactory() as session:
        await session.execute(delete(AutoPolicy))
        await session.commit()
    yield


class _VoiceConfig:
    def __init__(self) -> None:
        self.voice_enabled = True

    def global_settings(self) -> dict:
        return {"fast_path": {"enabled": True}, "proposal_timeout_seconds": 900}

    def whitelist(self):
        from app.safety.whitelist import WhitelistRules

        return WhitelistRules(
            entity_allow=("light.*", "lock.*"),
            service_allow=("light.*", "lock.unlock", "lock.lock"),
            param_rules={"light.turn_on": {"brightness_pct": [1, 100]}},
        )


@pytest.fixture()
def service(created_schema) -> AutoPolicyService:
    return AutoPolicyService(SessionFactory)


def _guard(action: dict, *, risk: str = "low", passed: bool = True) -> GuardResult:
    return GuardResult(
        passed=passed,
        requires_confirm=risk == "high",
        risk_level=risk,
        actions=[action],
        signatures=[action_signature_of(action)],
    )


def action_signature_of(action: dict) -> str:
    full = f"{action['domain']}.{action['service']}"
    return __import__("app.safety.guard", fromlist=["action_signature"]).action_signature(
        full, action.get("entity_id"), action.get("data") or {}
    )


LIGHT_ON = {"domain": "light", "service": "turn_on", "entity_id": "light.living", "data": {}}


async def test_no_policy_means_no_auto_allow(service) -> None:
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON)) is False


async def test_exact_signature_match_auto_allows(service) -> None:
    await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={},
    )
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON)) is True


async def test_disabled_policy_does_not_auto_allow(service) -> None:
    added = await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={},
        enabled=False,
    )
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON)) is False
    # 启用后放行
    await service.update(added["id"], enabled=True)
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON)) is True


async def test_high_risk_never_auto_allowed(service) -> None:
    await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={},
    )
    assert (
        await service.should_auto_allow("state_changed", _guard(LIGHT_ON, risk="high")) is False
    )


async def test_signature_mismatch_does_not_auto_allow(service) -> None:
    await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_off",
        entity_id="light.living",
        data={},
    )
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON)) is False


async def test_guard_not_passed_does_not_auto_allow(service) -> None:
    await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={},
    )
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON, passed=False)) is False


async def test_event_type_must_match(service) -> None:
    await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={},
    )
    assert await service.should_auto_allow("other_event", _guard(LIGHT_ON)) is False


async def test_param_affects_signature(service) -> None:
    await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={"brightness_pct": 50},
    )
    # 同服务实体但参数不同 → 签名不同 → 不放行
    assert await service.should_auto_allow("state_changed", _guard(LIGHT_ON)) is False


async def test_crud_remove(service) -> None:
    added = await service.add(
        event_type="state_changed",
        domain="light",
        service="turn_on",
        entity_id="light.living",
        data={},
    )
    assert len(await service.list()) == 1
    assert await service.remove(added["id"]) is True
    assert await service.list() == []


def test_sign_and_guard_match() -> None:
    service = AutoPolicyService(SessionFactory)
    sig = service.sign(domain="light", service="turn_on", entity_id="light.living", data={"brightness_pct": 50})
    assert sig == action_signature_of(
        {"domain": "light", "service": "turn_on", "entity_id": "light.living", "data": {"brightness_pct": 50}}
    )


# ---------- API CRUD（admin） ----------

API_PATH = "/api/auto-policies"


def test_api_requires_admin(client) -> None:
    assert client.get(API_PATH).status_code in (401, 403)


def test_api_crud_roundtrip(client, auth_headers) -> None:
    # create
    r = client.post(
        API_PATH,
        headers=auth_headers,
        json={
            "event_type": "state_changed",
            "domain": "light",
            "service": "turn_on",
            "entity_id": "light.living",
            "data": {"brightness_pct": 50},
            "enabled": True,
        },
    )
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["enabled"] is True
    # 签名应等于 guard.action_signature 对同一动作的计算
    expect = action_signature_of(
        {"domain": "light", "service": "turn_on", "entity_id": "light.living", "data": {"brightness_pct": 50}}
    )
    assert item["action_signature"] == expect

    # list
    r = client.get(API_PATH, headers=auth_headers)
    assert r.status_code == 200
    assert any(x["id"] == item["id"] for x in r.json()["items"])

    # patch enabled -> false
    r = client.patch(f"{API_PATH}/{item['id']}", headers=auth_headers, json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["item"]["enabled"] is False

    # delete
    r = client.delete(f"{API_PATH}/{item['id']}", headers=auth_headers)
    assert r.status_code == 200, r.text

    # gone
    r = client.delete(f"{API_PATH}/{item['id']}", headers=auth_headers)
    assert r.status_code == 404


def test_api_patch_requires_bool(client, auth_headers) -> None:
    r = client.post(
        API_PATH,
        headers=auth_headers,
        json={
            "event_type": "state_changed",
            "domain": "light",
            "service": "turn_on",
            "entity_id": "light.living",
            "data": {},
            "enabled": True,
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["item"]["id"]
    r = client.patch(f"{API_PATH}/{pid}", headers=auth_headers, json={"enabled": "yes"})
    assert r.status_code == 422