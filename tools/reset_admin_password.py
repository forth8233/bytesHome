"""Reset the admin member's password to a new randomly generated value.

Usage: backend/.venv/Scripts/python.exe tools/reset_admin_password.py

Picks an 18-char url-safe random password (secrets.token_urlsafe) and hashes it
with the project's argon2 hasher, then writes it to the member table and
verifies the round trip. No plaintext is written to disk (password printed to
stdout once, caller must save it securely).
"""
from __future__ import annotations

import secrets
import sys
from pathlib import Path

import sqlalchemy as sa

BACKEND = Path(__file__).resolve().parent.parent / "backend"
DB_PATH = BACKEND / "data" / "agent.db"

sys.path.insert(0, str(BACKEND))
from app.core.security import hash_password, verify_password  # noqa: E402


def main() -> None:
    if not DB_PATH.exists():
        print(f"DB not found: {DB_PATH}")
        return 1

    new_password = secrets.token_urlsafe(14)  # ~19 chars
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
            sa.text("UPDATE member SET password_hash = :h, locked_until = NULL, "
                    "failed_login_count = 0 WHERE username = 'admin'"),
            {"h": hashed},
        )
    engine.dispose()

    # verify round-trip against the stored hash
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

    print(f"admin password reset OK (id={before[0]})")
    print(f"new password: {new_password}")
    print("lock cleared, failed count reset to 0")
    print("明文未写入磁盘：请立即在安全的地方保存上面的密码")


if __name__ == "__main__":
    sys.exit(main())