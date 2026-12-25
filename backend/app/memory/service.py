from __future__ import annotations

import json
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (HabitSuppression, Member, MemberPreference,
                           Space, UserFeedback, utcnow)
from app.services.audit import add_audit

# 值类型白名单
VALID_VALUE_TYPES = {
    "text",
    "number",
    "number_range",
    "boolean",
    "string_enum",
    "json",
}
VALID_SOURCES = {"manual", "llm", "rule", "voice"}
VALID_SCOPES = {"member", "home", "global", "space"}
# 8 类家庭记忆；空字符串兼容存量未分类数据
VALID_CATEGORIES = {
    "member",
    "lifestyle",
    "routine",
    "environment",
    "space",
    "event",
    "device",
    "energy",
}


def _validate_category(category: str) -> None:
    if category and category not in VALID_CATEGORIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 category")


# key 首段 -> 8 类家庭记忆 category；抽取未声明分类时的兜底映射
DOMAIN_CATEGORY = {
    "member": "member",
    "lifestyle": "lifestyle",
    "routine": "routine",
    "climate": "environment",
    "light": "environment",
    "cover": "environment",
    "curtain": "environment",
    "environment": "environment",
    "space": "space",
    "event": "event",
    "scene": "device",
    "device": "device",
    "media": "device",
    "energy": "energy",
}


def infer_category(key: str, declared: str = "") -> str:
    """抽取条目声明了合法 category 就用它，否则按 key 首段域映射；仍未知则留空。"""
    value = (declared or "").strip().lower()
    if value in VALID_CATEGORIES:
        return value
    return DOMAIN_CATEGORY.get(_derive_domain(key).lower(), "")


def _derive_domain(key: str) -> str:
    return key.split(".", 1)[0] if "." in key else key


def _validate_value(value_type: str, value_json: str | None) -> None:
    """校验 value_json 是否与 value_type 匹配；todo 处理导入的场景."""
    if value_json is None or value_json == "":
        return  # 仅文本偏好允许空结构化值
    try:
        parsed = json.loads(value_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"value_json 不是合法 JSON: {exc.msg}",
        ) from exc
    if value_type == "number":
        if not isinstance(parsed, (int, float)) or isinstance(parsed, bool):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "value_type=number 需要数字 value_json",
            )
    elif value_type == "number_range":
        if (
            not isinstance(parsed, list)
            or len(parsed) != 2
            or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in parsed)
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "value_type=number_range 需要 [lo, hi] 形式 JSON 数组",
            )
    elif value_type == "boolean":
        if not isinstance(parsed, bool):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "value_type=boolean 需要 true/false JSON",
            )
    elif value_type == "json":
        # 任意合法 JSON 均可
        pass


