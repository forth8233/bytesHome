import os
from pathlib import Path

TEST_DB = Path(__file__).resolve().parent.parent / "data" / "test_agent.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"
os.environ["AUTO_CREATE_SCHEMA"] = "true"
os.environ["INITIAL_ADMIN_PASSWORD"] = "test-password-123"
os.environ["APP_SECRET_KEY"] = "test-secret-key"
os.environ["APP_ENCRYPTION_KEY"] = ""
# 测试绝不连真实 Home Assistant：占位地址 + 空令牌使适配器直接跳过启动
os.environ["HA_BASE_URL"] = "http://127.0.0.1:1"
os.environ["HA_TOKEN"] = ""

import pytest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _clean_database():
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{TEST_DB}{suffix}")
        if path.exists():
            path.unlink()
    yield


@pytest.fixture(scope="session")
def created_schema(_clean_database):
    """确保 DB 建表：供直连 SessionFactory 的纯服务单测（不希望走 app 启动）使用。"""
    import asyncio

    from app.db.session import init_db

    asyncio.run(init_db())
    yield


@pytest.fixture(scope="session")
def client(_clean_database):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def admin_token(client) -> str:
    response = client.post(
        "/api/auth/login", json={"username": "admin", "password": "test-password-123"}
    )
    if response.status_code == 401:
        # bootstrap._ensure_admin 只在 Member 表为空时播种 admin；纯服务单测若先插入了
        # member 行，lifespan 会跳过播种 → 这里兜底补种后重试登录。
        _seed_admin()
        response = client.post(
            "/api/auth/login", json={"username": "admin", "password": "test-password-123"}
        )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _seed_admin() -> None:
    """按 INITIAL_ADMIN_PASSWORD 补种 admin（不在任何工程文件落明文）。"""
    import asyncio

    async def _seed() -> None:
        from sqlalchemy import select

        from app.core.config import get_settings
        from app.core.security import hash_password
        from app.db.models import Member
        from app.db.session import SessionFactory

        settings = get_settings()
        if not settings.initial_admin_password:
            return
        async with SessionFactory() as session:
            admin = await session.scalar(
                select(Member).where(Member.username == settings.initial_admin_username)
            )
            if admin is None:
                session.add(
                    Member(
                        username=settings.initial_admin_username,
                        display_name="Administrator",
                        password_hash=hash_password(settings.initial_admin_password),
                        role="admin",
                    )
                )
                await session.commit()

    asyncio.run(_seed())


@pytest.fixture(scope="session")
def auth_headers(admin_token) -> dict[str, str]:
    return {"Authorization": f"Bearer {admin_token}"}
