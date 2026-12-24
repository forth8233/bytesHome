"""V1.7-d 主动分级：proposal 增加 grade/timeout_default。

同时合并双 head：a1b2c3d4e5f6（家庭记忆一期）与 a5b1e9c7d3f2（主链）。
存量提案默认 L2b/skip，保持现有全审批行为不变。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4e5f6a7"
down_revision: str | tuple[str, ...] | None = ("a1b2c3d4e5f6", "a5b1e9c7d3f2")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "proposal",
        sa.Column("grade", sa.String(8), nullable=False, server_default="L2b"),
    )
    op.add_column(
        "proposal",
        sa.Column("timeout_default", sa.String(8), nullable=False, server_default="skip"),
    )


def downgrade() -> None:
    op.drop_column("proposal", "timeout_default")
    op.drop_column("proposal", "grade")