def _serialize_preference(row: MemberPreference) -> dict[str, Any]:
    return {
        "id": row.id,
        "member_id": row.member_id,
        "key": row.key,
        "value": row.value,
        "domain": row.domain,
        "source": row.source,
        "confidence": row.confidence,
        "scope": row.scope,
        "value_type": row.value_type,
        "value_json": row.value_json,
        "category": row.category,
        "valid_until": row.valid_until.isoformat() if row.valid_until else None,
        "evidence_count": row.evidence_count,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _serialize_feedback(row: UserFeedback) -> dict[str, Any]:
    return {
        "id": row.id,
        "member_id": row.member_id,
        "event_type": row.event_type,
        "action_signature": row.action_signature,
        "decision": row.decision,
        "count": row.count,
        "consecutive_rejects": row.consecutive_rejects,
        "last_triggered_at": row.last_triggered_at.isoformat()
        if row.last_triggered_at
        else None,
    }


# ---- 习惯抑制标记（V2.0 8.3：删除后防重学，可解除） ----

def _serialize_suppression(row: HabitSuppression) -> dict[str, Any]:
    return {
        "id": row.id, "key": row.key, "scope": row.scope,
        "member_id": row.member_id, "category": row.category,
        "created_by": row.created_by,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def active_suppression(session: AsyncSession, *, key: str, scope: str,
                             member_id: int | None = None,
                             now: datetime | None = None
                             ) -> HabitSuppression | None:
    """活跃抑制标记：key+scope 命中且未过期；member 层还须成员一致，
    space/home/global 层不分成员（删的是全屋习惯）。"""
    current = now or utcnow()
    rows = (await session.scalars(
        select(HabitSuppression).where(
            HabitSuppression.key == key,
            HabitSuppression.scope == scope))).all()
    for row in rows:
        if row.expires_at is not None and row.expires_at <= current:
            continue
        if scope == "member" and member_id is not None \
                and row.member_id != member_id:
            continue
        return row
    return None


async def write_suppression(session: AsyncSession, *, key: str, scope: str,
                            member_id: int | None, category: str = "",
                            created_by: int | None = None,
                            expires_at: datetime | None = None
                            ) -> HabitSuppression:
    existing = await session.scalar(
        select(HabitSuppression).where(
            HabitSuppression.key == key, HabitSuppression.scope == scope,
            HabitSuppression.member_id == member_id))
    if existing is not None:
        existing.category = category or existing.category
        existing.created_by = created_by
        existing.expires_at = expires_at
        return existing
    row = HabitSuppression(key=key, scope=scope, member_id=member_id,
                           category=category, created_by=created_by,
                           expires_at=expires_at)
    session.add(row)
    return row


async def list_suppressions(session: AsyncSession, actor: Member
                            ) -> list[dict[str, Any]]:
    rows = (await session.scalars(
        select(HabitSuppression).order_by(HabitSuppression.id))).all()
    if actor.role != "admin":
        rows = [r for r in rows if r.member_id == actor.id
                or r.scope in ("space", "home", "global")]
    return [_serialize_suppression(r) for r in rows]


async def release_suppression(session: AsyncSession, actor: Member,
                              suppression_id: int, *, ip: str = ""
                              ) -> dict[str, Any]:
    """解除抑制标记（本人或管理员；空间/家庭层管理员或创建者）。解除后可重学。"""
    row = await session.get(HabitSuppression, suppression_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "suppression not found")
    if actor.role != "admin" and row.member_id != actor.id \
            and row.created_by != actor.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只能解除自己的抑制标记")
    snapshot = _serialize_suppression(row)
    await session.delete(row)
    add_audit(session, member_id=actor.id,
              action="memory.suppression_released",
              target=f"suppression:{suppression_id}",
              detail={"key": snapshot["key"], "scope": snapshot["scope"]},
              ip=ip)
    await session.commit()
    return {"released": True, "suppression": snapshot}


class MemoryService:
    """结构化长期记忆：成员偏好与反馈，只经 API 读写，不落向量库。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_preferences(self, member_id: int) -> list[dict[str, Any]]:
        rows = (
            await self._session.scalars(
                select(MemberPreference)
                .where(MemberPreference.member_id == member_id)
                .order_by(MemberPreference.key)
            )
        ).all()
        return [_serialize_preference(row) for row in rows]

    async def upsert_preference(
        self,
        member_id: int,
        key: str,
        value: str,
        *,
        value_type: str = "text",
        value_json: str | None = None,
        source: str = "manual",
        confidence: float = 1.0,
        scope: str = "member",
        category: str = "",
        valid_until: datetime | None = None,
    ) -> dict[str, Any]:
        if value_type not in VALID_VALUE_TYPES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 value_type")
        if source not in VALID_SOURCES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 source")
        if scope not in VALID_SCOPES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 scope")
        _validate_category(category)
        if not (0.0 <= confidence <= 1.0):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "confidence 需在 0~1")
        _validate_value(value_type, value_json)

        # 8.3 抑制标记：非手动学习写入命中标记跳过防重学；
        # 手动重新添加视为显式解除标记。
        suppression = await active_suppression(
            self._session, key=key, scope=scope, member_id=member_id)
        if suppression is not None:
            if source != "manual":
                return {"suppressed": True, "key": key, "scope": scope,
                        "suppression_id": suppression.id}
            await self._session.delete(suppression)
            await self._session.flush()

        row = await self._session.scalar(
            select(MemberPreference).where(
                MemberPreference.member_id == member_id, MemberPreference.key == key
            )
        )
        if row is None:
            row = MemberPreference(
                member_id=member_id,
                key=key,
                value=value,
                domain=_derive_domain(key),
                value_type=value_type,
                value_json=value_json,
                source=source,
                confidence=confidence,
                scope=scope,
                category=category,
                valid_until=valid_until,
            )
            self._session.add(row)
        else:
            row.value = value
            row.domain = _derive_domain(key)
            row.value_type = value_type
            row.value_json = value_json
            row.source = source
            row.confidence = confidence
            row.scope = scope
            # 抽取等自动写入未给出分类时，保留已有分类，避免把已归类习惯冲回未分类
            row.category = category or row.category
            row.valid_until = valid_until
            row.updated_at = utcnow()
        await self._session.commit()
        await self._session.refresh(row)
        return _serialize_preference(row)

    async def update_preference(
        self,
        member_id: int,
        pref_id: int,
        *,
        key: str | None = None,
        value: str | None = None,
        value_type: str | None = None,
        value_json: str | None = None,
        source: str | None = None,
        confidence: float | None = None,
        scope: str | None = None,
        category: str | None = None,
        valid_until: datetime | None = None,
    ) -> dict[str, Any]:
        row = await self._require_preference(member_id, pref_id)
        if key is not None and key != row.key:
            clash = await self._session.scalar(
                select(MemberPreference).where(
                    MemberPreference.member_id == member_id,
                    MemberPreference.key == key,
                    MemberPreference.id != pref_id,
                )
            )
            if clash is not None:
                raise HTTPException(status.HTTP_409_CONFLICT, "preference key already exists")
            row.key = key
            row.domain = _derive_domain(key)
        if value is not None:
            row.value = value
        if value_type is not None:
            if value_type not in VALID_VALUE_TYPES:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 value_type")
            row.value_type = value_type
            _validate_value(row.value_type, row.value_json if value_json is None else value_json)
        if value_json is not None:
            _validate_value(row.value_type, value_json)
            row.value_json = value_json
        if source is not None:
            if source not in VALID_SOURCES:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 source")
            row.source = source
        if confidence is not None:
            if not (0.0 <= confidence <= 1.0):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "confidence 需在 0~1")
            row.confidence = confidence
        if scope is not None:
            if scope not in VALID_SCOPES:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 scope")
            row.scope = scope
        if category is not None:
            _validate_category(category)
            row.category = category
        if valid_until is not None:
            row.valid_until = valid_until
        row.updated_at = utcnow()
        await self._session.commit()
        await self._session.refresh(row)
        return _serialize_preference(row)

    async def delete_preference(self, member_id: int, pref_id: int) -> None:
        row = await self._require_preference(member_id, pref_id)
        await write_suppression(
            self._session, key=row.key, scope=row.scope,
            member_id=row.member_id, category=row.category,
            created_by=member_id)
        await self._session.delete(row)
        await self._session.commit()

    async def delete_preference_by_key(self, member_id: int, key: str) -> bool:
        """按 key 删除偏好（供自动记忆通道 withdraw 使用），返回是否存在。"""
        row = await self._session.scalar(
            select(MemberPreference).where(
                MemberPreference.member_id == member_id, MemberPreference.key == key
            )
        )
        if row is None:
            return False
        await self._session.delete(row)
        await self._session.commit()
        return True

    async def list_feedback(self, member_id: int, limit: int = 100) -> list[dict[str, Any]]:
        rows = (
            await self._session.scalars(
                select(UserFeedback)
                .where(UserFeedback.member_id == member_id)
                .order_by(UserFeedback.last_triggered_at.desc())
                .limit(limit)
            )
        ).all()
        return [_serialize_feedback(row) for row in rows]

    async def purge(
        self,
        actor: Member,
        *,
        target_member_id: int | None,
        ip: str = "",
    ) -> dict[str, Any]:
        """清空记忆需要二次确认；未指定成员时清空全部成员。"""
        pref_filters = [] if target_member_id is None else [MemberPreference.member_id == target_member_id]
        feedback_filters = [] if target_member_id is None else [UserFeedback.member_id == target_member_id]

        pref_count = await self._session.scalar(
            select(func.count()).select_from(MemberPreference).where(*pref_filters)
        )
        feedback_count = await self._session.scalar(
            select(func.count()).select_from(UserFeedback).where(*feedback_filters)
        )
        await self._session.execute(delete(MemberPreference).where(*pref_filters))
        await self._session.execute(delete(UserFeedback).where(*feedback_filters))
        suppression_filters = ([] if target_member_id is None
                               else [HabitSuppression.member_id
                                     == target_member_id])
        await self._session.execute(
            delete(HabitSuppression).where(*suppression_filters))
        add_audit(
            self._session,
            member_id=actor.id,
            action="memory.purge",
            target="all" if target_member_id is None else f"member:{target_member_id}",
            detail={
                "preferences": int(pref_count or 0),
                "feedback": int(feedback_count or 0),
                "scope": "all" if target_member_id is None else "member",
            },
            ip=ip,
        )
        await self._session.commit()
        return {
            "purged_preferences": int(pref_count or 0),
            "purged_feedback": int(feedback_count or 0),
            "scope": "all" if target_member_id is None else "member",
            "member_id": target_member_id,
        }

    async def _require_preference(self, member_id: int, pref_id: int) -> MemberPreference:
        row = await self._session.get(MemberPreference, pref_id)
        if row is None or row.member_id != member_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "preference not found")
        return row


# ---- V1.7-b 空间记忆：空间 × 时段 × 维度画像（只记忆与标注，不执行动作） ----

VALID_TIME_BUCKETS = {
    "dawn",
    "morning",
    "noon",
    "afternoon",
    "evening",
    "night",
    "midnight",
}
# 维度 -> 家庭记忆 category
SPACE_DIMENSION_CATEGORIES = {
    "climate_temp": "environment",
    "climate_mode": "environment",
    "light": "environment",
    "curtain": "environment",
    "fresh_air": "environment",
    "humidity": "environment",
    "media": "device",
}
VALID_SPACE_DIMENSIONS = set(SPACE_DIMENSION_CATEGORIES)


def _readiness(evidence_count: int) -> str:
    if evidence_count >= 7:
        return "auto"
    if evidence_count >= 3:
        return "propose"
    return "observe"


def _space_key(space_id: int, time_bucket: str, dimension: str) -> str:
    return f"space.{space_id}.{time_bucket}.{dimension}"


# ---- 抽取聚合与季节（学习闭环轮）----
# 最小改动：不加表不改 key。value 仍存聚合后的字符串（旧调用方无感），
# value_json 存 {"samples": [...], "season_samples": {season: [...]},
#                "season_values": {season: value}}。
# climate_temp 数值维度按中位数聚合；其余维度按季节记最近值。
# 旧行 value_json 为空：首次新观察时把旧 value 作为一个历史样本并入。

VALID_SEASONS = {"summer", "winter", "transition"}
NUMERIC_SPACE_DIMENSIONS = {"climate_temp"}
_MAX_SAMPLES = 50


def season_for(month: int) -> str:
    """按月份分季节：6-8 夏、12/1/2 冬、其余过渡季。"""
    if month in (6, 7, 8):
        return "summer"
    if month in (12, 1, 2):
        return "winter"
    return "transition"


def _fmt_number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(round(value, 1))


def _load_profile_meta(row: MemberPreference) -> dict[str, Any]:
    if row.value_json:
        try:
            meta = json.loads(row.value_json)
        except (ValueError, TypeError):
            meta = None
        if isinstance(meta, dict) and (
            "samples" in meta or "season_values" in meta
            or "season_samples" in meta or "season_last_seen" in meta
        ):
            return meta
    # 向后兼容：旧行只有 value 字符串，作为一个历史样本
    return {"samples": [row.value] if row.value else [], "season_samples": {},
            "season_values": {}}


def _aggregated_value(dimension: str, meta: dict[str, Any], season: str,
                      fallback: str) -> tuple[str, str, int]:
    """返回 (生效值, 生效季节来源, 样本数)：同季优先，无同季回退全样本/最近值。"""
    if dimension in NUMERIC_SPACE_DIMENSIONS:
        season_samples = (meta.get("season_samples") or {}).get(season) or []
        samples = season_samples or (meta.get("samples") or [])
        numbers = []
        for sample in samples:
            try:
                numbers.append(float(sample))
            except (TypeError, ValueError):
                continue
        if numbers:
            source = season if season_samples else "all"
            return _fmt_number(median(numbers)), source, len(numbers)
        return fallback, "all", 0
    season_values = meta.get("season_values") or {}
    if season in season_values:
        return str(season_values[season]), season, len(meta.get("samples") or [])
    return fallback, "all", len(meta.get("samples") or [])


async def record_space_observation(
    session: AsyncSession,
    space_id: int,
    time_bucket: str,
    dimension: str,
    value: str,
    source: str = "rule",
    *,
    now: datetime | None = None,
    season: str | None = None,
) -> dict[str, Any]:
    """记录一次空间状态观察：新建 evidence_count=1，已存在则累加证据。

    climate_temp 按样本中位数聚合（同季样本优先），其余维度按季节记最近值；
    value 字段存当前季节生效的聚合值，样本与季节数据存 value_json。
    """
    if time_bucket not in VALID_TIME_BUCKETS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 time_bucket")
    if dimension not in VALID_SPACE_DIMENSIONS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 dimension")
    if source not in VALID_SOURCES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 source")
    current = now or utcnow()
    season = season or season_for(current.month)
    if season not in VALID_SEASONS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 season")
    space = await session.get(Space, space_id)
    if space is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "space not found")
    # MemberPreference.member_id 非空：画像挂空间主成员，无则挂最早成员
    owner_id = space.primary_member_id
    if owner_id is None:
        owner_id = await session.scalar(select(Member.id).order_by(Member.id).limit(1))
    if owner_id is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "无成员可承载空间画像")

    key = _space_key(space_id, time_bucket, dimension)
    suppression = await active_suppression(session, key=key, scope="space")
    if suppression is not None:
        # 8.3：被删除的空间习惯不重学（解除标记后恢复）
        return {"suppressed": True, "key": key, "space_id": space_id,
                "time_bucket": time_bucket, "dimension": dimension,
                "suppression_id": suppression.id}
    row = await session.scalar(
        select(MemberPreference).where(
            MemberPreference.scope == "space", MemberPreference.key == key
        )
    )
    if row is None:
        meta: dict[str, Any] = {"samples": [], "season_samples": {}, "season_values": {},
                                "evidence_days": [current.date().isoformat()]}
        row = MemberPreference(
            member_id=owner_id,
            key=key,
            value=value,
            domain="space",
            source=source,
            scope="space",
            category=SPACE_DIMENSION_CATEGORIES[dimension],
            evidence_count=1,
        )
        session.add(row)
    else:
        meta = _load_profile_meta(row)
        row.source = source
        row.category = SPACE_DIMENSION_CATEGORIES[dimension]
        # M0/F1：同一空间/时段/维度每个自然日最多计 1 条证据（V2.0 3.2）
        evidence_days = list(meta.get("evidence_days") or [])
        today = current.date().isoformat()
        if today not in evidence_days:
            row.evidence_count = (row.evidence_count or 0) + 1
            evidence_days.append(today)
            meta["evidence_days"] = evidence_days[-90:]
        row.updated_at = current
    samples = list(meta.get("samples") or [])
    samples.append(value)
    meta["samples"] = samples[-_MAX_SAMPLES:]
    season_samples = dict(meta.get("season_samples") or {})
    season_samples[season] = (list(season_samples.get(season) or []) + [value])[-_MAX_SAMPLES:]
    meta["season_samples"] = season_samples
    season_values = dict(meta.get("season_values") or {})
    season_values[season] = value
    meta["season_values"] = season_values
    # F8：逐季记录最近出现日期，衰减只在当季累计未出现天数
    season_last_seen = dict(meta.get("season_last_seen") or {})
    season_last_seen[season] = current.date().isoformat()
    meta["season_last_seen"] = season_last_seen
    row.value_json = json.dumps(meta, ensure_ascii=False)
    row.value, value_season, sample_count = _aggregated_value(dimension, meta, season, value)
    await session.commit()
    await session.refresh(row)
    result = _serialize_preference(row)
    result.update(
        space_id=space_id,
        time_bucket=time_bucket,
        dimension=dimension,
        readiness=_readiness(row.evidence_count),
        season=season,
        value_season=value_season,
        sample_count=sample_count,
    )
    return result


async def get_space_profile(
    session: AsyncSession,
    space_id: int,
    time_bucket: str | None = None,
    *,
    now: datetime | None = None,
    season: str | None = None,
) -> list[dict[str, Any]]:
    """读取空间画像（可按时段过滤），标注 readiness，仅标注不执行。

    生效值同季优先、无同季回退全样本聚合/最近值；旧行（无样本结构）原样返回 value。
    """
    if time_bucket is not None and time_bucket not in VALID_TIME_BUCKETS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 time_bucket")
    season = season or season_for((now or utcnow()).month)
    if season not in VALID_SEASONS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "未知 season")
    rows = (
        await session.scalars(
            select(MemberPreference)
            .where(
                MemberPreference.scope == "space",
                MemberPreference.key.like(f"space.{space_id}.%"),
            )
            .order_by(MemberPreference.key)
        )
    ).all()
    profile: list[dict[str, Any]] = []
    for row in rows:
        parts = row.key.split(".")
        if len(parts) != 4:
            continue
        bucket, dimension = parts[2], parts[3]
        if time_bucket is not None and bucket != time_bucket:
            continue
        meta = _load_profile_meta(row)
        value, value_season, sample_count = _aggregated_value(
            dimension, meta, season, row.value
        )
        profile.append(
            {
                "id": row.id,
                "space_id": space_id,
                "time_bucket": bucket,
                "dimension": dimension,
                "value": value,
                "season": season,
                "value_season": value_season,
                "sample_count": sample_count,
                "category": row.category,
                "evidence_count": row.evidence_count,
                "readiness": _readiness(row.evidence_count or 0),
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )
    return profile


def _marked_seasons(meta: dict[str, Any]) -> set[str]:
    marked: set[str] = set()
    for field in ("season_samples", "season_values", "season_last_seen"):
        values = meta.get(field)
        if isinstance(values, dict):
            marked |= {s for s in values if s in VALID_SEASONS}
    return marked


def _in_season_unseen_days(
    meta: dict[str, Any], season: str, fallback: datetime, now: datetime
) -> int:
    """当季累计未出现天数：只数 (最近出现日, 今天] 中属于当季的日历日。

    最近出现日优先取逐季记录 season_last_seen（F8 起写入），存量行回退
    updated_at。非当季的日子不计数，换季偏好不会在淡季被衰减清掉。
    """
    last_seen = fallback.date()
    raw = (meta.get("season_last_seen") or {}).get(season)
    if isinstance(raw, str):
        try:
            last_seen = datetime.fromisoformat(raw).date()
        except ValueError:
            pass
    today = now.date()
    if today <= last_seen:
        return 0
    # 按月整段计数，避免逐日循环（跨年长间隔也只需遍历月份）
    days = 0
    cursor = last_seen + timedelta(days=1)
    while cursor <= today:
        if cursor.month == 12:
            month_end = cursor.replace(day=31)
        else:
            month_end = cursor.replace(month=cursor.month + 1, day=1) - timedelta(days=1)
        segment_end = min(month_end, today)
        if season_for(cursor.month) == season:
            days += (segment_end - cursor).days + 1
        cursor = segment_end + timedelta(days=1)
    return days


async def decay_space_profiles(
    session: AsyncSession,
    now: datetime | None = None,
) -> dict[str, int]:
    """画像衰减：30 天未出现证据减半，90 天未出现且证据<=1 删除。

    F8 季节衰减：带季节标记的样本只在当季累计未出现天数（见
    _in_season_unseen_days），非当季冻结——不减半、不删除；无季节标记
    的存量行保持原行为（按 updated_at 日历天数）。
    衰减不刷新 updated_at，否则条目永远到不了 90 天删除线。
    """
    now = now or utcnow()
    current_season = season_for(now.month)
    rows = (
        await session.scalars(
            select(MemberPreference).where(MemberPreference.scope == "space")
        )
    ).all()
    decayed = deleted = frozen = 0
    for row in rows:
        if row.updated_at is None:
            continue
        meta = _load_profile_meta(row)
        marked = _marked_seasons(meta)
        if marked:
            if current_season not in marked:
                frozen += 1
                continue
            unseen_days = _in_season_unseen_days(
                meta, current_season, row.updated_at, now
            )
        else:
            unseen_days = (now - row.updated_at).days
        if unseen_days >= 90 and (row.evidence_count or 0) <= 1:
            await session.delete(row)
            deleted += 1
        elif unseen_days >= 30 and (row.evidence_count or 0) > 0:
            row.evidence_count = (row.evidence_count or 0) // 2
            decayed += 1
    await session.commit()
    return {"scanned": len(rows), "decayed": decayed, "deleted": deleted,
            "frozen": frozen}


async def run_periodic_decay(session_factory, *, interval_seconds: float = 86400.0,
                             initial_delay_seconds: float = 60.0) -> None:
    """空间画像衰减每日调度（V1.8 二期）：失败只记日志，不阻塞主流程。"""
    import asyncio

    import structlog

    log = structlog.get_logger(__name__)
    await asyncio.sleep(initial_delay_seconds)
    while True:
        try:
            async with session_factory() as session:
                result = await decay_space_profiles(session)
            log.info("space_profile.decay", **result)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 衰减失败不能终止后台任务
            log.exception("space_profile.decay_failed")
        await asyncio.sleep(interval_seconds)


async def resolve_preference(
    session: AsyncSession,
    *,
    member_id: int | None,
    space_id: int | None,
    key: str,
    default: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """scope 三级仲裁：手动调整 > 个人 > 空间 > 家庭 > 默认。

    返回 {value, source_layer, preference_id}；过期（valid_until 已过）条目不参与。
    空间层认 scope=space 且 key 相同，或画像式 key 以 space.{space_id}. 开头且尾段等于 key。
    """
    current = now or utcnow()
    rows = (await session.scalars(
        select(MemberPreference).where(
            (MemberPreference.key == key)
            | (MemberPreference.key.like(f"space.{space_id}.%.{key}"))
            if space_id is not None else MemberPreference.key == key
        )
    )).all()
    layers: dict[str, MemberPreference] = {}
    for row in rows:
        if row.valid_until is not None and row.valid_until <= current:
            continue
        if member_id is not None and row.member_id == member_id and row.source == "manual" \
                and row.scope in ("member", "home", "global") and row.key == key:
            layer = "manual"
        elif member_id is not None and row.member_id == member_id and row.scope == "member" and row.key == key:
            layer = "member"
        elif row.scope == "space" and space_id is not None and (
            row.key == key or row.key.startswith(f"space.{space_id}.")
        ):
            layer = "space"
        elif row.scope in ("home", "global") and row.key in (key, f"home.{key}"):
            layer = "home"
        else:
            continue
        prev = layers.get(layer)
        if prev is None or (row.updated_at or current) >= (prev.updated_at or current):
            layers[layer] = row
    for layer in ("manual", "member", "space", "home"):
        if layer in layers:
            row = layers[layer]
            return {"value": row.value, "source_layer": layer, "preference_id": row.id}
    return {"value": default, "source_layer": "default", "preference_id": None}


# ---- 习惯可视化（学习闭环轮）：分类计数 + 空间画像 + 单条删除 ----

async def habits_overview(session: AsyncSession, actor: Member) -> dict[str, Any]:
    """习惯总览：8 类家庭记忆计数、空间画像（按空间/时段/readiness）、习惯清单。

    可见范围：管理员看全部；普通成员看自己的 + 空间/家庭/全局层。
    """
    rows = (await session.scalars(select(MemberPreference).order_by(MemberPreference.key))).all()
    if actor.role != "admin":
        rows = [r for r in rows if r.member_id == actor.id or r.scope in ("space", "home", "global")]
    category_counts = {category: 0 for category in sorted(VALID_CATEGORIES)}
    category_counts["uncategorized"] = 0
    for row in rows:
        category_counts[row.category if row.category in VALID_CATEGORIES else "uncategorized"] += 1

    spaces = (await session.scalars(select(Space).order_by(Space.id))).all()
    space_profiles = []
    for space in spaces:
        profile = await get_space_profile(session, space.id)
        by_bucket: dict[str, list[dict[str, Any]]] = {}
        for entry in profile:
            by_bucket.setdefault(entry["time_bucket"], []).append(entry)
        space_profiles.append({
            "space_id": space.id,
            "space_name": space.name,
            "room_type": space.room_type,
            "profile": profile,
            "by_time_bucket": by_bucket,
            "readiness_counts": {
                tier: sum(1 for e in profile if e["readiness"] == tier)
                for tier in ("observe", "propose", "auto")
            },
        })
    return {
        "category_counts": category_counts,
        "member_count": int(
            await session.scalar(select(func.count()).select_from(Member)) or 0
        ),
        "total_habits": len(rows),
        "habits": [_serialize_preference(row) for row in rows],
        "spaces": space_profiles,
        "suppressions": await list_suppressions(session, actor),
    }


async def delete_habit(
    session: AsyncSession, actor: Member, pref_id: int, *, ip: str = ""
) -> dict[str, Any]:
    """删除单条习惯：本人或管理员可删，写审计并落抑制标记防重学（8.3）。"""
    row = await session.get(MemberPreference, pref_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "habit not found")
    if actor.role != "admin" and row.member_id != actor.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只能删除自己的习惯")
    snapshot = _serialize_preference(row)
    suppression = await write_suppression(
        session, key=row.key, scope=row.scope, member_id=row.member_id,
        category=row.category, created_by=actor.id)
    await session.delete(row)
    await session.flush()
    add_audit(
        session,
        member_id=actor.id,
        action="memory.habit_delete",
        target=f"preference:{pref_id}",
        detail={"key": snapshot["key"], "scope": snapshot["scope"],
                "category": snapshot["category"], "owner_member_id": snapshot["member_id"]},
        ip=ip,
    )
    suppression_snapshot = _serialize_suppression(suppression)
    await session.commit()
    return {"deleted": True, "habit": snapshot,
            "suppression": suppression_snapshot}
