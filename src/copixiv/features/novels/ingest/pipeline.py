"""Unified Pixiv ingestion pipeline: plan → allocate → download → gate → collect → persist.

Discovery tasks collect listing items or explicit external ``source_keys`` and
hand them to :func:`ingest`. Each phase has a strict DB/transaction boundary:
``plan`` is read-only; ``allocate`` reserves surrogate PKs in a short write
tx (``nextval`` is forbidden in ``READ ONLY``); ``download``, ``gate``, and
``collect`` do no DB writes; ``persist`` commits novels, failures, and author
names in one short write transaction.
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from copixiv.core.draft import NovelDraft, NovelInfoLike, build_from_novel_info
from copixiv.core.models import SOURCE_PIXIV
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.service import (
    collect_pixiv_author_names,
    writeback_pixiv_author_names,
)
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.series.repo import SQLAlchemySeriesRepository
from copixiv.features.series.service import resolve_series_indices
from copixiv.features.sources.entity_resolver import EntityResolver
from copixiv.features.system.service import resolve_failed_max_retries
from copixiv.log import logger

from .asset_pipeline import AssetBatch
from .download import fetch_novel_and_assets


@dataclass(frozen=True)
class _FailedRecord:
    source_key: str
    reason: str


def _pixiv_key_sort_key(key: str) -> tuple[int, int | str]:
    return (0, int(key)) if key.isdigit() else (1, key)


async def _download_novels(
    source_keys: list[str],
    client,
    file_storage,
    image_downloader,
    force: bool = False,
    stored_paths: Mapping[str, str] | None = None,
    asset_batch: AssetBatch | None = None,
    series_dirs: Mapping[str, Path] | None = None,
    series_db_ids: Mapping[str, int] | None = None,
    target_db_ids: Mapping[str, int] | None = None,
    create_times: Mapping[str, str] | None = None,
) -> tuple[list[NovelDraft], list[_FailedRecord]]:
    """Download Pixiv novels concurrently by external ``source_key``."""
    if not source_keys:
        return [], []

    async def _fetch_one(skey: str) -> NovelDraft | None:
        data = await fetch_novel_and_assets(
            skey,
            client,
            file_storage,
            image_downloader,
            force,
            stored_path=(stored_paths or {}).get(skey),
            asset_batch=asset_batch,
            series_dirs=series_dirs,
            series_db_ids=series_db_ids,
            existing_novel_id=(target_db_ids or {}).get(skey),
            create_time_override=(create_times or {}).get(skey),
        )
        if data is None:
            logger.warning(f"下载: #{skey} webview 返回空")
        return data

    results = await asyncio.gather(
        *[_fetch_one(skey) for skey in source_keys],
        return_exceptions=True,
    )

    valid: list[NovelDraft] = []
    failed_records: list[_FailedRecord] = []
    for skey, result in zip(source_keys, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            logger.error(f"下载: #{skey} 失败: {type(result).__name__}: {result}")
            failed_records.append(_FailedRecord(skey, str(result)))
        elif result is None:
            failed_records.append(_FailedRecord(skey, "webview_novel 返回空"))
        else:
            valid.append(result)

    logger.info(
        f"_download_novels: {len(valid)}/{len(source_keys)} downloaded successfully",
    )
    return valid, failed_records


def _plan_batch(
    novels: list[NovelInfoLike],
    uow,
    force: bool = False,
    failed_repo=None,
) -> tuple[list[NovelDraft], frozenset[str], list[str], dict[str, int], dict[str, str]]:
    """Plan phase (read-only): resolve strictly by ``(source='pixiv', source_key)``."""
    if not novels:
        return [], frozenset(), [], {}, {}

    keys = {str(n.id) for n in novels}
    repo = SQLAlchemyNovelRepository(uow.session)
    existing_by_key = repo.get_existing_by_source_keys(SOURCE_PIXIV, keys)
    existing_db_ids: dict[str, int] = {k: int(v.id) for k, v in existing_by_key.items()}
    existing_keys = set(existing_db_ids)
    locked_keys = {k for k, v in existing_by_key.items() if v.body_locked}

    skip_keys: set[str] = set()
    retry_existing: set[str] = set()
    if failed_repo is not None and not force:
        skip_keys = failed_repo.get_skip_keys(SOURCE_PIXIV, keys - existing_keys)
        retry_existing = failed_repo.get_retryable_keys(SOURCE_PIXIV, keys & existing_keys)

    need_download = (keys if force else (keys - existing_keys - skip_keys) | retry_existing) - locked_keys

    logger.info(
        f"_plan_batch: {len(novels)} novels — "
        f"{len(existing_keys)} in DB, {len(skip_keys)} failed-too-many-times, "
        f"{len(locked_keys)} body-locked, {len(need_download)} need download",
    )

    existing_meta: list[NovelDraft] = []
    missing_index_keys: frozenset[str] = frozenset()
    if existing_keys and (not force or locked_keys):
        existing_meta = [
            build_from_novel_info(n)
            for n in novels
            if str(n.id) in existing_keys and str(n.id) not in need_download
        ]
        series_meta_db_ids = {
            existing_db_ids[d.source_key]
            for d in existing_meta
            if d.series_source_key and d.source_key and d.source_key in existing_db_ids
        }
        if series_meta_db_ids:
            missing_db_ids = repo.get_ids_missing_series_index(series_meta_db_ids)
            db_to_skey = {db_id: skey for skey, db_id in existing_db_ids.items()}
            missing_index_keys = frozenset(db_to_skey[mid] for mid in missing_db_ids if mid in db_to_skey)

    download_keys = list(dict.fromkeys(str(n.id) for n in novels if str(n.id) in need_download))
    stored_paths: dict[str, str] = {
        k: v.path for k, v in existing_by_key.items() if k in need_download and v.path
    }
    return existing_meta, missing_index_keys, download_keys, existing_db_ids, stored_paths


def _upsert_batch(
    existing_meta: list[NovelDraft],
    downloaded: list[NovelDraft],
    uow,
    *,
    failed_records: list[_FailedRecord],
    failed_repo: FailedNovelRepository,
    titles: dict[str, str],
) -> tuple[list[str], list[str], int]:
    """Persist phase (write-only): runs inside the caller's short write transaction."""
    new_count = 0
    titles_out: list[str] = []
    new_titles_out: list[str] = []
    novel_repo = SQLAlchemyNovelRepository(uow.session)

    if existing_meta:
        novel_repo.refresh_passive_metadata(existing_meta)
        logger.info(f"_upsert_batch: metadata refresh done for {len(existing_meta)} existing novels")

    if downloaded:
        success_keys = {d.source_key for d in downloaded if d.source_key}
        already_in_db_keys = set(novel_repo.get_existing_by_source_keys(SOURCE_PIXIV, success_keys))
        new_count += novel_repo.persist_downloaded_novels(downloaded)
        failed_keys = {rec.source_key for rec in failed_records}
        failed_repo.forget_by_source_keys(SOURCE_PIXIV, success_keys - failed_keys)
        titles_out = [d.title for d in downloaded if d.title]
        new_titles_out = [d.title for d in downloaded if d.title and d.source_key not in already_in_db_keys]
        logger.info(f"_upsert_batch: {len(downloaded)} novels downloaded and persisted")

    for rec in failed_records:
        failed_repo.record(
            SOURCE_PIXIV,
            rec.source_key,
            rec.reason,
            title=titles.get(rec.source_key),
        )

    return titles_out, new_titles_out, new_count


