"""合并双 head：V2.3 空间中心管理与 RAG 常识库

两条迁移线各自成 head：
- f1a2b3c4d5e6（V2.3 空间中心管理，接在 e5f6a7b8c9d0 之后）
- f8c2e7a4b1d9（RAG 常识库，接在 a5b1e9c7d3f2 之后）

两条线改的表互不重叠，本迁移只合并 head，不改 schema。
"""

from collections.abc import Sequence

revision: str = "c9d0e1f2a3b4"
down_revision: str | tuple[str, ...] | None = ("f1a2b3c4d5e6", "f8c2e7a4b1d9")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
