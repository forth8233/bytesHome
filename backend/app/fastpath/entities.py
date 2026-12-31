from __future__ import annotations

import fnmatch
from dataclasses import dataclass

from app.fastpath.grammar import detect_domain, strip_domain_words
from app.fastpath.normalize import normalize

SHORTHAND_ALL_DOMAINS = {"light", "switch"}


@dataclass(frozen=True)
class AliasRecord:
    entity_id: str
    alias: str
    display_name: str
    area_id: str | None
    domain: str
    can_control: bool


@dataclass(frozen=True)
class EntityRef:
    entity_id: str
    name: str
    area_id: str | None
    domain: str
    can_control: bool


@dataclass
class Resolution:
    status: str
    entities: list[EntityRef]
    reason: str = ""
    room_text: str = ""


class EntityResolver:
    """别名字典 + HA 区域 + 状态缓存，只做确定性解析，不猜测。"""

    def __init__(self, aliases: list[AliasRecord], registry=None) -> None:
        self._aliases = aliases
        self._alias_by_name: dict[str, list[AliasRecord]] = {}
        for record in aliases:
            self._alias_by_name.setdefault(normalize(record.alias), []).append(record)
            if record.display_name and normalize(record.display_name) != normalize(record.alias):
                self._alias_by_name.setdefault(
                    normalize(record.display_name), []).append(record)
        self._registry = registry

    def resolve(
        self,
        target: str,
        domain: str | None,
        states: dict[str, dict],
        *,
        explicit_all: bool = False,
        member=None,
        view_patterns: list[str] | None = None,
        want_control: bool = True,
    ) -> Resolution:
        target = normalize(target)
        detected = detect_domain(target)
        domain = domain or detected
        refs = self._build_refs(states, domain)
        if view_patterns is not None and member is not None and member.role != "admin":
            refs = [
                ref
                for ref in refs
                if any(fnmatch.fnmatchcase(ref.entity_id, pattern) for pattern in view_patterns)
            ]

        if explicit_all:
            # 群控「都」优先于同名实体：先按名称/区域过滤，再全量执行
            cleaned = target
            for word in ("所有", "全部", "全屋", "每个", "都"):
                cleaned = cleaned.replace(word, "")
            cleaned = cleaned.strip("的里")
            candidates = refs
            if cleaned:
                named = [ref for ref in refs
                         if cleaned in normalize(ref.name)
                         or normalize(ref.name) in cleaned]
                scoped = self._area_scoped(cleaned, refs)
                if scoped is not None:
                    area_refs, rest = scoped
                    in_area = [ref for ref in area_refs
                               if not rest or rest in normalize(ref.name)
                               or strip_domain_words(rest) == ""]
                    candidates = in_area or area_refs
                elif named:
                    candidates = named
                else:
                    by_area = self._match_area(
                        strip_domain_words(cleaned) or cleaned, refs)
                    if by_area:
                        candidates = by_area
            return self._finish(candidates, target, domain, explicit_all=True, want_control=want_control)

        # 区域限定先过滤区域：客厅筒灯 只在客厅里找筒灯
        scoped = self._area_scoped(target, refs)
        if scoped is not None:
            area_refs, rest = scoped
            named = [ref for ref in area_refs
                     if normalize(ref.name) in (target, rest)
                     or normalize(ref.name).endswith(rest)]
            if not named:
                named = [ref for ref in area_refs
                         if rest and rest in normalize(ref.name)]
            if named:
                if len({ref.entity_id for ref in named}) > 1 and \
                        len({normalize(ref.name) for ref in named}) == 1:
                    return Resolution("ambiguous", named[:3],
                                      "multi_candidate")
                return self._finish(named, target, domain,
                                    want_control=want_control)
            return self._finish(area_refs, target, domain,
                                want_control=want_control, room_text=rest)

        aliases = self._alias_by_name.get(target) or []
        if aliases:
            matched = []
            seen_ids = set()
            for alias in aliases:
                if domain and alias.domain and alias.domain != domain:
                    continue
                if alias.entity_id in seen_ids:
                    continue
                seen_ids.add(alias.entity_id)
                found = [ref for ref in refs if ref.entity_id == alias.entity_id]
                if found:
                    matched.extend(found)
                elif view_patterns is None or member is None or \
                        member.role == "admin" or any(
                            fnmatch.fnmatchcase(alias.entity_id, pattern)
                            for pattern in view_patterns):
                    matched.append(EntityRef(
                        entity_id=alias.entity_id,
                        name=alias.display_name or alias.alias,
                        area_id=alias.area_id,
                        domain=alias.domain or alias.entity_id.split(".", 1)[0],
                        can_control=alias.can_control))
            if not matched:
                return Resolution("none", [], "domain_mismatch")
            if len(matched) > 1:
                # 同名多实体 ambiguous 澄清，不静默首选
                return Resolution("ambiguous", matched[:3], "multi_candidate")
            return self._finish(matched, target, domain, want_control=want_control)

        named = [ref for ref in refs if normalize(ref.name) == target]
        if named:
            if len(named) > 1:
                return Resolution("ambiguous", named[:3], "multi_candidate")
            return self._finish(named, target, domain, want_control=want_control)

        room_text = strip_domain_words(target)
        if room_text:
            by_area = self._match_area(room_text, refs)
            if by_area:
                return self._finish(
                    by_area, target, domain, want_control=want_control, room_text=room_text
                )
            by_name = [ref for ref in refs if room_text in normalize(ref.name)]
            if by_name:
                return self._finish(
                    by_name, target, domain, want_control=want_control, room_text=room_text
                )
            return Resolution("none", [], "ambig_room", room_text)

        return self._finish(
            refs, target, domain, want_control=want_control, shorthand=True
        )

    def list_refs(
        self,
        domain: str | None,
        states: dict[str, dict],
        *,
        member=None,
        view_patterns: list[str] | None = None,
        want_control: bool = False,
    ) -> list[EntityRef]:
        """列出某 domain 的全部可见实体（聚合查询/房间推断用），按区域+名称排序。"""
        refs = self._build_refs(states, domain)
        if view_patterns is not None and member is not None and member.role != "admin":
            refs = [
                ref
                for ref in refs
                if any(fnmatch.fnmatchcase(ref.entity_id, pattern) for pattern in view_patterns)
            ]
        elif view_patterns is not None and member is None:
            refs = [
                ref
                for ref in refs
                if any(fnmatch.fnmatchcase(ref.entity_id, pattern) for pattern in view_patterns)
            ]
        if want_control:
            refs = [ref for ref in refs if ref.can_control]
        return sorted(refs, key=lambda ref: (ref.area_id or "", ref.name, ref.entity_id))

    def resolve_in_area(
        self,
        area_text: str,
        domain: str | None,
        states: dict[str, dict],
        *,
        view_patterns: list[str] | None = None,
        want_control: bool = True,
    ) -> Resolution:
        refs = self._build_refs(states, domain)
        if view_patterns is not None:
            refs = [
                ref
                for ref in refs
                if any(fnmatch.fnmatchcase(ref.entity_id, pattern) for pattern in view_patterns)
            ]
        if want_control:
            refs = [ref for ref in refs if ref.can_control]
        room_text = normalize(area_text)
        matched = self._match_area(room_text, refs)
        if not matched:
            return Resolution("none", [], "no_area_entity", room_text)
        return Resolution("ok", matched, room_text=room_text)

    def _build_refs(self, states: dict[str, dict], domain: str | None) -> list[EntityRef]:
        alias_by_entity = {record.entity_id: record for record in self._aliases}
        refs: dict[str, EntityRef] = {}
        for entity_id, state in states.items():
            entity_domain = entity_id.split(".", 1)[0]
            if domain and entity_domain != domain:
                continue
            attributes = (state or {}).get("attributes") or {}
            alias = alias_by_entity.get(entity_id)
            refs[entity_id] = EntityRef(
                entity_id=entity_id,
                name=str(attributes.get("friendly_name") or entity_id),
                # registry 区域优先，别名区域兜底（聚合分组/房间推断靠它）
                area_id=self._area_of(entity_id) or (alias.area_id if alias else None),
                domain=entity_domain,
                can_control=alias.can_control if alias else True,
            )
        known = set(refs)
        for alias in self._aliases:
            if alias.entity_id in known:
                continue
            if domain and alias.domain != domain:
                continue
            refs[alias.entity_id] = EntityRef(
                entity_id=alias.entity_id,
                name=alias.display_name or alias.alias,
                area_id=alias.area_id or self._area_of(alias.entity_id),
                domain=alias.domain or alias.entity_id.split(".", 1)[0],
                can_control=alias.can_control,
            )
        return list(refs.values())

    def _finish(
        self,
        candidates: list[EntityRef],
        target: str,
        domain: str | None,
        *,
        explicit_all: bool = False,
        want_control: bool = True,
        room_text: str = "",
        shorthand: bool = False,
    ) -> Resolution:
        if want_control:
            candidates = [ref for ref in candidates if ref.can_control]
        candidates = sorted(candidates, key=lambda ref: (ref.area_id or "", ref.name, ref.entity_id))
        if not candidates:
            return Resolution("none", [], "no_entity", room_text)
        if len(candidates) == 1:
            return Resolution("ok", candidates, room_text=room_text)
        if explicit_all:
            return Resolution("ok", candidates, room_text=room_text)
        if shorthand and (domain in SHORTHAND_ALL_DOMAINS or (domain is None and not target)):
            return Resolution("ok", candidates, room_text=room_text)
        if domain is None:
            domains = {ref.domain for ref in candidates}
            if len(domains) == 1:
                return Resolution("ok", candidates, room_text=room_text)
        if target and strip_domain_words(target) == "" and domain in SHORTHAND_ALL_DOMAINS:
            return Resolution("ok", candidates, room_text=room_text)
        return Resolution("ambiguous", candidates[:3], "multi_candidate", room_text)

    def _area_scoped(self, target: str,
                     refs: list[EntityRef]) -> tuple[list[EntityRef], str] | None:
        """target 以区域名开头时返回 (该区域 refs, 剩余文本)。"""
        area_ids = {ref.area_id for ref in refs if ref.area_id}
        best: tuple[list[EntityRef], str] | None = None
        for area_id in area_ids:
            name = normalize(self._area_name(area_id) or "")
            for prefix in (name, normalize(area_id)):
                if prefix and target.startswith(prefix) and len(target) > len(prefix):
                    rest = target[len(prefix):].lstrip("的里")
                    scoped = [ref for ref in refs if ref.area_id == area_id]
                    if best is None or len(rest) < len(best[1]):
                        best = (scoped, rest)
        return best

    def _match_area(self, room_text: str, refs: list[EntityRef]) -> list[EntityRef]:
        area_ids = {ref.area_id for ref in refs if ref.area_id}
        matched_areas = set()
        room = normalize(room_text)
        for area_id in area_ids:
            name = normalize(self._area_name(area_id) or "")
            # 收窄：只认相等或前缀关系（主卧/主卧室），不认任意子串
            if room == normalize(area_id) or (name and (
                    room == name or name.startswith(room)
                    or room.startswith(name))):
                matched_areas.add(area_id)
        if not matched_areas:
            return []
        return [ref for ref in refs if ref.area_id in matched_areas]

    def _area_of(self, entity_id: str) -> str | None:
        if self._registry is None:
            return None
        area_of = getattr(self._registry, "area_of", None)
        return area_of(entity_id) if callable(area_of) else None

    def _area_name(self, area_id: str) -> str | None:
        if self._registry is None:
            return None
        area_name = getattr(self._registry, "area_name", None)
        return area_name(area_id) if callable(area_name) else None
