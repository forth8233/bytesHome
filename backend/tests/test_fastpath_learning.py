"""快路径学习闭环数据基础（块1）：MissStore / CounterStore / CandidateRuleStore。

全部用 tmp_path，不碰真实数据文件、不连 HA/云端。
"""

from __future__ import annotations

import json

import pytest

from app.fastpath.learning import CandidateRuleStore, CounterStore, MissStore

ACTIONS = [{"domain": "light", "service": "turn_on", "entity_id": "light.living"}]


# -- MissStore -------------------------------------------------------------


def test_miss_record_and_recent_roundtrip(tmp_path):
    path = tmp_path / "miss.jsonl"
    store = MissStore(path)
    assert store.record("把客厅空调调到26度", "no_match", member_id=7) is True
    assert store.record("打开阳台的灯", "low_confidence") is True

    entries = store.recent(10)
    assert [e["text"] for e in entries] == ["把客厅空调调到26度", "打开阳台的灯"]
    assert entries[0]["reason"] == "no_match"
    assert entries[0]["member_id"] == 7
    assert entries[1]["member_id"] is None
    assert entries[0]["ts"]  # 带时间戳

    # 新实例读回（落盘而非内存）
    assert MissStore(path).recent(1)[0]["text"] == "打开阳台的灯"
    # limit 语义：最近 N 条，时间正序
    assert [e["text"] for e in store.recent(1)] == ["打开阳台的灯"]
    assert store.recent(0) == []


def test_miss_text_truncated_to_200(tmp_path):
    store = MissStore(tmp_path / "miss.jsonl")
    assert store.record("灯" * 500, "no_match") is True
    assert len(store.recent(1)[0]["text"]) == 200


def test_miss_empty_text_not_stored(tmp_path):
    path = tmp_path / "miss.jsonl"
    store = MissStore(path)
    assert store.record("   ", "no_match") is False
    assert store.recent(10) == []
    assert not path.exists()


@pytest.mark.parametrize(
    "text",
    [
        "打电话给13812345678",  # 手机号
        "打电话给+8613812345678",  # 带国家码
        "打电话给138 1234 5678",  # 分组手机号
        "我的身份证是110101199001011234",  # 身份证
        "卡号6222021234567890123转一下",  # 银行卡
        "卡号 6222 0212 3456 7890",  # 分组银行卡
    ],
)
def test_miss_sensitive_digits_dropped(tmp_path, text):
    path = tmp_path / "miss.jsonl"
    store = MissStore(path)
    assert store.record(text, "no_match") is False
    assert store.recent(10) == []
    # 整条丢弃：敏感数字不出现在文件里（文件甚至不该被创建）
    assert not path.exists() or "138" not in path.read_text(encoding="utf-8")


def test_miss_normal_numbers_kept(tmp_path):
    store = MissStore(tmp_path / "miss.jsonl")
    assert store.record("明天早上7点半叫我起床", "no_match") is True
    assert store.record("2026-12-31晚上开派对模式", "no_match") is True
    assert len(store.recent(10)) == 2


def test_miss_rotation_by_bytes(tmp_path):
    path = tmp_path / "miss.jsonl"
    store = MissStore(path, max_bytes=1500, max_records=10000)
    for i in range(60):
        assert store.record(f"第{i}条未命中的说法", "no_match") is True
    assert path.stat().st_size <= 1500
    entries = store.recent(10000)
    assert 0 < len(entries) < 60  # 旧的被裁掉
    assert entries[-1]["text"] == "第59条未命中的说法"  # 最新的保留


def test_miss_rotation_by_records(tmp_path):
    path = tmp_path / "miss.jsonl"
    store = MissStore(path, max_bytes=10 * 1024 * 1024, max_records=10)
    for i in range(25):
        store.record(f"说法{i}", "no_match")
    entries = store.recent(100)
    assert len(entries) <= 10
    assert entries[-1]["text"] == "说法24"
    assert entries[0]["text"] != "说法0"


def test_miss_recent_skips_corrupt_lines(tmp_path):
    path = tmp_path / "miss.jsonl"
    store = MissStore(path)
    store.record("好的样本", "no_match")
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": "半截行')  # 模拟崩溃留下的半截行
    assert [e["text"] for e in store.recent(10)] == ["好的样本"]


def test_miss_recent_missing_file(tmp_path):
    assert MissStore(tmp_path / "不存在.jsonl").recent(5) == []


# -- CounterStore ----------------------------------------------------------


def test_counters_save_and_load(tmp_path):
    path = tmp_path / "counters.json"
    store = CounterStore(path)
    store.save({"hit": 42, "miss": 7}, {"no_match": 5, "low_confidence": 2})

    payload = CounterStore(path).load()  # 新实例读回
    assert payload["counters"] == {"hit": 42, "miss": 7}
    assert payload["fallback_reasons"] == {"no_match": 5, "low_confidence": 2}
    assert payload["updated_at"]
    # 原子写不留 tmp 文件
    assert list(tmp_path.glob("*.tmp")) == []


def test_counters_missing_or_corrupt_returns_empty(tmp_path):
    path = tmp_path / "counters.json"
    assert CounterStore(path).load() == {}  # 不存在
    path.write_text("这不是 JSON {{{", encoding="utf-8")
    assert CounterStore(path).load() == {}  # 损坏不抛
    path.write_text('["不是 dict"]', encoding="utf-8")
    assert CounterStore(path).load() == {}