@dataclass(frozen=True)
class IngestOutcome:
    """Result of one :func:`ingest` call."""

    titles: list[str] = field(default_factory=list)
    new_titles: list[str] = field(default_factory=list)
    new_author_ids: set[int] = field(default_factory=set)
    failed: list[tuple[int, str]] = field(default_factory=list)
    new_count: int = 0
    rewritten_ids: set[int] = field(default_factory=set)

    @property
    def failed_ids(self) -> list[int]:
        """Deduped failed external IDs in first-seen order."""
        return list(dict.fromkeys(nid for nid, _ in self.failed))


@dataclass(frozen=True)
class _RoundPlan:
    existing_meta: list[NovelDraft]
    missing_index_keys: frozenset[str]
    download_keys: list[str]
    existing_db_ids: dict[str, int]
    stored_paths: dict[str, str]
    series_paths: dict[str, list[str]] = field(default_factory=dict)
    series_db_ids: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _AssetOutcome:
    failures: list[tuple[int, str]]
    done_ids: list[int]


@dataclass(frozen=True)
class _AuthorNames:
    mapping: dict[str, str]
    author_ids: set[int]


def _plan_round(
    novels: list[NovelInfoLike] | None,
    source_keys: Sequence[str] | None,
    uow: SqlUnitOfWork,
    *,
    force: bool,
) -> _RoundPlan:
    """Plan phase (read-only) strictly keyed by ``(source='pixiv', source_key)``."""
    if novels:
        existing_meta, missing_index_keys, download_keys, existing_db_ids, stored_paths = _plan_batch(
            novels,
            uow,
            force=force,
            failed_repo=FailedNovelRepository(
                uow.session,
                max_retries=resolve_failed_max_retries(uow.session),
            ),
        )
        need_set = set(download_keys)
        series_keys = {
            str(n.series.id)
            for n in novels
            if str(n.id) in need_set and n.series is not None and getattr(n.series, "id", None)
        }
        series_paths: dict[str, list[str]] = {}
        series_db_ids: dict[str, int] = {}
        if series_keys:
            repo = SQLAlchemyNovelRepository(uow.session)
            series_paths = repo.get_series_paths_by_source_keys(SOURCE_PIXIV, series_keys)
            series_db_ids = SQLAlchemySeriesRepository(uow.session).get_ids_by_source_keys(
                SOURCE_PIXIV, series_keys
            )
        return _RoundPlan(
            existing_meta,
            missing_index_keys,
            download_keys,
            existing_db_ids,
            stored_paths,
            series_paths,
            series_db_ids,
        )

    download_keys = list(dict.fromkeys(str(k) for k in (source_keys or ()) if str(k)))
    existing_db_ids = {}
    stored_paths = {}
    series_paths = {}
    series_db_ids = {}
    if download_keys:
        repo = SQLAlchemyNovelRepository(uow.session)
        existing_by_key = repo.get_existing_by_source_keys(SOURCE_PIXIV, download_keys)
        locked_keys = {k for k, sn in existing_by_key.items() if sn.body_locked}
        if locked_keys:
            logger.info(f"_plan_round: 跳过 {len(locked_keys)} 本已锁定正文的书: {sorted(locked_keys)}")
            download_keys = [k for k in download_keys if k not in locked_keys]
        for skey, sn in existing_by_key.items():
            if skey not in locked_keys:
                existing_db_ids[skey] = int(sn.id)
                if sn.path:
                    stored_paths[skey] = sn.path
        series_ids = {
            int(sn.series_id)
            for sn in existing_by_key.values()
            if sn.series_id is not None and sn.source_key not in locked_keys
        }
        if series_ids:
            id_to_skey = SQLAlchemySeriesRepository(uow.session).get_source_keys_by_ids(series_ids)
            series_keys = set(id_to_skey.values())
            if series_keys:
                series_paths = repo.get_series_paths_by_source_keys(SOURCE_PIXIV, series_keys)
                series_db_ids = {skey: sid for sid, skey in id_to_skey.items()}
    return _RoundPlan(
        [],
        frozenset(),
        download_keys,
        existing_db_ids,
        stored_paths,
        series_paths,
        series_db_ids,
    )


