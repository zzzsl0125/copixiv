# Copixiv Frontend

多数据源小说管理器前端（Pixiv / ESJ Zone / 本地上传）：Vue 3 + TypeScript + Vite + Tailwind CSS v4。

## 开发

```bash
npm install
npm run dev        # 开发服务器，默认 http://localhost:5173
npm run typecheck  # vue-tsc 类型检查
npm run build      # vue-tsc 类型检查 + vite build
npm run codegen    # 由 openapi.json 生成 src/types/api.generated.ts
```

开发服务器的 `/api` 请求由 Vite 代理到 `http://127.0.0.1:9000`（见 `vite.config.ts`），前端始终使用同源 `/api` 路径。

## 生产部署

前端由后端（`copixiv.service`，`:9000`）直接静态托管 `frontend/dist`（`copixiv.app.mount_frontend`）。Node 仅在构建阶段使用：

```bash
cd frontend && npm run build   # 产出 dist/，之后不需要重启后端
```

- 构建是部署前步骤，不放在 systemd 的 `ExecStartPre` 中
- 页面与 API 同源同端口（`:9000`），不再运行独立的 `vite preview` 进程

常用排障命令：

```bash
journalctl -u copixiv -n 100      # 后端（含静态托管）日志
bash ../scripts/diag_frontend.sh  # 构建 + 伺服诊断
```

## 后端契约

- 小说列表：`GET /api/novels`，响应 `{novels, cursor, has_excluded}`；`has_epub` 为枚举整数（0 无 / 1 生成中 / 2 可用 / 3 无图 / 4 缺源文件），`source` 为来源插件标识（如 `'pixiv' | 'esj' | 'local'`），同时携带 `external_url`、`can_sync`、`is_series`、`chapter_count`；默认列表会将同系列小说折叠为 1 张系列卡，点击卡片系列名跳转 `series_id:<id>;` 查看各章明细
- 系列卡片动作：`GET /api/novels/series/{series_id}/download` 按需即时合并下载（TXT / EPUB3）、`POST /api/novels/series/{series_id}/favourite`、`PATCH /api/novels/series/{series_id}`、`POST /api/novels/series/{series_id}/sync`、`DELETE /api/novels/series/{series_id}`
- 数据源管理：`/sources` 页通过 `/api/sources` 动态发现已注册插件、编辑配置/凭据及发起即时抓书任务
- 批量辅助：`POST /api/novels/by-ids`（按选中 ID 顺序返回卡片投影）、`POST /api/novels/sort-ids`（支持 `id` / `like` / `view` / `text` / `create_time`）、`POST /api/novels/match-ids` 与 `GET /api/novels/{ids,count}` 均按当前筛选语义支持 `exclude_blocked`；批量编辑/标签/删除/导出默认启用 `expand_series` / `merge_series`（在章节钻取视图下为 `false`）
- 凭据列表：`/api/sources/{source}/credentials` 返回掩码凭据（`****xxxx`），编辑时不要把掩码写回

## API 客户端与访问控制

所有 API 请求通过 `src/api/client.ts` 基于 `openapi-fetch`（类型来自 `src/types/api.generated.ts`）发起，始终使用同源 `/api` 前缀；带进度的文件上传通过 `uploadWithProgress`（XHR）发送，直接下载链接通过 `buildApiUrl` 构造。

访问控制由后端 `config.yaml` 中的 `server.allowed_cidrs`、`server.allowed_hosts` 与 `server.allowed_origins` 统一负责（同源部署无需前端注入 API Key）。

## 排障

- **页面 404 / 还是旧版**：确认 `frontend/dist/index.html` 存在且已重新 `npm run build`；`curl -I http://127.0.0.1:9000/` 应返回 `200 text/html`
- **页面能开但数据空白**：确认后端在 9000 端口运行，`curl http://127.0.0.1:9000/api/system/config` 应返回 JSON
- **CORS**：生产环境同源同端口；开发服务器（`:5173`）白名单默认允许 `localhost` / `127.0.0.1` 的 `5173` / `4173`
