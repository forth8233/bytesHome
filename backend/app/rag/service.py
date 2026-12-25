"""RagService：SQLite 内嵌向量存储 + 线性扫描余弦检索。

embedding 全链路 fail-safe：任何失败仅记录 warning，绝不抛异常、绝不影响主链路。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import RagKnowledge
from app.rag.vectors import cos_sim, pack_vec, unpack_vec

logger = structlog.get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def serialize(row: RagKnowledge, score: float | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title,
        "content": row.content,
        "tags": row.tags,
        "member_id": row.member_id,
        "scope": "member" if row.member_id is not None else "global",
        "enabled": row.enabled,
        "embedding_dim": row.embedding_dim,
        "model": row.model,
        "source": row.source,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    } | ({"score": round(score, 3)} if score is not None else {})


class RagService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        config,
        embedder,
        default_top_k: int = 3,
        default_min_score: float = 0.35,
    ) -> None:
        self._session_factory = session_factory
        self._config = config
        self._embedder = embedder
        self._default_top_k = default_top_k
        self._default_min_score = default_min_score
        self._last_embed_error: str | None = None

    def embedding_settings(self) -> dict[str, Any]:
        return self._config.embedding_settings()

    def enabled(self) -> bool:
        return bool(self.embedding_settings().get("enabled"))

    # ---------- 写操作 ----------

    async def upsert(
        self,
        *,
        title: str,
        content: str,
        tags: str = "",
        member_id: int | None = None,
        enabled: bool = True,
        source: str = "manual",
    ) -> dict[str, Any]:
        """按 (member_id, title) 查重后 insert/update；计算 db 侧 embedding（失败保留空向量，条目可存但不被召回）。

        source 仅入库来源标注：新建行用传入 source（手动入口恒 manual），更新行保留原 source。
        """
        async with self._session_factory() as session:
            # SQLite 中 NULL 不参与 UQ：(member_id,title) 由服务层应用层查重兜底
            if member_id is None:
                match_clause = and_(RagKnowledge.member_id.is_(None), RagKnowledge.title == title)
            else:
                match_clause = and_(RagKnowledge.member_id == member_id, RagKnowledge.title == title)
            row = (
                await session.execute(
                    select(RagKnowledge).where(match_clause)
                )
            ).scalars().first()

            created = row is None
            if row is None:
                row = RagKnowledge(
                    title=title,
                    content=content,
                    tags=tags,
                    member_id=member_id,
                    enabled=enabled,
                    source=source,
                )
                session.add(row)
                await session.flush()
            elif source != "manual":
                # 服务层（如自动积累）更新时保留入库来源标注，手动入口更新不覆盖 source
                row.source = source

            embed_warning = ""
            if created or row.content != content:
                result = await self._embed_db(content)
                if result.ok and result.vectors:
                    row.embedding = pack_vec(result.vectors[0])
                    row.embedding_dim = result.dim
                    row.model = f"{result.provider}/{result.model}"
                else:
                    row.embedding = None
                    row.embedding_dim = 0
                    row.model = ""
                    embed_warning = (result.error or "embedding failed") or ""
                    self._last_embed_error = embed_warning
                    logger.warning("rag.embed_warning", title=title, error=embed_warning)

            row.title = title
            row.content = content
            row.tags = tags
            if member_id is not None:
                row.member_id = member_id
            row.enabled = enabled
            row.updated_at = _utcnow()
            await session.commit()
            await session.refresh(row)
            return {"id": row.id, "created": created} | (
                {"embed_warning": embed_warning} if embed_warning else {}
            )

    async def update(
        self,
        entry_id: int,
        *,
        content: str,
        tags: str = "",
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        """按 id 更新正文/标签/启停；正文变化时重算 db 侧 embedding。"""
        async with self._session_factory() as session:
            row = await session.get(RagKnowledge, entry_id)
            if row is None:
                return None
            embed_warning = ""
            if content != row.content:
                result = await self._embed_db(content)
                if result.ok and result.vectors:
                    row.embedding = pack_vec(result.vectors[0])
                    row.embedding_dim = result.dim
                    row.model = f"{result.provider}/{result.model}"
                else:
                    row.embedding = None
                    row.embedding_dim = 0
                    row.model = ""
                    embed_warning = (result.error or "embedding failed") or ""
                    self._last_embed_error = embed_warning
                    logger.warning("rag.embed_warning", entry_id=entry_id, error=embed_warning)
            row.content = content
            row.tags = tags
            if enabled is not None:
                row.enabled = bool(enabled)
            row.updated_at = _utcnow()
            await session.commit()
            await session.refresh(row)
            return serialize(row) | (
                {"embed_warning": embed_warning} if embed_warning else {}
            )

    async def delete(self, entry_id: int) -> bool:
        async with self._session_factory() as session:
            row = await session.get(RagKnowledge, entry_id)
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True

    async def set_enabled(self, entry_id: int, enabled: bool) -> bool:
        async with self._session_factory() as session:
            row = await session.get(RagKnowledge, entry_id)
            if row is None:
                return False
            row.enabled = bool(enabled)
            row.updated_at = _utcnow()
            await session.commit()
            return True

    async def list(
        self,
        *,
        keyword: str = "",
        enabled: bool | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        async with self._session_factory() as session:
            conditions = []
            if keyword:
                like = f"%{keyword}%"
                conditions.append(
                    or_(
                        RagKnowledge.title.like(like),
                        RagKnowledge.content.like(like),
                        RagKnowledge.tags.like(like),
                    )
                )
            if enabled is not None:
                conditions.append(RagKnowledge.enabled == enabled)
            total = (
                await session.execute(
                    select(func.count()).select_from(RagKnowledge).where(*conditions)
                )
            ).scalar_one()
            rows = list(
                (
                    await session.execute(
                        select(RagKnowledge)
                        .where(*conditions)
                        .order_by(RagKnowledge.updated_at.desc())
                        .offset((max(page, 1) - 1) * page_size)
                        .limit(page_size)
                    )
                )
                .scalars()
                .all()
            )
            return {
                "items": [serialize(row) for row in rows],
                "total": int(total),
                "page": page,
                "page_size": page_size,
            }

    async def stats(self) -> dict[str, Any]:
        """无 embedding 依赖的统计：开关/provider/model/总数/维度/最近错误。"""
        settings = self.embedding_settings()
        async with self._session_factory() as session:
            total = (
                await session.execute(select(func.count()).select_from(RagKnowledge))
            ).scalar_one()
            enabled_count = (
                await session.execute(
                    select(func.count())
                    .select_from(RagKnowledge)
                    .where(RagKnowledge.enabled.is_(True))
                )
            ).scalar_one()
            dim_row = (
                await session.execute(
                    select(func.max(RagKnowledge.embedding_dim)).where(
                        RagKnowledge.embedding_dim.isnot(None),
                        RagKnowledge.embedding_dim > 0,
                    )
                )
            ).scalar_one()
        return {
            "enabled": bool(settings.get("enabled")),
            "provider": settings.get("provider"),
            "model": settings.get("model"),
            "top_k": int(settings.get("top_k") or self._default_top_k),
            "min_score": float(settings.get("min_score") or self._default_min_score),
            "total": int(total),
            "enabled_count": int(enabled_count),
            "embedding_dim": int(dim_row or 0),
            "last_embed_error": self._last_embed_error,
        }

    # ---------- 检索 ----------

    async def search(
        self,
        query: str,
        *,
        member_id: int | None = None,
        top_k: int | None = None,
        min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        """语义召回：开关关闭、向量化失败或空查询 → []。"""
        settings = self.embedding_settings()
        if not settings.get("enabled"):
            return []
        if not query:
            return []

        result = await self._embed_query(query)
        if not result.ok or not result.vectors:
            self._last_embed_error = result.error
            logger.warning("rag.embed_query_failed", error=result.error)
            return []
        query_vec = result.vectors[0]
        query_dim = result.dim

        top_k = int(top_k or self._default_top_k)
        min_score = float(min_score if min_score is not None else self._default_min_score)
        dim_field = query_dim  # 每行比对 embedding_dim，不符即跳过

        async with self._session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(RagKnowledge).where(
                            RagKnowledge.enabled.is_(True),
                            RagKnowledge.embedding.isnot(None),
                            or_(
                                RagKnowledge.member_id.is_(None),
                                RagKnowledge.member_id == member_id,
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )

        scored: list[tuple[float, RagKnowledge]] = []
        for row in rows:
            if row.embedding_dim != dim_field or not row.embedding:
                continue  # 维度不符/空向量：跳过，防 array.frombytes 拆包异常
            try:
                vec = unpack_vec(row.embedding, row.embedding_dim)
            except (ValueError, TypeError):
                logger.warning("rag.embed_unpack_failed", entry_id=row.id)
                continue
            score = cos_sim(query_vec, vec)
            if score == float("-inf") or score < min_score:
                continue
            scored.append((score, row))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [serialize(row, score) for score, row in scored[:top_k]]

    async def _embed_query(self, text: str):
        return await self._embedder.embed_one(text, side="query")

    async def _embed_db(self, text: str):
        return await self._embedder.embed_one(text, side="db")