async def _resolve_round_indices(
    existing_meta: list[NovelDraft],
    missing_index_keys: frozenset[str],
    downloaded: list[NovelDraft],
    client,
) -> tuple[list[NovelDraft], list[NovelDraft]]:
    """Resolve missing ``series_index`` from series rosters for new and known rows."""
    if client is None:
        return existing_meta, downloaded
    meta_need = [d for d in existing_meta if d.series_source_key and d.source_key in missing_index_keys]
    if not meta_need and not downloaded:
        return existing_meta, downloaded
    combined = await resolve_series_indices([*meta_need, *downloaded], client)
    split = len(meta_need)
    if split:
        by_key = {d.source_key: d for d in combined[:split] if d.source_key}
        existing_meta = [by_key.get(d.source_key, d) if d.source_key else d for d in existing_meta]
    return existing_meta, combined[split:]


async def _download_round(
    download_keys: list[str],
    client,
    file_storage,
    image_downloader,
    *,
    force: bool,
    stored_paths: Mapping[str, str],
    asset_batch: AssetBatch | None = None,
    series_dirs: Mapping[str, Path] | None = None,
    series_db_ids: Mapping[str, int] | None = None,
    target_db_ids: Mapping[str, int] | None = None,
    create_times: Mapping[str, str] | None = None,
) -> tuple[list[NovelDraft], list[_FailedRecord]]:
    """Download phase: concurrent network/file I/O without DB access."""
    if not download_keys:
        return [], []
    if client is None:
        logger.warning(
            f"ingest: {len(download_keys)} novels need download "
            f"but no client provided — recording them as failed",
        )
        return [], [
            _FailedRecord(skey, "缺少 pixiv 客户端（装配阶段未提供 client）") for skey in download_keys
        ]
    return await _download_novels(
        download_keys,
        client,
        file_storage,
        image_downloader,
        force=force,
        stored_paths=stored_paths,
        asset_batch=asset_batch,
        series_dirs=series_dirs,
        series_db_ids=series_db_ids,
        target_db_ids=target_db_ids,
        create_times=create_times,
    )


