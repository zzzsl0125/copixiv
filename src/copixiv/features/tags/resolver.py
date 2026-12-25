"""Tag alias resolution helper for single-hop tag canonicalization."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy.orm import Session

from copixiv.core.text import normalize_tag, parse_tags
from copixiv.features.tags.repo import SQLAlchemyTagRepository


class TagAliasResolver:
    """Resolve raw or parsed tags through the persisted ``tag_alias`` table."""

    def __init__(self, session: Session) -> None:
        raw_map = SQLAlchemyTagRepository(session).get_alias_map()
        self._alias_map: dict[str, str] = {}
        for k, v in raw_map.items():
            nk = normalize_tag(k)
            nv = normalize_tag(v)
            if nk and nv:
                self._alias_map[nk] = nv

    @property
    def alias_map(self) -> dict[str, str]:
        """Return the loaded normalized ``{source_tag: target_tag}`` mapping."""
        return self._alias_map

    def resolve_one(self, tag: str) -> str:
        """Normalize and alias-map a single *tag*."""
        norm = normalize_tag(tag)
        if not norm:
            return ""
        return self._alias_map.get(norm, norm)

    def resolve(
        self,
        tags: Iterable[str | dict[str, Any]],
        *,
        sort: bool = True,
    ) -> list[str]:
        """Parse, alias-map, and deduplicate *tags*."""
        cleaned = parse_tags(list(tags))
        mapped = [self._alias_map.get(tag, tag) for tag in cleaned]
        if sort:
            return sorted(set(mapped))
        return list(dict.fromkeys(mapped))

    def resolve_set(self, tags: Iterable[str]) -> set[str]:
        """Normalize and map *tags* through the alias table into a set, dropping empties."""
        out: set[str] = set()
        for tag in tags:
            resolved = self.resolve_one(tag)
            if resolved:
                out.add(resolved)
        return out

    def resolve_list(self, tags: Iterable[str]) -> list[str]:
        """Normalize and map *tags* through the alias table, deduplicated in order."""
        out: dict[str, None] = {}
        for tag in tags:
            resolved = self.resolve_one(tag)
            if resolved:
                out.setdefault(resolved)
        return list(out)


__all__ = ["TagAliasResolver"]