def test_counters_save_overwrites(tmp_path):
    store = CounterStore(tmp_path / "counters.json")
    store.save({"hit": 1}, {})
    store.save({"hit": 2, "miss": 1}, {"no_match": 1})
    payload = store.load()
    assert payload["counters"] == {"hit": 2, "miss": 1}
    assert payload["fallback_reasons"] == {"no_match": 1}


# -- CandidateRuleStore ----------------------------------------------------


def test_candidate_propose_dedupes_and_counts_hits(tmp_path):
    store = CandidateRuleStore(tmp_path / "candidates.json")
    first = store.propose("把客厅灯打开", ACTIONS, source="slow_path")
    second = store.propose("  把客厅灯打开  ", ACTIONS, source="slow_path")

    assert first["status"] == "pending"
    assert first["hit_count"] == 1
    assert second["hit_count"] == 2
    pending = store.list_pending()
    assert len(pending) == 1
    assert pending[0]["phrase"] == "把客厅灯打开"
    assert pending[0]["actions"] == ACTIONS
    assert pending[0]["source"] == "slow_path"
    assert pending[0]["created_at"]


def test_candidate_high_hit_never_auto_confirms(tmp_path):
    """沉默不是同意：hit_count 再高也保持 pending，没有自动转正路径。"""
    store = CandidateRuleStore(tmp_path / "candidates.json")
    for _ in range(50):
        rule = store.propose("晚安模式", ACTIONS, source="slow_path")
    assert rule["hit_count"] == 50
    assert rule["status"] == "pending"
    assert store.confirmed_rules() == []
    assert len(store.list_pending()) == 1


def test_candidate_confirm_only_by_explicit_call(tmp_path):
    path = tmp_path / "candidates.json"
    store = CandidateRuleStore(path)
    store.propose("晚安模式", ACTIONS, source="slow_path")

    assert store.confirm("不存在的说法") is False
    assert store.confirmed_rules() == []

    assert store.confirm("晚安模式") is True
    assert store.list_pending() == []
    confirmed = store.confirmed_rules()
    assert len(confirmed) == 1
    assert confirmed[0]["status"] == "confirmed"

    # 持久化：新实例读回仍是 confirmed
    assert CandidateRuleStore(path).confirmed_rules()[0]["phrase"] == "晚安模式"
    # 幂等
    assert store.confirm("晚安模式") is True


def test_candidate_reject_is_sticky(tmp_path):
    """用户拒绝后，系统再 propose 不得悄悄改回 pending。"""
    store = CandidateRuleStore(tmp_path / "candidates.json")
    store.propose("把空调开到16度", ACTIONS, source="slow_path")
    assert store.reject("把空调开到16度") is True
    assert store.list_pending() == []
    assert store.confirmed_rules() == []

    rule = store.propose("把空调开到16度", ACTIONS, source="slow_path")
    assert rule["status"] == "rejected"
    assert rule["hit_count"] == 2  # 证据可累加，状态不自动翻
    assert store.list_pending() == []

    # 用户改主意只能走显式 confirm
    assert store.confirm("把空调开到16度") is True
    assert len(store.confirmed_rules()) == 1


def test_candidate_pending_sorted_by_hit_count(tmp_path):
    store = CandidateRuleStore(tmp_path / "candidates.json")
    store.propose("说法甲", ACTIONS, source="slow_path")
    for _ in range(3):
        store.propose("说法乙", ACTIONS, source="slow_path")
    assert [r["phrase"] for r in store.list_pending()] == ["说法乙", "说法甲"]


def test_candidate_pending_actions_update_confirmed_frozen(tmp_path):
    store = CandidateRuleStore(tmp_path / "candidates.json")
    new_actions = [{"domain": "light", "service": "turn_off", "entity_id": "light.living"}]
    store.propose("客厅灯", ACTIONS, source="slow_path")
    store.propose("客厅灯", new_actions, source="slow_path")
    assert store.list_pending()[0]["actions"] == new_actions  # pending 审最新版

    store.confirm("客厅灯")
    store.propose("客厅灯", ACTIONS, source="slow_path")
    assert store.confirmed_rules()[0]["actions"] == new_actions  # 已确认不被悄悄改


def test_candidate_rejects_invalid_input(tmp_path):
    store = CandidateRuleStore(tmp_path / "candidates.json")
    with pytest.raises(ValueError):
        store.propose("   ", ACTIONS, source="slow_path")
    with pytest.raises(ValueError):
        store.propose("打电话给13812345678", ACTIONS, source="slow_path")
    with pytest.raises(ValueError):
        store.propose("开灯", [], source="slow_path")
    with pytest.raises(ValueError):
        store.propose("开灯", [{"x": object()}], source="slow_path")


def test_candidate_corrupt_file_preserved_and_starts_empty(tmp_path):
    path = tmp_path / "candidates.json"
    path.write_text("损坏的内容", encoding="utf-8")
    store = CandidateRuleStore(path)
    assert store.list_pending() == []
    # 损坏文件改名留证，不静默覆盖
    assert (tmp_path / "candidates.json.corrupt").read_text(encoding="utf-8") == "损坏的内容"
    store.propose("开灯", ACTIONS, source="slow_path")
    assert json.loads(path.read_text(encoding="utf-8"))["rules"][0]["phrase"] == "开灯"
