# copixiv (v3)

个人自托管多数据源中文小说**抓取 · 检索管理 · 导出下载**工具（内置 Pixiv、ESJZone 与本地上传）。

## 技术栈

| 维度 | 说明 |
|---|---|
| 后端 | Python 3.12+，FastAPI + SQLAlchemy 2.0 + Pydantic v2 + Alembic + `httpx` + Loguru |
| 检索引擎 | Rust 进程内引擎 (`crates/copixiv_rs`，PyO3 + `DocKey::Novel/Series` + `lasso` + `roaring` + `memchr` + `rayon` + `parking_lot`) |
| 前端 | Vue 3 + Vite + TypeScript + Tailwind CSS v4 + `@tanstack/vue-query` + `@tanstack/vue-virtual` + `reka-ui` |
| 数据库 | 系统原生 PostgreSQL 16（纯正数 `IDENTITY` 主键、`UNIQUE(source, source_key)`、Alembic 迁移链 `0001..0013_drop_pixiv_source_defaults`） |
| 磁盘与导出 | 统一运行目录 `COPIXIV_DATA_DIR`（默认 `./runtime/{download,backups,exports,log}`）+ 唯一流式 EPUB3 构建器 |
| 安全模型 | Localhost + EasyTier 网段白名单（`allowed_cidrs`）+ `HostValidationMiddleware` + `Origin`/`Sec-Fetch-Site` CSRF 防护 + `esj.base_url` SSRF 校验 |

---

## 快速开始

### 1. 环境要求

- Python 3.12+（[`uv`](https://docs.astral.sh/uv/)）
- Rust 工具链（`stable` `cargo` / `rustc`）与 `maturin`
- Node.js 20.19+（仅前端构建需要）
- 系统原生 PostgreSQL 16

### 2. 两层配置（部署层 + 运行层）

- **部署层**（`config.yaml` 或 `COPIXIV_` 环境变量，进程启动只读）：仅配置 `database_url`、`data_dir`（默认 `./runtime`）与 `server`（`bind_host`、`port`、`allowed_cidrs`、`allowed_hosts`、`allowed_origins`），见 [config.example.yaml](config.example.yaml)。
- **运行层**（数据库持久化 + 强类型 Pydantic 模型 → OpenAPI）：全局代理、Telegram 通知、默认导出格式与命名模板、浏览偏好，以及 `PixivConfig` / `EsjConfig` / `LocalConfig` 与凭据池，均在 Web UI **其他设置（`/settings`）** 与 **书源管理（`/sources`）** 中在线修改并热生效。

### 3. 构建与启动

```bash
uv sync --extra dev
PYO3_PYTHON=.venv/bin/python .venv/bin/maturin develop --release --manifest-path crates/copixiv_rs/Cargo.toml

# 构建前端静态产物（由后端同进程托管）
cd frontend && npm install && npm run build && cd ..

# 启动服务（默认监听 127.0.0.1:9000，内置 /healthz 健康检查）
.venv/bin/copixiv
```

### 4. Systemd 部署（系统原生 PG16）

仓库提供参数化的 [deploy/copixiv.service](deploy/copixiv.service)（依赖 `postgresql.service` 并内置 `pg_isready` 就绪等待）与发布脚本 [scripts/deploy_backend.sh](scripts/deploy_backend.sh)（通过 `/healthz` 轮询验证就绪）：

```bash
sudo cp deploy/copixiv.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now postgresql.service copixiv.service
```

### 5. 从 v2 离线迁移至 v3

请按 [docs/V3_REFACTOR_PLAN.md](docs/V3_REFACTOR_PLAN.md) 第 6 节割接 Runbook 执行备份与 staging 演练：

```bash
# 先干跑审查迁移计划
.venv/bin/python scripts/migrate_to_v3.py --database-url "$V3_DB_URL" --old-download-dir ./download --data-dir ./runtime --dry-run
# 确认无误后正式迁移
.venv/bin/python scripts/migrate_to_v3.py --database-url "$V3_DB_URL" --old-download-dir ./download --data-dir ./runtime --apply
```

---

## 核心特性与 API 概览

- **结构化查询与 Filter Chips**：`GET /api/novels`、`/count`、`/ids`、`POST /match-ids` 使用显式结构化参数（`view`、`source`、`series_id`、`author_id`、`tags[]`、`source_key`、`q`、`min_like`、`min_text`、`has_epub`），`q` 为纯粹自由文本（标题中含 `;` 不被拆解），裸外部 ID / 作品 URL 自动匹配 `source_key`。
- **类型化批量选择与导出**：批量操作与导出接口统一使用 `{ novel_ids, series_ids }`，按数据源 `fold_series` 配置折叠展示系列并在下载/导出时流式合成整本 TXT / EPUB3；所有下载/导出接口在省略格式参数时自动遵循 `SystemSettings.default_export_format`。
- **实体 Combobox**：`GET /api/novels/{author,series}/search?q=` 同时匹配内部 ID、`source_key` 与名称；新建本地实体与导入 Pixiv UID/系列均通过显式 `POST` 接口完成，`PATCH` 接口纯本地 DB 操作、零隐藏外部网络副作用。
- **单进程高可靠并发**：`SourceHttpManager.borrow()` 引用计数优雅退役保护在途抓取任务；`tasks/` 全异步 `asyncio.Event` 驱动、原子 CAS 防取消竞态、协作式 `cancel_event: threading.Event` 及时中断重线程任务、定时清理过期导出包。
- **架构边界**：详见 [docs/MODULARITY.md](docs/MODULARITY.md)（5 条核心 `.importlinter` 契约）。

---

## 质量门禁

```bash
# 一键 8 项验证（Rust fmt/clippy/test/maturin → ruff → mypy → import-linter → OpenAPI → pytest → alembic check → 前端 codegen/oxlint/vitest/build）
bash scripts/run_verification.sh
```
