from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from app.agent.grading import decide_grade, suggest_grade_adjustment


def test_grade_matrix() -> None:
    assert decide_grade(0.9, "low")["grade"] == "L1"
    assert decide_grade(0.9, "low")["timeout_default"] == "execute"
    # 原 L2a 已并入 L2b：中置信低代价也需确认，超时不执行
    assert decide_grade(0.6, "low")["grade"] == "L2b"
    assert decide_grade(0.6, "low")["timeout_default"] == "skip"
    assert decide_grade(0.95, "high")["grade"] == "L2b"
    assert decide_grade(0.95, "high")["timeout_default"] == "skip"
    assert decide_grade(0.6, "high")["grade"] == "L2b"
    assert decide_grade(0.3, "low")["grade"] == "L3"
    assert decide_grade(0.3, "high")["grade"] == "L3"


def test_hard_rules() -> None:
    # 老人/儿童房不进 L1
    assert decide_grade(0.99, "low", room_type="elderly")["grade"] == "L2b"
    assert decide_grade(0.99, "low", room_type="child")["grade"] == "L2b"
    # 安防封顶 L2b
    assert decide_grade(0.99, "low", action_kind="security")["grade"] == "L2b"
    # 关机类与覆盖手动不进 L1/L2a
    assert decide_grade(0.99, "low", action_kind="shutdown")["grade"] == "L2b"
    assert decide_grade(0.7, "low", overrides_manual=True)["grade"] == "L2b"
    # 硬规则不放松低置信
    assert decide_grade(0.3, "low", room_type="elderly")["grade"] == "L3"
    # 显式指令绕过分级
    explicit = decide_grade(0.1, "high", action_kind="security", explicit=True)
    assert explicit["grade"] == "explicit" and explicit["timeout_default"] == "execute"


def test_suggest_grade_adjustment() -> None:
    up = suggest_grade_adjustment("L2b", ["rejected"] + ["approved"] * 5)
    assert up["suggested_grade"] == "L1" and up["changed"] is True
    down = suggest_grade_adjustment("L2b", ["approved", "rejected", "undone", "rejected"])
    assert down["suggested_grade"] == "L3" and down["changed"] is True
    # 历史 L2a 按 L2b 处理
    legacy = suggest_grade_adjustment("L2a", ["approved", "rejected", "undone", "rejected"])
    assert legacy["current_grade"] == "L2b" and legacy["suggested_grade"] == "L3"
    keep = suggest_grade_adjustment("L2b", ["approved"] * 4)
    assert keep["changed"] is False
    assert suggest_grade_adjustment("L1", ["approved"] * 9)["changed"] is False
    assert suggest_grade_adjustment("L3", ["rejected"] * 5)["changed"] is False
    with pytest.raises(ValueError):
        suggest_grade_adjustment("L9", [])


def test_migration_upgrade_downgrade(tmp_path) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = (
        Path(__file__).resolve().parent.parent
        / "alembic" / "versions" / "b2c3d4e5f6a7_proposal_grading.py"
    )
    spec = importlib.util.spec_from_file_location("grading_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert set(migration.down_revision) == {"a1b2c3d4e5f6", "a5b1e9c7d3f2"}

    engine = create_engine(f"sqlite:///{tmp_path}/mig.db")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE proposal (id INTEGER PRIMARY KEY, status VARCHAR(16))"))
        conn.execute(text("INSERT INTO proposal VALUES (1, 'pending')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            migration.upgrade()
        cols = {c["name"] for c in inspect(conn).get_columns("proposal")}
        assert {"grade", "timeout_default"} <= cols
        row = conn.execute(text("SELECT grade, timeout_default FROM proposal")).one()
        assert row == ("L2b", "skip")  # 存量默认保持全审批
        with Operations.context(ctx):
            migration.downgrade()
        cols = {c["name"] for c in inspect(conn).get_columns("proposal")}
        assert "grade" not in cols and "timeout_default" not in cols
