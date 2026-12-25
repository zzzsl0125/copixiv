"""Batch metadata edit use case for mixed selections (``author_id`` / ``series_id``).

Invariants:
- Three-state arguments: ``_UNSET`` (skip), positive ``int`` (set), ``None`` (clear).
- Non-editable sources are skipped and counted in ``skipped`` rather than failing the batch.
- Pure local DB set-based update via ``update_metadata_many`` (no network calls).
"""

from __future__ import annotations

from typing import Any, TypedDict

from copixiv.core.exceptions import ValidationError
from copixiv.core.models import author_id as _author_id
from copixiv.core.models import series_id as _series_id
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.repo import SQLAlchemyAuthorRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.sources import build_default_source_registry


class _Unset:
    """「这个字段这次没提交」的哨兵类型 —— 与显式 ``None``（解除关联）不同。

    用类型而不是裸 ``object()``：:func:`batch_edit_metadata` 的签名要能写出
    ``int | None | _Unset``，而且调试时 ``repr`` 直接说明三态里的哪一态。
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - 只影响日志可读性
        return "<UNSET>"


#: 三态里的"未提交"：键不出现 = 不动这个字段（等于 PATCH 的 exclude_unset）。
_UNSET = _Unset()


class BatchMetadataCounts(TypedDict):
    """批量编辑的计数（预演与落库同一形状，``affected`` 预演恒为 0）。"""

    matched: int
    applicable: int
    skipped: int
    affected: int


async def batch_edit_metadata(
    eligible_ids: list[int],
    *,
    uow: SqlUnitOfWork,
    author_id: int | None | _Unset = _UNSET,
    series_id: int | None | _Unset = _UNSET,
    apply: bool = False,
    source_registry: Any | None = None,
) -> BatchMetadataCounts:
    """Batch-edit ``author_id`` / ``series_id`` on editable novels (pure local DB; zero network side effects)."""
    if apply and author_id is _UNSET and series_id is _UNSET:
        raise ValidationError("没有要修改的字段")
    if not eligible_ids:
        raise ValidationError("请先勾选要修改的小说")

    if author_id is not _UNSET and author_id is not None:
        author_id = _author_id(author_id)
    if series_id is not _UNSET and series_id is not None:
        series_id = _series_id(series_id)

    fields_to_check = [
        name for name, value in (("author_id", author_id), ("series_id", series_id)) if value is not _UNSET
    ]
    if not fields_to_check:
        fields_to_check = ["author_id", "series_id"]

    registry = source_registry if source_registry is not None else build_default_source_registry()
    editable_sources = {
        plugin.manifest.source
        for plugin in registry.all_plugins()
        if all(field_name in plugin.manifest.editable_fields for field_name in fields_to_check)
    }

    applicable = await read_transaction(
        uow,
        lambda tx: SQLAlchemyNovelRepository(tx.session).filter_ids_by_source(
            eligible_ids,
            editable_sources,
        ),
    )
    counts = BatchMetadataCounts(
        matched=len(eligible_ids),
        applicable=len(applicable),
        skipped=len(eligible_ids) - len(applicable),
        affected=0,
    )

    if not apply or not applicable:
        return counts

    values: dict[str, Any] = {}

    def _validate_targets(tx: SqlUnitOfWork) -> None:
        if isinstance(author_id, int):
            if SQLAlchemyAuthorRepository(tx.session).get_by_id(author_id) is None:
                raise ValidationError("作者不存在，请先从搜索结果中选择或新建/导入")
            values["author_id"] = author_id
        elif author_id is None:
            values["author_id"] = None

        if isinstance(series_id, int):
            if SQLAlchemySeriesRepository(tx.session).get_by_id(series_id) is None:
                raise ValidationError("系列不存在，请先从搜索结果中选择或新建/导入")
            values["series_id"] = series_id
        elif series_id is None:
            values["series_id"] = None
            values["series_index"] = None

    await read_transaction(uow, _validate_targets)

    def _commit(tx: SqlUnitOfWork) -> int:
        write_repo = SQLAlchemyNovelRepository(tx.session)
        return write_repo.update_metadata_many(applicable, values)

    counts["affected"] = await run_write_transaction(uow, _commit)
    return counts
