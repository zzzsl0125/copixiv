"""Single-novel metadata edit use case (``PATCH /api/novels/{novel_id}``).

Invariants:
- Pure local DB update via ``update_metadata`` (zero network calls).
- Field editability is enforced exclusively by ``field_policy.py``.
- ``series_index`` must be a positive integer or ``None``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from copixiv.core.exceptions import NotFoundError, ValidationError
from copixiv.core.models import author_id as _author_id
from copixiv.core.models import series_id as _series_id
from copixiv.core.text import MAX_TAG_LENGTH, normalize_tag, parse_tags, validate_tags
from copixiv.core.time import parse_pixiv_time
from copixiv.db import models
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.novels import field_policy
from copixiv.features.novels.repo import SQLAlchemyNovelRepository, StoredNovel
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.features.tags.resolver import TagAliasResolver

# 本地书在上传时若未解析出作者名则写入「未知作者」，保证每本书都有可显示的作者名。

MAX_TITLE = 300
MAX_TAGS = 50

# 章节号的取值口径：正整数或空（0 = 无章节号，与 NULL 同义）。写侧由本模块执法
# （0 提交即 400），读侧由命名模板执法（``core/naming.py``：0 与 None 一样让
# token 消失）。``fix_series_index`` 按名册位置从 1 开始编号、不会写 0（仅补
# 缺失章节号并顺带纠正同系列错值）；而且它默认禁用
# （``scheduled_task.is_enabled`` 列默认 false）——别把它当兜底。
SERIES_INDEX_POSITIVE = "章节号必须是正整数"


async def update_novel_metadata(
    novel_id: int,
    changes: dict[str, Any],
    *,
    uow: SqlUnitOfWork,
) -> StoredNovel:
    """Update a single novel's editable metadata (pure local DB; zero network side effects)."""
    if not changes:
        raise ValidationError("没有要更新的字段")

    def _prepare(tx: SqlUnitOfWork) -> tuple[StoredNovel, dict[str, Any]]:
        novel_repo = SQLAlchemyNovelRepository(tx.session)
        novel = novel_repo.get_by_id(novel_id)
        if novel is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        tag_resolver = TagAliasResolver(tx.session)
        values = _build_values(novel, changes, tag_resolver)

        if "author_id" in changes:
            raw_author = changes["author_id"]
            if raw_author is None:
                values["author_id"] = None
            else:
                aid = _author_id(raw_author)
                if SQLAlchemyAuthorRepository(tx.session).get_by_id(aid) is None:
                    raise ValidationError("作者不存在，请先从搜索结果中选择或新建/导入")
                values["author_id"] = aid

        if "series_id" in changes:
            raw_series = changes["series_id"]
            if raw_series is None:
                values["series_id"] = None
                values["series_index"] = None
            else:
                sid = _series_id(raw_series)
                if SQLAlchemySeriesRepository(tx.session).get_by_id(sid) is None:
                    raise ValidationError("系列不存在，请先从搜索结果中选择或新建/导入")
                values["series_id"] = sid

        return novel, values

    _novel, values = await read_transaction(uow, _prepare)

    def _commit(tx: SqlUnitOfWork) -> StoredNovel:
        novel_repo = SQLAlchemyNovelRepository(tx.session)
        current_row = tx.session.get(models.Novel, novel_id)
        if current_row is None:
            raise NotFoundError(f"Novel {novel_id} not found")

        commit_values = dict(values)
        if "tags" in commit_values:
            resolver = TagAliasResolver(tx.session)
            old_norm = resolver.resolve_set(
                [normalize_tag(t) for t in (current_row.tags or []) if normalize_tag(t)]
            )
            new_norm = resolver.resolve_set(
                [normalize_tag(t) for t in (commit_values["tags"] or []) if normalize_tag(t)]
            )
            existing_removed = resolver.resolve_set(
                [normalize_tag(t) for t in (current_row.removed_tags or []) if normalize_tag(t)]
            )
            removed_now = old_norm - new_norm
            commit_values["removed_tags"] = sorted((existing_removed - new_norm) | removed_now)

        novel_repo.update_metadata(novel_id, commit_values)

        updated = novel_repo.get_by_id(novel_id)
        if updated is None:
            raise NotFoundError(f"Novel {novel_id} not found")
        return updated

    return await run_write_transaction(uow, _commit)