async def _settle_assets(
    image_downloader,
    asset_batch: AssetBatch | None = None,
) -> _AssetOutcome:
    """Gate phase: wait for this batch's background image/EPUB jobs to finish."""
    if image_downloader is None or asset_batch is None:
        return _AssetOutcome([], [])

    failures = await asset_batch.await_all()
    if failures:
        logger.warning(f"ingest: {len(failures)} novels failed image/EPUB processing")
    outcomes = asset_batch.drain_outcomes()
    done_ids = [nid for nid, outcome in outcomes.items() if outcome == "done"]
    return _AssetOutcome(failures, done_ids)


async def _collect_names(
    downloaded: list[NovelDraft],
    uow: SqlUnitOfWork,
    client,
) -> _AuthorNames:
    """Collect phase: resolve Pixiv author names outside the write transaction."""
    author_keys = {d.author_source_key for d in downloaded if d.author_source_key}
    author_ids = {int(k) for k in author_keys if k.isdigit()}
    if not author_keys or client is None:
        return _AuthorNames({}, author_ids)
    return _AuthorNames(
        await collect_pixiv_author_names(author_keys, uow=uow, client=client),
        author_ids,
    )


async def ingest(
    novels: list[NovelInfoLike] | None = None,
    *,
    source_keys: Sequence[str] | None = None,
    force: bool = False,
    session_factory,
    client=None,
    file_storage=None,
    image_downloader=None,
) -> IngestOutcome:
    """Process a batch of Pixiv novels end-to-end."""
    if not novels and not source_keys:
        return IngestOutcome()

    uow = SqlUnitOfWork(session_factory)
    plan = await read_transaction(
        uow,
        lambda read_uow: _plan_round(novels, source_keys, read_uow, force=force),
    )

    # Sort new keys ascending before allocating surrogate PKs so older novels
    # receive smaller IDs and newer novels receive larger IDs (matching id DESC).
    new_keys = sorted(
        (k for k in plan.download_keys if k not in plan.existing_db_ids),
        key=_pixiv_key_sort_key,
    )
    if new_keys and client is not None:
        allocated = await run_write_transaction(
            uow,
            lambda w: EntityResolver(w.session).allocate_novel_ids(len(new_keys)),
        )
        target_db_ids = {**plan.existing_db_ids, **dict(zip(new_keys, allocated, strict=True))}
    else:
        target_db_ids = dict(plan.existing_db_ids)

    source_create_times = {
        str(n.id): n.create_date for n in (novels or []) if getattr(n, "create_date", None)
    }

    asset_batch = image_downloader.new_batch() if image_downloader is not None else None
    series_dirs: dict[str, Path] = {}
    if file_storage is not None and plan.series_paths:
        for skey, spaths in plan.series_paths.items():
            if existing_dir := file_storage.find_existing_series_dir(spaths, SOURCE_PIXIV):
                series_dirs[skey] = existing_dir

    downloaded, failed_records = await _download_round(
        plan.download_keys,
        client,
        file_storage,
        image_downloader,
        force=force,
        stored_paths=plan.stored_paths,
        asset_batch=asset_batch,
        series_dirs=series_dirs,
        series_db_ids=plan.series_db_ids,
        target_db_ids=target_db_ids,
        create_times=source_create_times,
    )

    existing_meta, downloaded = await _resolve_round_indices(
        plan.existing_meta,
        plan.missing_index_keys,
        downloaded,
        client,
    )

    assets = await _settle_assets(image_downloader, asset_batch=asset_batch)

    db_to_skey = {int(d.id): d.source_key for d in downloaded if d.id is not None and d.source_key}
    asset_failed_records: list[_FailedRecord] = []
    for db_nid, reason in assets.failures:
        skey = db_to_skey.get(db_nid)
        if skey is None:
            logger.warning(
                "ingest: skipping asset failure with unknown source_key for db novel_id={}: {}",
                db_nid,
                reason,
            )
            continue
        asset_failed_records.append(_FailedRecord(skey, reason))
    all_failed_records = [*failed_records, *asset_failed_records]

    names = await _collect_names(downloaded, uow, client)

    titles, new_titles, new_count = await run_write_transaction(
        uow,
        lambda write_uow: _persist_round(
            write_uow,
            existing_meta,
            downloaded,
            failed_records=all_failed_records,
            titles=_titles_by_source_key(novels, downloaded),
            done_ids=assets.done_ids,
            mapping=names.mapping,
        ),
    )

    public_failed = [
        (int(rec.source_key), rec.reason) for rec in all_failed_records if rec.source_key.isdigit()
    ]

    return IngestOutcome(
        titles=titles,
        new_titles=new_titles,
        new_author_ids=names.author_ids,
        failed=public_failed,
        new_count=new_count,
        rewritten_ids={d.id for d in downloaded if d.rewrote_body and d.id is not None},
    )


