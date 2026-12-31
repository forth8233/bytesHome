import structlog
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.security import hash_password
from app.db.models import Member
from app.db.session import SessionFactory
from app.services.config_service import ConfigService

logger = structlog.get_logger(__name__)


async def bootstrap(config: ConfigService) -> None:
    await config.seed_defaults()
    await _ensure_admin()


async def _ensure_admin() -> None:
    settings = get_settings()
    async with SessionFactory() as session:
        existing = await session.scalar(select(func.count()).select_from(Member))
        if existing:
            return

        if not settings.initial_admin_password:
            # 先校验后落库：未设密码绝不创建随机密码管理员锁死系统
            raise RuntimeError(
                "admin account does not exist and INITIAL_ADMIN_PASSWORD is unset: "
                "set INITIAL_ADMIN_PASSWORD in the environment before first start"
            )
        password = settings.initial_admin_password
        session.add(
            Member(
                username=settings.initial_admin_username,
                display_name="Administrator",
                password_hash=hash_password(password),
                role="admin",
            )
        )
        await session.commit()
