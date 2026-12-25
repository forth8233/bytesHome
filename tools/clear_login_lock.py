"""清除线上 admin 账号的登录锁定（只清 locked_until / failed_login_count，不动密码）。

用法：backend/.venv/Scripts/python.exe tools/clear_login_lock.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import sqlalchemy as sa

DB_PATH = Path(__file__).resolve().parent.parent / "backend" / "data" / "agent.db"


def main() -> None:
    if not DB_PATH.exists():
        print(f"未找到数据库文件: {DB_PATH}")
        return 1
    engine = sa.create_engine(f"sqlite:///{DB_PATH.as_posix()}")
    with engine.begin() as conn:
        # 显示当前锁定状态
        rows = conn.execute(
            sa.text(
                "SELECT id, username, failed_login_count, locked_until FROM member",
            )
        ).fetchall()
        print("当前 member 状态：")
        for r in rows:
            print(
                f"  id={r.id} username={r.username} "
                f"failed_login_count={r.failed_login_count} locked_until={r.locked_until}"
            )

        # 清锁：locked_until 置空，计数清零
        result = conn.execute(
            sa.text(
                "UPDATE member SET locked_until = NULL, failed_login_count = 0 "
                "WHERE locked_until IS NOT NULL"
            )
        )
        print(f"\n清除锁定 {result.rowcount} 行（仅 locked_until 非空的行）。")
    engine.dispose()
    print("解锁完成，密码未改动。")


if __name__ == "__main__":
    sys.exit(main())