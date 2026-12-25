"""只读观测实体白名单：进状态缓存供查询，但不进事件管道。"""
from __future__ import annotations

from app.ha.adapter import HAAdapter
from app.safety.whitelist import WhitelistRules


class _FakeConfig:
    def whitelist(self) -> WhitelistRules:
        return WhitelistRules.from_dict(
            {"entities": {"allow": ["light.*"], "observe": ["sensor.*"]}}
        )


class _FakeRest:
    async def get_states(self):
        return [
            {"entity_id": "light.a", "state": "on"},
            {"entity_id": "sensor.t", "state": "21"},
            {"entity_id": "switch.x", "state": "off"},
        ]


class _Sink:
    def __init__(self):
        self.events = []

    async def __call__(self, raw):
        self.events.append(raw)


def test_rules_observe_is_separate_from_allow():
    rules = WhitelistRules.from_dict(
        {"entities": {"allow": ["light.*"], "deny": ["sensor.denied"], "observe": ["sensor.*"]}}
    )
    assert rules.entity_allowed("light.a") and not rules.entity_allowed("sensor.t")
    assert rules.entity_observed("sensor.t") and not rules.entity_observed("light.a")
    assert not rules.entity_observed("sensor.denied")


async def test_observe_entities_go_to_cache_but_not_event_pipeline():
    adapter = HAAdapter(_FakeConfig())
    adapter.rest = _FakeRest()
    sink = _Sink()
    adapter.event_sink = sink
    try:
        assert await adapter.resync() == 2  # light.a + sensor.t，switch.x 不在白名单
        assert (await adapter.cache.get("sensor.t"))["state"] == "21"
        assert await adapter.cache.get("switch.x") is None

        await adapter._handle_event({
            "event_type": "state_changed",
            "context": {"id": "e1"},
            "data": {"entity_id": "sensor.t", "old_state": {"state": "21"},
                     "new_state": {"entity_id": "sensor.t", "state": "22"}},
        })
        assert (await adapter.cache.get("sensor.t"))["state"] == "22"
        assert sink.events == []  # 只读观测事件不进入管道

        await adapter._handle_event({
            "event_type": "state_changed",
            "context": {"id": "e2"},
            "data": {"entity_id": "light.a", "old_state": {"state": "on"},
                     "new_state": {"entity_id": "light.a", "state": "off"}},
        })
        assert [e.entity_id for e in sink.events] == ["light.a"]
    finally:
        adapter.event_sink = None
