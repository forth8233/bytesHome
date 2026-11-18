"""Set the admin member's password to a caller-provided value.

Usage: backend/.venv/Scripts/python.exe tools/set_admin_password.py <password>

Hashes the password with the project's argon2 hasher, writes it to the member
table (clearing any lock), and verifies the round trip.

明文不落盘：不写入任何工程文件，由调用者自行保管密码。
"""
from __future__ import annotations

import sys
from pathlib import Path

import sqlalchemy as sa

BACKEND = Path(__file__).resolve().parent.parent / "backend"
DB_PATH = BACKEND / "data" / "agent.db"

sys.path.insert(0, str(BACKEND))
from app.core.security import hash_password, verify_password  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: set_admin_password.py <password>")
        return 1
    new_password = sys.argv[1]
    if len(new_password) < 8:
        print("password must be at least 8 characters")
        return 1
    if not DB_PATH.exists():
        print(f"DB not found: {DB_PATH}")
        return 1

    hashed = hash_password(new_password)

    engine = sa.create_engine(f"sqlite:///{DB_PATH.as_posix()}")
    with engine.begin() as conn:
        before = conn.execute(
            sa.text("SELECT id, username FROM member WHERE username = 'admin'")
        ).fetchone()
        if before is None:
            print("admin member not found")
            return 1
        conn.execute(
            sa.text(
                "UPDATE member SET password_hash = :h, locked_until = NULL, "
                "failed_login_count = 0 WHERE username = 'admin'"
            ),
            {"h": hashed},
        )
    engine.dispose()

    engine = sa.create_engine(f"sqlite:///{DB_PATH.as_posix()}")
    with engine.connect() as conn:
        row = conn.execute(
            sa.text("SELECT password_hash FROM member WHERE username = 'admin'")
        ).fetchone()
    engine.dispose()
    ok = verify_password(new_password, row[0]) if row else False
    if not ok:
        print("FATAL: written hash does not verify against new password")
        return 1

    print(f"admin password set OK (id={before[0]})")
    print("lock cleared, failed count reset to 0")
    print("明文未写入磁盘：请自行在安全的地方保存该密码")
    return 0


if __name__ == "__main__":
    sys.exit(main())