def _titles_by_source_key(
    novels: list[NovelInfoLike] | None,
    downloaded: list[NovelDraft],
) -> dict[str, str]:
    titles: dict[str, str] = {}
    for n in novels or []:
        if getattr(n, "title", None):
            titles.setdefault(str(n.id), n.title)
    for draft in downloaded:
        if draft.title and draft.source_key:
            titles.setdefault(draft.source_key, draft.title)
    return titles


def _persist_round(
    uow: SqlUnitOfWork,
    existing_meta: list[NovelDraft],
    downloaded: list[NovelDraft],
    *,
    failed_records: list[_FailedRecord],
    titles: dict[str, str],
    done_ids: list[int],
    mapping: dict[str, str],
) -> tuple[list[str], list[str], int]:
    if done_ids:
        done_set = set(done_ids)
        downloaded = [
            replace(d, has_epub=True, file_missing=False) if d.id in done_set else d for d in downloaded
        ]
    if mapping:
        downloaded = [
            replace(d, author_name=mapping[d.author_source_key])
            if d.author_name is None and d.author_source_key and d.author_source_key in mapping
            else d
            for d in downloaded
        ]

    titles_out, new_titles_out, new_count = _upsert_batch(
        existing_meta,
        downloaded,
        uow,
        failed_records=failed_records,
        failed_repo=FailedNovelRepository(
            uow.session,
            max_retries=resolve_failed_max_retries(uow.session),
        ),
        titles=titles,
    )
    if done_ids:
        logger.info(f"_persist: {len(done_ids)} novels marked EPUB DONE")
    if mapping:
        writeback_pixiv_author_names(mapping, uow)
    return titles_out, new_titles_out, new_count
