"""Unified ingestion pipeline — plan → download → gate → persist → writeback.

This module is the single ingestion pipeline for every novel-fetching task.
Registered tasks (``tasks/novels.py``) are now thin adapters over
:func:`ingest`: they only do the discovery/enumeration work (ranking,
search, follow feeds, author catalogues) and then hand the collected novel
list (or an explicit id list) to :func:`ingest`, which owns the rest:

1. plan (read-only, no write transaction) — decide what still needs downloading;
2. download (concurrent, no DB access);
3. asset gate (``image_downloader.await_all()``);
4. author-name collect (lock-free) before the write transaction;
5. persist + author-name writeback in a single short write transaction
   (``run_write_transaction`` — no global lock, retries brief lock conflicts).

Nothing here depends on ``copixiv.tasks`` — callers
pass the fields they need (``session_factory``, ``client``,
``file_storage``, ``image_downloader``) explicitly.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from copixiv.core.draft import NovelDraft, NovelInfoLike, build_from_novel_info
from copixiv.core.models import SOURCE_PIXIV
from copixiv.db.tx import read_transaction, run_write_transaction
from copixiv.db.uow import SqlUnitOfWork
from copixiv.features.authors.service import collect_author_names, writeback_author_names
from copixiv.features.failures.repo import FailedNovelRepository
from copixiv.features.novels.repo import SQLAlchemyNovelRepository
from copixiv.features.series.service import resolve_series_indices
from copixiv.features.system.service import resolve_failed_max_retries
from copixiv.log import logger

from .asset_pipeline import AssetBatch
from .download import fetch_novel_and_assets
from .persist import persist_novels

# ---------------------------------------------------------------------------
# Concurrent download
# ---------------------------------------------------------------------------


async def _download_novels(
    novel_ids: list[int],
    client,
    file_storage,
    image_downloader,
    force: bool = False,
    stored_paths: dict[int, str] | None = None,
    asset_batch: AssetBatch | None = None,
    series_dirs: Mapping[int, Path] | None = None,
    existing_ids_map: Mapping[int, int] | None = None,
) -> tuple[list[NovelDraft], list[tuple[int, str]]]:
    """Download novels via webview concurrently.

    Fires all webview_novel calls in parallel — the client semaphore + LRU
    account selection distribute the load across accounts automatically.
    Each novel's text, images, and EPUB are processed as it completes.

    *stored_paths* maps already-known ids to their ``novel.path`` so the body
    is written to the file the read path actually resolves (see
    ``_plan_batch``); ids not in it are new and get a freshly computed path.

    Pure download phase: no database access at all (no write transaction
    is ever held across network I/O).  Failed downloads are returned as
    ``(novel_id, reason)`` records for the caller to persist inside the
    write transaction.

    An empty ``webview_novel`` response (deleted/restricted novel) is
    recorded as a failure too, with reason "webview_novel 返回空" — the
    same ledger convention as the single-novel path, so both paths leave a
    trace for permanently-gone content.
    """
    if not novel_ids:
        return [], []

    async def _fetch_one(nid: int) -> NovelDraft | None:
        data = await fetch_novel_and_assets(
            nid,
            client,
            file_storage,
            image_downloader,
            force,
            stored_path=(stored_paths or {}).get(nid),
            asset_batch=asset_batch,
            series_dirs=series_dirs,
            existing_novel_id=(existing_ids_map or {}).get(nid),
        )
        if data is None:
            logger.warning(f"下载: #{nid} webview 返回空")
        return data

    results = await asyncio.gather(
        *[_fetch_one(nid) for nid in novel_ids],
        return_exceptions=True,
    )

    valid: list[NovelDraft] = []
    failed_records: list[tuple[int, str]] = []
    for nid, result in zip(novel_ids, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            logger.error(f"下载: #{nid} 失败: {type(result).__name__}: {result}")
            failed_records.append((nid, str(result)))
        elif result is None:
            failed_records.append((nid, "webview_novel 返回空"))
        else:
            valid.append(result)

    logger.info(
        f"_download_novels: {len(valid)}/{len(novel_ids)} downloaded successfully",
    )
    return valid, failed_records


# ---------------------------------------------------------------------------
# Plan / persist phases
# ---------------------------------------------------------------------------


def _plan_batch(
    novels: list[NovelInfoLike],
    uow,
    force: bool = False,
    failed_repo=None,
) -> tuple[list[NovelDraft], frozenset[int], list[int], dict[int, str]]:
    """Plan phase (read-only): decide what to download and what to upsert.

    Must run outside the write transaction — it only reads.  Returns
    ``(existing_meta, missing_index_ids, download_ids, stored_paths)`` where
    ``existing_meta`` holds the metadata drafts of already-known novels (empty
    when ``force`` or scheduled for re-download), ``missing_index_ids`` marks
    known rows whose stored ``series_index`` is currently NULL,
    ``download_ids`` are the novel IDs that still need downloading (including
    already-persisted rows still carrying a retryable failure record, e.g. a
    previous asset/EPUB failure), and ``stored_paths`` maps every already-known
    id to the file anchor in the database.

    ``stored_paths`` exists because ``novel.path`` is written once and then
    only ever filled when NULL: it is a file anchor, not a derived value.
    The download phase must write to *that* path rather than to
    ``build_path(id, current_title)`` — otherwise a work the author renames
    gets its body stored under a new filename while the read path (download
    / export / delete) keeps resolving the old one, so readers silently get
    stale text and the "did the body change?" check compares against a file
    that does not exist.
    """
    if not novels:
        return [], frozenset(), [], {}

    ids = {n.id for n in novels}
    repo = SQLAlchemyNovelRepository(uow.session)
    existing_by_key = repo.get_existing_by_source_keys(SOURCE_PIXIV, (str(i) for i in ids))
    existing_key_ints = {int(k) for k in existing_by_key if k.isdigit()}
    existing_db_ids = {int(v.id) for v in existing_by_key.values()}
    existing = existing_key_ints | (repo.get_existing_ids(ids - existing_key_ints))
    existing_db_by_source_id: dict[int, int] = {
        int(k): int(v.id) for k, v in existing_by_key.items() if k.isdigit()
    }
    for eid in existing:
        existing_db_by_source_id.setdefault(eid, eid)

    skip_ids: set[int] = set()
    retry_existing: set[int] = set()
    if failed_repo is not None and not force:
        skip_ids = failed_repo.get_skip_ids(ids - existing)
        retry_existing = failed_repo.get_retryable_ids(ids & existing)

    need_download = ids if force else (ids - existing - skip_ids) | retry_existing

    logger.info(
        f"_plan_batch: {len(novels)} novels — "
        f"{len(existing)} in DB, {len(skip_ids)} failed-too-many-times, "
        f"{len(need_download)} need download",
    )

    existing_meta: list[NovelDraft] = []
    missing_index_ids: frozenset[int] = frozenset()
    if not force and existing:
        existing_meta = [
            build_from_novel_info(n) for n in novels if n.id in existing and n.id not in need_download
        ]
        series_meta_ids = {
            existing_db_by_source_id[d.id] for d in existing_meta if d.series_id and d.id is not None
        } | existing_db_ids
        if series_meta_ids:
            missing_db_ids = repo.get_ids_missing_series_index(series_meta_ids)
            db_to_source_id = {v: k for k, v in existing_db_by_source_id.items()}
            missing_index_ids = frozenset(db_to_source_id.get(mid, mid) for mid in missing_db_ids)

    download_ids = list(dict.fromkeys(n.id for n in novels if n.id in need_download))
    stored_paths: dict[int, str] = {}
    if download_ids:
        dl_by_key = repo.get_existing_by_source_keys(SOURCE_PIXIV, (str(i) for i in download_ids))
        for skey, sn in dl_by_key.items():
            if skey.isdigit() and sn.path:
                stored_paths[int(skey)] = sn.path
        remaining = {i for i in download_ids if i not in stored_paths}
        if remaining:
            stored_paths.update(repo.get_stored_paths(remaining))
    return existing_meta, missing_index_ids, download_ids, stored_paths


def _upsert_batch(
    existing_meta: list[NovelDraft],
    downloaded: list[NovelDraft],
    uow,
    *,
    failed_records: list[tuple[int, str]],
    failed_repo,
    titles: dict[int, str],
) -> tuple[list[str], list[str], int]:
    """Persist phase（只写）：在调用方的短写事务里跑。

    记录失败、upsert 已有元数据与刚下载的条目、清掉成功项的失败标记 —— 全部
    落在**调用方**的事务里（本函数从不自己开事务，也不 commit）。返回
    ``(本轮下载到的标题, 本轮新增标题, 新插入行数)``。

    ``failed_novel`` 表刻意不设外键（见 :class:`FailedNovelRepository`），
    因此无论是在落库前下载阶段失败的新书、还是下载成功但后续资产处理失败的书，
    都能在下方统一写入失败台账。
    """
    new_count = 0
    titles_out: list[str] = []
    new_titles_out: list[str] = []

    if existing_meta:
        new_count += persist_novels(uow, existing_meta)
        logger.info(f"_upsert_batch: metadata upsert done for {len(existing_meta)} existing novels")

    if downloaded:
        success_ids = {d.id for d in downloaded if d.id is not None}
        already_in_db = SQLAlchemyNovelRepository(uow.session).get_existing_ids(success_ids)
        # ``path`` is fill-once by default ("non-empty wins"), because it is the
        # anchor every reader resolves and rewriting it would orphan the file
        # that is already there.  The download path is the one writer allowed to
        # replace it: ``FileStorage.adopt_anchor`` refuses a stored path that
        # escapes the root or exceeds ``NAME_MAX``, and the
        # body is then written to a freshly computed name.  The row must follow,
        # or the file lands where nothing reads it.
        #
        # Scoped to *this* call site rather than added to the repository's
        # global ``update_fields_set``: ``sync_novel`` also upserts drafts, and
        # its contract is explicitly "a source-side rename must NOT move the
        # path" (``tests/api/test_novel_sync.py``).  Downloading is the only
        # path that may have just written a different file.
        new_count += persist_novels(uow, downloaded, force_update=["path"])
        # A novel that both downloaded successfully AND has a recorded failure
        # (e.g. an asset-processing failure) keeps its ledger entry — forgetting
        # it would erase the "downloaded but asset failed" trace.  Only clean
        # successes clear the ledger.
        failed_ids = {nid for nid, _ in failed_records}
        failed_repo.forget_many(success_ids - failed_ids)
        titles_out = [d.title for d in downloaded if d.title]
        new_titles_out = [d.title for d in downloaded if d.title and d.id not in already_in_db]
        logger.info(f"_upsert_batch: {len(downloaded)} novels downloaded and upserted")

    for nid, reason in failed_records:
        failed_repo.record(
            nid,
            "download",
            reason,
            title=titles.get(nid),
            source=SOURCE_PIXIV,
            source_key=str(nid),
        )

    return titles_out, new_titles_out, new_count


# ---------------------------------------------------------------------------
# Ingest outcome
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestOutcome:
    """Result of one :func:`ingest` call.

    ``titles`` lists the titles of novels **fetched and persisted** this call;
    ``new_author_ids`` is the set of authors seen among downloaded novels;
    ``failed`` carries every recorded failure ``(novel_id, reason)``
    (webview-empty / network / asset processing);
    ``new_count`` is the number of newly-inserted novel rows (0 when the
    novel already existed);
    ``rewritten_ids`` are the novels whose **body file this call replaced**.

    ``new_count`` and ``rewritten_ids`` answer two different questions and
    neither implies the other, which is why both exist:

    * a *new* novel is always written (``new_count`` 1 → also rewritten);
    * a *re-download* of a known novel writes nothing when the body is
      byte-identical (that is the content-change check in
      ``download_novel``), but **does** write when the author edited the
      text — ``new_count`` stays 0 in both cases.

    The single-novel adapter used to fold them together (``titles and
    new_count``), so a re-download that genuinely replaced the text still
    reported 「已存在，跳过」.  Reporting the rewrite separately is what lets
    the summary state what actually happened without re-deriving it from
    ``titles``.
    """

    titles: list[str] = field(default_factory=list)
    new_titles: list[str] = field(default_factory=list)
    new_author_ids: set[int] = field(default_factory=set)
    failed: list[tuple[int, str]] = field(default_factory=list)
    new_count: int = 0
    rewritten_ids: set[int] = field(default_factory=set)

    @property
    def failed_ids(self) -> list[int]:
        """The ids behind :attr:`failed`, in first-seen order and deduped.

        Task adapters put this on :class:`~copixiv.core.models.TaskResult` so
        the outcome of a batch is machine-readable.  Without it a partially
        failed run is indistinguishable from a clean one: the summary says
        "新增 N 本" either way, and the per-item failures only exist in the
        ledger and the log text.
        """
        return list(dict.fromkeys(nid for nid, _ in self.failed))


# ---------------------------------------------------------------------------
# The pipeline
# ---------------------------------------------------------------------------
#
# ``ingest`` 读起来应该就是它自己的编号：plan → download → gate → collect →
# persist。每一步都在这里是一个**命名函数**，因为它各有一条自己的纪律（哪一步
# 可以碰数据库、哪一步不能持写事务），而且各自有独立的失败语义。写成一步一个
# 内联块的时候，这些纪律只能靠注释区分；写成函数之后函数边界就是它们。


@dataclass(frozen=True)
class _RoundPlan:
    """整轮的计划：已知的元数据、缺章节号的既有 id、真正要下载的 id、已有行的落盘锚点。"""

    existing_meta: list[NovelDraft]
    missing_index_ids: frozenset[int]
    download_ids: list[int]
    stored_paths: dict[int, str]
    series_paths: dict[int, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class _AssetOutcome:
    """图片 / EPUB 收尾的结果：本轮的失败、以及真的做完的 id。"""

    failures: list[tuple[int, str]]
    done_ids: list[int]


@dataclass(frozen=True)
class _AuthorNames:
    """已解析的作者名，连同"这一轮见过哪些作者"一起带走。"""

    mapping: dict[int, str]
    author_ids: set[int]


def _plan_round(
    novels: list[NovelInfoLike] | None,
    ids: list[int] | None,
    uow: SqlUnitOfWork,
    *,
    force: bool,
) -> _RoundPlan:
    """Plan phase（只读、短事务）—— 决定下载什么、upsert 什么。

    *novels* 与 *ids* 是两条入口：前者带来源元数据，后者只是"我要这些编号"
    （单本 ``novel_fetch``）。两条都归结成一个 :class:`_RoundPlan`，之后的
    阶段因此不必再问"是哪条入口进来的"。

    同步：只做数据库读取，由 async 的 :func:`ingest` 用
    ``read_transaction(uow, lambda u: _plan_round(...))`` 包住——那一次
    ``asyncio.to_thread`` 既把这堆阻塞读放到事件循环之外，也提供事务边界，
    所以本函数**自己不开** ``uow.begin()``（开了会与 read_transaction 的事务
    嵌套）。
    """
    if novels:
        existing_meta, missing_index_ids, download_ids, stored_paths = _plan_batch(
            novels,
            uow,
            force=force,
            failed_repo=FailedNovelRepository(
                uow.session,
                max_retries=resolve_failed_max_retries(uow.session),
            ),
        )
        need_set = set(download_ids)
        series_ids = {
            int(n.series.id)
            for n in novels
            if n.id in need_set and n.series is not None and getattr(n.series, "id", None)
        }
        repo = SQLAlchemyNovelRepository(uow.session)
        series_paths: dict[int, list[str]] = {}
        if series_ids:
            by_key = repo.get_series_paths_by_source_keys(SOURCE_PIXIV, (str(s) for s in series_ids))
            for skey, plist in by_key.items():
                if skey.isdigit():
                    series_paths[int(skey)] = plist
            remaining_sids = series_ids - set(series_paths)
            if remaining_sids:
                series_paths.update(repo.get_series_paths(remaining_sids))
        return _RoundPlan(existing_meta, missing_index_ids, download_ids, stored_paths, series_paths)

    download_ids = list(dict.fromkeys(ids or []))
    stored_paths = {}
    if download_ids:
        repo = SQLAlchemyNovelRepository(uow.session)
        existing_by_key = repo.get_existing_by_source_keys(SOURCE_PIXIV, (str(i) for i in download_ids))
        for skey, sn in existing_by_key.items():
            if skey.isdigit() and sn.path:
                stored_paths[int(skey)] = sn.path
        remaining = {i for i in download_ids if i not in stored_paths}
        if remaining:
            stored_paths.update(repo.get_stored_paths(remaining))
    return _RoundPlan([], frozenset(), download_ids, stored_paths)


async def _resolve_round_indices(
    existing_meta: list[NovelDraft],
    missing_index_ids: frozenset[int],
    downloaded: list[NovelDraft],
    client,
) -> tuple[list[NovelDraft], list[NovelDraft]]:
    """Resolve missing ``series_index`` from series rosters for new and known rows.

    New downloads fall back here when webview navigation cannot anchor their
    chapter number; known rows in *missing_index_ids* also enter here because
    listing endpoints omit ``series.index`` (e.g. a standalone novel later
    added to a series).
    """
    if client is None:
        return existing_meta, downloaded
    meta_need = [d for d in existing_meta if d.series_id and d.id in missing_index_ids]
    if not meta_need and not downloaded:
        return existing_meta, downloaded
    combined = await resolve_series_indices([*meta_need, *downloaded], client)
    split = len(meta_need)
    if split:
        by_id = {d.id: d for d in combined[:split]}
        existing_meta = [by_id.get(d.id, d) for d in existing_meta]
    return existing_meta, combined[split:]


async def _download_round(
    download_ids: list[int],
    client,
    file_storage,
    image_downloader,
    *,
    force: bool,
    stored_paths: dict[int, str],
    asset_batch: AssetBatch | None = None,
    series_dirs: Mapping[int, Path] | None = None,
    existing_ids_map: Mapping[int, int] | None = None,
) -> tuple[list[NovelDraft], list[tuple[int, str]]]:
    """Download phase —— 并发网络 / 文件 I/O，**不碰数据库**。

    没有 client 时，要下载的那些 id 记成**失败**而不是静默跳过。装配阶段被裁掉
    的客户端不该让整轮抛异常（"这些 id 需要下载"仍然是真的），但也绝不能读成
    成功：那条路径会让 ``novel_fetch`` 落到「已存在，跳过」的汇总，于是任务行
    写着 success，而书一本都没下、行也不存在（2026-10-24 探针复现）。失败进
    ``failed_novel`` 台账，与真正的下载失败同一条流水线——operator 能在
    「下载失败」页看见它们，重试也有入口。
    """
    if not download_ids:
        return [], []
    if client is None:
        logger.warning(
            f"ingest: {len(download_ids)} novels need download "
            f"but no client provided — recording them as failed",
        )
        return [], [(nid, "缺少 pixiv 客户端（装配阶段未提供 client）") for nid in download_ids]
    return await _download_novels(
        download_ids,
        client,
        file_storage,
        image_downloader,
        force=force,
        stored_paths=stored_paths,
        asset_batch=asset_batch,
        series_dirs=series_dirs,
    )


async def _settle_assets(
    image_downloader,
    downloaded: list[NovelDraft],
    asset_batch: AssetBatch | None = None,
) -> _AssetOutcome:
    """Gate phase —— 等本轮的后台图片 / EPUB 任务收尾。

    写事务因此只看见文件**确实在盘上**的条目（没有"下载完了但 EPUB 还没好"
    的竞态）。失败与"真的做完了"一起带回去，与下载失败在同一个事务里落库。

    使用调用专属的 ``AssetBatch`` 隔离并发任务（``novel_ranking`` /
    ``novel_search`` 扇出多个 ``author_fetch``），确保即便两批重叠到同一本
    小说，也能各自拿到独立、完整的完成通知与结局状态。
    """
    if image_downloader is None or asset_batch is None:
        return _AssetOutcome([], [])

    failures = await asset_batch.await_all()
    if failures:
        logger.warning(
            f"ingest: {len(failures)} novels failed image/EPUB processing",
        )
    outcomes = asset_batch.drain_outcomes()

    done_ids = [nid for nid, outcome in outcomes.items() if outcome == "done"]
    return _AssetOutcome(failures, done_ids)


async def _collect_names(
    downloaded: list[NovelDraft],
    uow: SqlUnitOfWork,
    client,
) -> _AuthorNames:
    """Collect phase —— 作者名解析，**在写事务之外**（免锁读 + 网络）。

    把"见到过哪些作者"和"解析出哪些名字"一起返回，因为它们来自同一批 draft
    的同一个字段：调用方要么两个都要（persist 收尾 + 任务结果），要么两个都不
    要。分成两次推导会让"这一轮见过的作者"在一个阶段被重算一遍。
    """
    author_ids = {d.author_id for d in downloaded if d.author_id}
    if not author_ids or client is None:
        return _AuthorNames({}, author_ids)
    return _AuthorNames(
        await collect_author_names(author_ids, uow=uow, client=client),
        author_ids,
    )


async def ingest(
    novels: list[NovelInfoLike] | None = None,
    *,
    ids: list[int] | None = None,
    force: bool = False,
    session_factory,
    client=None,
    file_storage=None,
    image_downloader=None,
) -> IngestOutcome:
    """Process a batch of novels end-to-end: plan → download → gate → collect → persist.

    The body below *is* that list — one named step per phase, each owning its
    own rule about when it may touch the database:

    ==================  ====================  ===================================
    phase               database              why it is shaped that way
    ==================  ====================  ===================================
    ``_plan_round``     read-only, short       decides what to download; must not
                        transaction           hold anything across the network
    ``_download_round`` **none**              concurrent webview + file I/O
    ``_settle_assets``  **none**              waits for in-flight image/EPUB work
    ``_collect_names``  lock-free reads       author names, local table first
    ``_persist_round``  one short write       upsert + status + writeback, atomic
                        transaction
    ==================  ====================  ===================================

    Concurrent calls are safe: no phase holds a write transaction across network
    I/O, and the persist phase is a ``run_write_transaction`` that retries
    transient LockNotAvailable instead of serializing every write through a
    global lock.

    When *novels* is provided, the plan phase decides what to download.  When
    *novels* is omitted but *ids* is given, every id is downloaded
    unconditionally (no plan) — this is the single-novel path
    (``novel_fetch``); the failure ledger still gets its record/forget
    semantics through the persist phase.

    Author-name resolution is two-phase: :func:`_collect_names` (i.e.
    :func:`collect_author_names`) runs *outside* the write transaction, and
    :func:`writeback_author_names` runs *inside* the same short persist
    transaction — the final D3 shape.
    """
    if not novels and not ids:
        return IngestOutcome()

    uow = SqlUnitOfWork(session_factory)

    # 计划阶段是同步 DB 读：``read_transaction`` 提供事务边界并把整段搬出循环。
    plan = await read_transaction(
        uow,
        lambda read_uow: _plan_round(novels, ids, read_uow, force=force),
    )

    asset_batch = image_downloader.new_batch() if image_downloader is not None else None
    series_dirs: dict[int, Path] = {}
    if file_storage is not None and plan.series_paths:
        for sid, spaths in plan.series_paths.items():
            if existing_dir := file_storage.find_existing_series_dir(spaths, SOURCE_PIXIV):
                series_dirs[sid] = existing_dir

    downloaded, failed_records = await _download_round(
        plan.download_ids,
        client,
        file_storage,
        image_downloader,
        force=force,
        stored_paths=plan.stored_paths,
        asset_batch=asset_batch,
        series_dirs=series_dirs,
    )

    existing_meta, downloaded = await _resolve_round_indices(
        plan.existing_meta,
        plan.missing_index_ids,
        downloaded,
        client,
    )

    assets = await _settle_assets(image_downloader, downloaded, asset_batch=asset_batch)

    names = await _collect_names(downloaded, uow, client)

    titles, new_titles, new_count = await run_write_transaction(
        uow,
        lambda write_uow: _persist_round(
            write_uow,
            existing_meta,
            downloaded,
            failed_records=failed_records + assets.failures,
            titles=_titles_by_id(novels, downloaded),
            done_ids=assets.done_ids,
            mapping=names.mapping,
        ),
    )

    return IngestOutcome(
        titles=titles,
        new_titles=new_titles,
        new_author_ids=names.author_ids,
        failed=failed_records + assets.failures,
        new_count=new_count,
        # 正文文件这一轮被替换过的 id。只有下载阶段知道这件事（内容比较发生在
        # 那里），而 ``new_count`` 答不出它：改写正文的重抓不插入新行。
        rewritten_ids={d.id for d in downloaded if d.rewrote_body and d.id is not None},
    )


def _titles_by_id(
    novels: list[NovelInfoLike] | None,
    downloaded: list[NovelDraft],
) -> dict[int, str]:
    """``{novel_id: title}`` —— 失败台账里给人看的标签，**不为此再问 pixiv**。

    ``novels`` 里的条目优先（来源元数据本来就在手上），``downloaded`` 补上它的
    空档。单本路径（只有 ``ids``）没有元数据入口，于是 asset 失败靠下载到的
    draft 填标签；两处都没有的，标签就留空——那是"这条失败没有可显示的名字"，
    比编一个 ID 字符串好。
    """
    titles: dict[int, str] = {}
    for n in novels or []:
        if getattr(n, "title", None):
            titles.setdefault(n.id, n.title)
    for draft in downloaded:
        if draft.title and draft.id is not None:
            titles.setdefault(draft.id, draft.title)
    return titles


def _persist_round(
    uow: SqlUnitOfWork,
    existing_meta: list[NovelDraft],
    downloaded: list[NovelDraft],
    *,
    failed_records: list[tuple[int, str]],
    titles: dict[int, str],
    done_ids: list[int],
    mapping: dict[int, str],
) -> tuple[list[str], list[str], int]:
    """Persist phase —— 一个短写事务里的全部写操作，**没有全局写锁**。

    ``run_write_transaction`` 在 LockNotAvailable（SQLSTATE 55P03）上退避重试，
    而不是把每一次写都串行化：扇出任务并不持全局锁，热点标签行上短暂的争用
    应该自愈。

    顺序是有意义的：先 upsert（draft 的 has_epub=PENDING 落库），再按生产方
    自报的结果把它翻成 DONE。同一个事务里没有中间态对外可见。

    同步：它是 ``run_write_transaction`` 的 ``fn`` 回调，整个回调（含 BEGIN /
    COMMIT）跑在同一个 worker 线程里，绝不能是 ``async def``——anyio 不会 await
    协程，只会把它当普通返回值，写入就静默丢了。
    """
    if done_ids:
        done_set = set(done_ids)
        downloaded = [
            replace(d, has_epub=True, file_missing=False) if d.id in done_set else d for d in downloaded
        ]

    titles_out, new_titles_out, new_count = _upsert_batch(
        existing_meta,
        downloaded,
        uow,
        failed_records=failed_records,
        failed_repo=FailedNovelRepository(uow.session),
        titles=titles,
    )
    if done_ids:
        logger.info(f"_persist: {len(done_ids)} novels marked EPUB DONE")
    if mapping:
        writeback_author_names(mapping, uow)
    return titles_out, new_titles_out, new_count
