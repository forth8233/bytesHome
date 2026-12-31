from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from app.fastpath.disambiguation import (
    confidence_for,
    grade_for_confidence,
    rank_candidates,
)
from app.fastpath.lexicon_governance import LexiconWatcher, filter_entries
from app.fastpath.voice_lexicon import LexiconEntry


def _entry(
    lexicon: str,
    alias: str,
    numeric_value: float | None = None,
) -> LexiconEntry:
    return LexiconEntry(
        lexicon=lexicon,
        term=alias,
        canonical=alias,
        alias=alias,
        numeric_value=numeric_value,
    )


# ---------- filter_entries ----------


def test_filter_quarantines_percent_garbage() -> None:
    entries = [
        _entry("increase", "百分之2000", 2000),
        _entry("decrease", "调低150%", 150),
        _entry("increase", "百分之五十", 50),
        _entry("value", "100%", 100),
    ]
    kept, quarantined = filter_entries(entries)
    assert [e.alias for e in kept] == ["百分之五十", "100%"]
    assert [e.alias for e, _ in quarantined] == ["百分之2000", "调低150%"]
    assert all("百分比" in reason for _, reason in quarantined)


def test_filter_quarantines_value_enumeration_garbage() -> None:
    entries = [
        _entry("value", "10000", 10000),
        _entry("value", "负101", -101),
        _entry("value", "26", 26),
        _entry("value", "负10", -10),
    ]
    kept, quarantined = filter_entries(entries)
    assert [e.alias for e in kept] == ["26", "负10"]
    assert [e.alias for e, _ in quarantined] == ["10000", "负101"]
    assert all("value" in reason for _, reason in quarantined)


def test_filter_keeps_normal_entries() -> None:
    entries = [
        _entry("deviceName", "客厅灯"),
        _entry("increase", "大一点", 20),
        _entry("areaName", "主卧"),
        _entry("query", "查查看"),
    ]
    kept, quarantined = filter_entries(entries)
    assert kept == entries
    assert quarantined == []


def test_filter_quarantines_empty_and_overlong_alias() -> None:
    entries = [
        _entry("deviceName", ""),
        _entry("deviceName", "   "),
        _entry("deviceName", "灯" * 41),
        _entry("deviceName", "灯" * 40),
    ]
    kept, quarantined = filter_entries(entries)
    assert [e.alias for e in kept] == ["灯" * 40]
    assert len(quarantined) == 3
    assert "为空" in quarantined[0].reason
    assert "超长" in quarantined[2].reason


# ---------- LexiconWatcher ----------


def test_watcher_no_change_returns_none(tmp_path: Path) -> None:
    path = tmp_path / "lexicon.txt"
    path.write_text("v1", encoding="utf-8")
    calls: list[Path] = []

    def loader(p: Path) -> list[str]:
        calls.append(p)
        return [p.read_text(encoding="utf-8")]

    watcher = LexiconWatcher(path, loader, initial_entries=["v1"])
    assert watcher.check() is None
    assert calls == []
    assert watcher.entries == ["v1"]
    assert watcher.last_error is None


def test_watcher_reloads_on_change(tmp_path: Path) -> None:
    path = tmp_path / "lexicon.txt"
    path.write_text("v1", encoding="utf-8")
    watcher = LexiconWatcher(
        path,
        lambda p: [p.read_text(encoding="utf-8")],
        initial_entries=["v1"],
    )
    path.write_text("v2-longer", encoding="utf-8")
    assert watcher.check() == ["v2-longer"]
    assert watcher.entries == ["v2-longer"]
    assert watcher.check() is None  # 基线已更新，不重复重载


