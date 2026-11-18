import secrets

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

        generated = not settings.initial_admin_password
        password = settings.initial_admin_password or secrets.token_urlsafe(12)
        session.add(
            Member(
                username=settings.initial_admin_username,
                display_name="Administrator",
                password_hash=hash_password(password),
                role="admin",
            )
        )
        await session.commit()

    if generated:
        # No plaintext anywhere: refusing to mint a throwaway password that would
        # have to live somewhere (file/log). Require the operator to configure it.
        raise RuntimeError(
            "admin account does not exist and INITIAL_ADMIN_PASSWORD is unset: "
            "set INITIAL_ADMIN_PASSWORD in the environment before first start"
        )