# ------------------------------------------------------------------
# 校验 / 归一
# ------------------------------------------------------------------


def _build_values(
    novel: StoredNovel,
    changes: dict[str, Any],
    tag_resolver: TagAliasResolver,
) -> dict[str, Any]:
    """逐字段校验并归一，返回可直接 setattr 的列值字典。"""
    # 先判"这个字段这本书能不能改"：pixiv 书的只读字段即便传的是合法值也拒。
    # 迭代 ``LOCAL_ONLY_FIELDS`` 而不是请求体的键顺序——报错顺序是契约的一部分
    # （同一请求提交多个非法字段时，报的是清单里最靠前的那个）。
    # 判定本身走 ``is_editable``：清单将来若变动（某字段在 pixiv 放开），
    # 这里不用跟着改。
    for field in field_policy.LOCAL_ONLY_FIELDS:
        if field in changes and not field_policy.is_editable(
            novel.source,
            field,
        ):
            raise ValidationError(field_policy.rejection_reason(field, novel.source))

    values: dict[str, Any] = {}

    if "title" in changes:
        title = _text(changes["title"])
        if not title:
            raise ValidationError("标题不能为空")
        _check_length("标题", title, MAX_TITLE)
        values["title"] = title

    if "series_index" in changes:
        values["series_index"] = _series_index(changes["series_index"])

    if "tags" in changes:
        values["tags"] = _normalize_tags(changes["tags"], tag_resolver)

    if "create_time" in changes:
        values["create_time"] = _create_time(changes["create_time"])

    return values


def _normalize_tags(raw: Any, tag_resolver: TagAliasResolver) -> list[str]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValidationError("标签必须是字符串数组")

    cleaned = parse_tags(raw)
    merged = tag_resolver.resolve(cleaned, sort=True)

    if len(merged) > MAX_TAGS:
        raise ValidationError(f"标签过多（最多 {MAX_TAGS} 个）")
    validate_tags(merged, max_length=MAX_TAG_LENGTH)
    return merged


# ---------------------------------------------------------------------------
# 字段级校验助手（纯函数，便于单测）
# ---------------------------------------------------------------------------


def _text(raw: Any) -> str:
    """显式 null / 空串 / 纯空白 → ``""``；由调用方决定它表示"清空"还是"非法"。"""
    if raw is None:
        return ""
    return str(raw).strip()


def _check_length(label: str, value: str, limit: int) -> None:
    if len(value) > limit:
        raise ValidationError(f"{label}过长（最多 {limit} 字）")


def _series_index(raw: Any) -> int | None:
    """正整数或空（显式 null = 清空章节号）。

    ``0`` 被当作"没有章节号"而不是"第 0 本"：来源的
    ``guess_series_order`` 在拿到 ``nextNovel.contentOrder == 1`` 时会算出 0，
    存进库里就是一个看起来像"第 0 本"的假值；命名模板同样把 0 与 None 一样
    处理（``core/naming.py``）。所以这一层明确拒绝 0，把歧义挡在写入侧。
    """
    if raw is None:
        return None
    # ``bool`` 是 ``int`` 的子类：True 不该被当成 1 悄悄收下。
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError("章节号必须是整数")
    if raw < 0:
        raise ValidationError("章节号不能为负数")
    if raw == 0:
        # 文案是契约（前端按 detail 提示），也与负数那句刻意分开：
        # "0 不是没写对类型，是不该用 0 表示无章节号"。
        raise ValidationError(SERIES_INDEX_POSITIVE)
    return raw


def _create_time(raw: Any) -> datetime:
    """Parse ``YYYY-MM-DD`` or ISO datetime into a tz-aware datetime; reject null/blank."""
    text = _text(raw)
    if not text:
        raise ValidationError("发布时间不能为空")
    parsed = parse_pixiv_time(text)
    if parsed is None:
        raise ValidationError("日期无法解析（用 YYYY-MM-DD 或 ISO 时间）")
    return parsed