def test_watcher_detects_same_size_same_mtime_change(tmp_path: Path) -> None:
    path = tmp_path / "lexicon.txt"
    path.write_text("aaaa", encoding="utf-8")
    stat = path.stat()
    watcher = LexiconWatcher(
        path,
        lambda p: [p.read_text(encoding="utf-8")],
        initial_entries=["aaaa"],
    )
    path.write_text("bbbb", encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert watcher.check() == ["bbbb"]  # 靠 sha 发现


def test_watcher_failure_keeps_old_entries(tmp_path: Path) -> None:
    path = tmp_path / "lexicon.txt"
    path.write_text("good", encoding="utf-8")
    attempts = 0

    def loader(p: Path) -> list[str]:
        nonlocal attempts
        attempts += 1
        text = p.read_text(encoding="utf-8")
        if text == "bad!":
            raise ValueError("词库损坏")
        return [text]

    watcher = LexiconWatcher(path, loader, initial_entries=["good"])
    path.write_text("bad!", encoding="utf-8")
    assert watcher.check() is None
    assert watcher.entries == ["good"]  # 保留旧版
    assert watcher.last_error is not None and "词库损坏" in watcher.last_error
    # 同一份坏文件不重复重试
    assert watcher.check() is None
    assert attempts == 1
    # 文件修好后重新加载，错误清除
    path.write_text("fixed", encoding="utf-8")
    assert watcher.check() == ["fixed"]
    assert watcher.entries == ["fixed"]
    assert watcher.last_error is None


def test_watcher_missing_file_does_not_raise(tmp_path: Path) -> None:
    path = tmp_path / "lexicon.txt"
    watcher = LexiconWatcher(
        path,
        lambda p: [p.read_text(encoding="utf-8")],
        initial_entries=["old"],
    )
    assert watcher.check() is None  # 构造时就不存在
    path.write_text("new", encoding="utf-8")
    assert watcher.check() == ["new"]  # 文件出现算变化
    path.unlink()
    assert watcher.check() is None  # 被删不抛，保留旧版
    assert watcher.entries == ["new"]
    assert watcher.last_error is not None


# ---------- rank_candidates ----------


@dataclass
class _Candidate:
    entity_id: str
    name: str
    area_name: str = ""
    domain: str = "light"


def test_rank_room_hint_beats_usage() -> None:
    candidates = [
        {"entity_id": "light.bedroom", "name": "灯", "area_name": "卧室",
         "domain": "light"},
        {"entity_id": "light.living", "name": "灯", "area_name": "客厅",
         "domain": "light"},
    ]
    ranked = rank_candidates(
        candidates,
        room_hint="客厅",
        usage_counts={"light.bedroom": 100, "light.living": 1},
    )
    assert [c["entity_id"] for c in ranked] == ["light.living", "light.bedroom"]


def test_rank_usage_beats_name_order() -> None:
    candidates = [
        _Candidate("light.a", "灯", "客厅"),
        _Candidate("light.b", "灯", "客厅"),
    ]
    ranked = rank_candidates(
        candidates,
        room_hint="客厅",
        usage_counts={"light.a": 3, "light.b": 30},
    )
    assert [c.entity_id for c in ranked] == ["light.b", "light.a"]
    # 无房间提示时同样按频率
    ranked = rank_candidates(candidates, usage_counts={"light.a": 30})
    assert [c.entity_id for c in ranked] == ["light.a", "light.b"]


def test_rank_stable_name_sort_and_no_mutation() -> None:
    candidates = [
        {"entity_id": "light.2", "name": "台灯", "area_name": "", "domain": "light"},
        {"entity_id": "light.1", "name": "吊灯", "area_name": "", "domain": "light"},
    ]
    ranked = rank_candidates(candidates)
    # 名称按码点序稳定排序（台 U+53F0 < 吊 U+540A），结果确定即可
    assert [c["name"] for c in ranked] == ["台灯", "吊灯"]
    assert [c["entity_id"] for c in candidates] == ["light.2", "light.1"]


# ---------- confidence / grade ----------


def test_confidence_exact_high_fuzzy_ambiguous_residue_lower() -> None:
    exact = confidence_for(
        matched="exact", ambiguous=False, residue_ok=True, entity_count=1
    )
    fuzzy = confidence_for(
        matched="fuzzy", ambiguous=False, residue_ok=True, entity_count=1
    )
    ambiguous = confidence_for(
        matched="exact", ambiguous=True, residue_ok=True, entity_count=3
    )
    residue = confidence_for(
        matched="exact", ambiguous=False, residue_ok=False, entity_count=1
    )
    none = confidence_for(
        matched="exact", ambiguous=False, residue_ok=True, entity_count=0
    )
    assert exact > fuzzy
    assert exact > ambiguous
    assert exact > residue
    assert none <= 0.1
    assert 0.0 <= fuzzy <= 1.0


def test_grade_three_tiers() -> None:
    high = confidence_for(
        matched="exact", ambiguous=False, residue_ok=True, entity_count=1
    )
    mid = confidence_for(
        matched="fuzzy", ambiguous=False, residue_ok=True, entity_count=1
    )
    low = confidence_for(
        matched="fuzzy", ambiguous=True, residue_ok=False, entity_count=3
    )
    assert grade_for_confidence(high, high_cost=False) == "execute"
    assert grade_for_confidence(mid, high_cost=False) == "confirm"
    assert grade_for_confidence(low, high_cost=False) == "slow_path"
    # 高代价只降级不升级：高置信也要确认，低置信仍落慢路径
    assert grade_for_confidence(high, high_cost=True) == "confirm"
    assert grade_for_confidence(low, high_cost=True) == "slow_path"
