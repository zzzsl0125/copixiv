# copixiv v3 目录边界与架构约束

> 本文件定义模块化单体的职责边界、依赖约定以及静态执法规则。

## 1. 目录职责

| 目录 / 模块 | 职责 |
|---|---|
| `app.py` / `middleware.py` / `error_handlers.py` / `lifespan.py` | 组合根：FastAPI 工厂、`/healthz` 健康检查、CIDR/Host/CSRF/CORS/GZip/AccessLog 中间件、域异常映射（含 `SourceChallengeError -> 503`）、生命周期装配与 SPA 静态托管 |
| `config.py` | 部署层配置模型（`AppConfig` / `ServerConfig`，`extra="forbid"`），仅管理 `database_url`、`data_dir` 与 `server` |
| `deps.py` | FastAPI DI 依赖（`get_uow` / `get_source_registry` / `get_source_service` / `get_source_http_manager` / `get_task_manager` 等） |
| `export_openapi.py` | 无 DB / 网络依赖导出 OpenAPI schema（`python -m copixiv.export_openapi`） |
| `core/` | 纯 Python 核心：`models.py`、`sources.py`、`draft.py`、`naming.py`、`search.py`、`text.py`、`time.py`、`snapshot_types.py`、`exceptions.py` |
| `db/` | PostgreSQL 16 唯一适配层：`engine.py` / `uow.py` / `tx.py` / `backup.py` / `models.py`（v3 纯正数 `IDENTITY` 主键 + `UNIQUE(source, source_key)`）/ `pg_objects.py` / `base.py` / `delta.py`（含 `Author.author_name` 追踪）/ `novel_snapshot.py` |
| `query_engine/` | 进程内查询引擎适配层：`port.py` / `adapter.py` / `sync.py` |
| `crates/copixiv_rs/` | Rust PyO3 原生检索引擎 crate：`DocKey::Novel | DocKey::Series`、`source_key` 零回表索引、dirty-flag 懒 `par_sort_unstable`、轻量 `tag_counts()`、后台 `StagingEngine` 原子 `swap_state` |
| `pixiv/` | 原生异步 `httpx` Pixiv 协议客户端与凭据池（刷新 400/401 自动写回 `valid=False`） |
| `sources/` | 多数据源协议插件适配层：`base.py` / `http.py`（带 `borrow()` 引用计数优雅退役与独立 `image_client`）/ `registry.py` / `pixiv.py` / `local.py` / `esj/`（支持自定义镜像与 SSRF 校验） |
| `storage/` | 本地存储与文件处理：`file_storage.py`（统一分片路径）/ `image_downloader.py` / `encoding.py` / `orphan_cleanup.py` / `zip.py` / `atomic.py` / `epub/`（唯一流式 EPUB3 构建器） |
| `notify/` | 通知后端适配：`telegram.py` |
| `tasks/` | 纯 `asyncio.Event` 驱动任务内核（无 1s 轮询、无事件循环同步 DB I/O、原子 CAS 防取消竞态、协作式 `cancel_event: threading.Event`）+ 业务与维护任务 |
| `features/` | 业务功能切片：`authors/`、`series/`（含 Combobox `search` + 显式创建/导入）、`failures/`、`library/`、`sources/`、`system/`（强类型 `SystemSettings`）、`tags/`、`search_history.py`、`novels/`（结构化查询路由与 `{novel_ids, series_ids}` 批量接口） |

## 2. 5 条核心架构契约（由 `.importlinter` + `lint-imports` 强制执行）

1. **`core-is-pure`**：`copixiv.core` 为纯 Python 层，禁止导入 `copixiv.{db,features,tasks,pixiv,sources,storage,notify,query_engine,app}` 以及 `fastapi` / `sqlalchemy`。
2. **`no-removed-vendors`**：全仓禁止引入已淘汰的第三方依赖（`pixivpy3` / `requests` / `ebooklib` / `lxml`）。
3. **`db-is-the-only-sql-layer`**：`copixiv.{core,pixiv,sources,storage,notify,query_engine}` 禁止导入 `sqlalchemy`。
4. **`tasks-no-fastapi`**：`tasks/` 运行时与任务适配器（除 `tasks.api`）禁止依赖 `fastapi`。
5. **`storage-isolated-from-sources`**：`copixiv.storage` 不得反向依赖 `copixiv.pixiv` 或 `copixiv.sources`。

## 3. 关键运行纪律

1. **两层配置隔离**：部署层（`config.yaml` / `COPIXIV_`）进程启动只读；运行层（`SystemSettings`、`PixivConfig`、`EsjConfig`、`LocalConfig`）持久化于 DB 并通过 OpenAPI 同步为强类型前端卡片。
2. **写事务与内存索引一致性**：所有写事务通过 `run_write_transaction[_sync]` 执行并仅在 `after_commit` 后增量同步至 `copixiv_rs`；回滚绝不污染内存索引；大重建在后台 `StagingEngine` 完成后原子切换，不阻塞 HTTP 请求。
3. **ORM 与迁移同步**：修改 `db/models.py` 或 `db/pg_objects.py` 后必须通过 `alembic -x url=... check`（指向 `copixiv_test`）。
4. **前端状态隔离**：壳层 UI 状态（`isBatchMode` / `selectedNovelIds` / `selectedSeriesIds` / `isInCollectionView` / `refreshNonce`）由 `App.vue` 通过 `useProvideNovelShellState()` 注入；列表结构化筛选与 Filter Chips 由 `useNovelQueryState` 同步至 URL；批量已选分页由 Vue Query 驱动。
