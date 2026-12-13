# Misaka Danmu Server Fork 开发交接文档（HANDOFF）

## 1. 上游 `v2.8.9` → `v2.9.5` 迁移摘要

本次同步采用 `git merge --no-ff` 将上游 `l429609201/misaka_danmu_server` 从 `v2.8.9` (`0175152`) 合并至 `v2.9.5` (`0a7ecae`)，保留完整双向祖先历史（确保 GitHub Fork Sync 工作流不断裂）。

### 上游 v2.9.x 架构核心变化
- **数据访问层**：删除 `src/db/crud/*`，统一收口为 `DatabaseService`（`get_database_service()`）+ `src/db/repositories/*` + `async with db.transaction():`。
- **配置与缓存**：`config_manager` 统一重构为 `ConfigService`（`config_service`）；各模块进程内缓存迁入 `CacheService`。
- **文件存储**：弹幕与资源文件 I/O 统一收口到 `FileStorageService`（`src/services/file_storage_service.py`）。
- **Webhook 拆层**：`BaseWebhook`（`src/webhook/base.py`）成为纯无状态解析器，仅持有 `self.logger` 与 `self.events: list[WebhookEvent]`；业务调度和外部调用全部在 `src/workflows/webhook_receive.py` / `webhook_dispatch.py` 中完成。
- **流控计数契约**：`src/rate_limiter.py` 移除了所有外部 `.increment()` / `.increment_fallback()` 调用点，改为在 `check()` / `check_fallback()` 中“下载前统一占额”（除 `__control_api_status_check__`、`__ui_status_check__` 状态探测哨兵外）。

---

## 2. 22 个 Fork 定制文件迁移处置记录

### A. 上游已原生吸收（4 项，直接采用上游实现，删除旧补丁）
1. `src/utils/image_utils.py` → 采用上游 `src/workflows/image_download.py`（SHA-256 内容寻址 + `.webp` 编码 + 写前判存）。
2. `src/media_servers/jellyfin.py` → 采用上游实现（已切换 `Authorization: MediaBrowser Token="..."`）。
3. `src/db/crud/reassociation.py` → 采用上游 `src/db/repositories/reassociation.py` + `src/workflows/reassociation_flow.py`（已含 `remove_episode` 先删 `flush()` 与 `-(i+1)` 两步重排）。
4. `src/tasks/import_core.py` → 采用上游 `src/workflows/import_completion.py`（`db.transaction()` 自动提交 `mediaServerEpisodeId`）。

### B. 精准移植到 v2.9.5 新路径（4 项）
5. **弹幕文件丢失刷新自愈**：移植到 `src/workflows/danmaku_import.py::save_danmaku_for_episode`，在 `import_if_increased` 与普通刷新两条跳过分支均校验 `_has_existing_danmaku_file(fs, ...)`（`fs.resolve_fs_path` + `fs.exists`），磁盘文件缺失时不再因条数未增加跳过刷新。
6. **分集 URL 变更联动更新 `providerEpisodeId` 和标题**：移植到 `src/db/repositories/episode.py::EpisodeRepository.create_episode_if_not_exists`，仅当 `url` 存在且 `provider_episode_id` 变化时同步更新 `providerEpisodeId` 与 `title`，其余场景维持 `update_existing_title=False` 保护。
7. **弹幕源 `.so` 原子替换防 SIGBUS + 无 Docker socket 防护**：
   - 在 `src/services/file_storage_service.py::FileStorageService.resource_copy2` 统一改为“同目录临时文件 + `os.replace`”，异常时清理 `.tmp` 文件，从根因保护全部资源复制调用点（取代已删除的 `src/utils/scraper_version_manager.py`）。
   - 在 `src/workflows/scraper_resources/auto_update.py` 保留 `is_docker_socket_available() and is_running_in_docker()` 判断，避免无 Docker socket 时在预校分支反复打警告；并在 `_perform_update` 创建临时目录前清理遗留的 `auto_update*` 目录。
8. **CI 工作流**：保留 `.github/workflows/Sync Fork.yml`；合并 `.github/workflows/docker-image.yml`（保留上游 `ubuntu-24.04-arm` 原生 ARM runner，同时保留 fork 的 `main` 分支触发 `image_tag=main`、默认 `BUILD_ARM="false"` 仅构 AMD64 及单架构 `EXTRA_TAGS`）。

### C. 按 v2.9.5 分层架构重构的 Fork 模块（3 项）
9. **无流控开关 `DISABLE_RATE_LIMITER`**（`src/rate_limiter_disabled.py` + `src/core/app_lifecycle.py`）：
   - 构造签名改为 `(database_service, scraper_manager)`，全部读写走 `database_service.rate_limit` Repository；
   - 适配 v2.9.5“check 即占额”契约：在 `check()`（跳过状态探测哨兵）与 `check_fallback()` 中同步累加计数并按 `global_period_seconds` 清零；
   - `app_lifecycle.py` 仅在非无流控模式延迟导入闭源 `src.rate_limiter`。
10. **弹幕保鲜**（`src/fork_freshness.py` + `src/internal_tasks/fork_danmaku_freshness.py` + `src/workflows/danmaku/predownload_flow.py`）：
    - 播放钩子迁至 `predownload_next_episode_flow` 入口 `try:` 内、`preDownloadNextEpisodeEnabled` 判断之前；
    - 全量切换 `config_manager` → `config_service`，并同步更新 `refresh_episode_task(..., config_service=deps.config_service)` 参数名。
11. **Jellyfin 互动补弹幕 + 按季探测 + `ItemDeleted` 兼容**：
    - `src/schemas/webhook.py` 新增 `WebhookIngestEvent`、`WebhookSeasonProbeEvent`；
    - `src/webhook/_jellyfin_fork.py` 剥离全部 DB/任务/配置依赖，退化为纯无状态解析 mixin（仅写入 `self.events`）；
    - `src/webhook/jellyfin.py` 保留 `ItemDeleted` / `ItemRemoved` 双兼容；
    - 原 `src/webhook/_season_probe.py` 删除，按季探测编排迁至 `src/workflows/webhook_season_probe.py`，改用 `src.workflows.search.engine.search_all` 与 `src.utils.parsing.filename_parser.normalize_title`，并在 `src/workflows/webhook_receive.py` 统一分派四类事件。

---

## 3. 踩坑记录（避免后续重复踩坑）

1. **`ScraperManager.search_all` 已移除**：v2.9.5 中全网搜索函数从 `ScraperManager` 迁出到 `src/workflows/search/engine.py::search_all(scraper_manager, keywords, ..., metadata_manager=...)`。整剧按季探测必须调用编排层该函数。
2. **`refresh_episode_task` 参数名已变更为 `config_service`**：v2.8.9 为 `config_manager`，v2.9.5（`src/tasks/refresh.py`）改为 `config_service=None`。若沿用旧关键字参数会在运行时抛出 `TypeError`。
3. **`RateLimiter.check()` 承担了计数职责**：v2.9.5 删除了各业务流中的 `rate_limiter.increment()` / `increment_fallback()` 调用。无流控替身若只在 `increment()` 记数而不于 `check()` / `check_fallback()` 记数，会导致状态页与重置周期永远停在 0。
4. **`save_danmaku_for_episode` 有两处跳过判重分支**：除了常规刷新的 L216，还有 `import_if_increased` 分支（L173）。两处均需校验磁盘文件真实存在才能覆盖丢失自愈。
5. **macOS 与 SQLite 本地测试差异**：
   - SQLite 中 `BigInteger` 主键不会自动递增，测试中需用 `@compiles(BigInteger, "sqlite")` 映射为 `INTEGER`；
   - macOS `/var` 到 `/private/var` 软链接会导致 `Path.resolve()` 与未 resolve 的 `tmp_path` 不一致，测试夹具必须对 `tmp_path` 做 `.resolve()`；
   - 闭源 `.so`（`rate_limiter.so`、`security_core.so`）仅在 Docker 镜像构建时下载，本地测试需在 `conftest.py` 为其注入替身。
6. **`asyncmy 0.3.0` 默认禁用明文公钥获取导致 MySQL 8.4 报 `OperationalError(2061)`**：
   - `asyncmy 0.3.0`（2026-12-09 发布）将 `allow_public_key_retrieval` 默认值改为 `False`，在内网非 TLS 连接默认启用 `caching_sha2_password` 的 MySQL 8.0+/8.4 时会直接报错退出。
   - **重要差异**：`asyncmy 0.3.0` 顶层模块**未定义 `asyncmy.__version__`**，版本位于 `asyncmy.version.__version__` / `__VERSION__`；同时 `asyncmy 0.2.x` 与 Windows 后备驱动 `aiomysql` 不支持 `allow_public_key_retrieval` 关键字参数。
   - 修复位于 `src/db/database.py::_get_connect_args()`：仅在 `mysql+asyncmy`（非 Windows）下优先通过 `inspect.signature` 探测（Cython 签名缺失或为 `**kwargs`/空签名时回退到 `asyncmy.version.__version__ >= (0, 3, 0)`）后按需注入 `"allow_public_key_retrieval": True`。
   - 全仓所有 `create_async_engine` 入口（`_create_db_if_not_exists`、`create_db_engine_and_session`、`src/reset_mfa.py`、`src/reset_password.py`、`src/sql.py`、`src/jobs/database_maintenance.py`）均必须透传 `connect_args=_get_connect_args()`，防止首次建库/维护/运维脚本阶段漏传而继续触发 2061。

---

## 4. 上线部署必读注意事项

> **⚠️ 升级 `v2.9.5` 上线后必须执行以下操作：**
>
> 由于 `v2.9.x` 启用了严格二进制弹幕源校验及新版清单格式（`scraper_manifest.json`），升级镜像启动后**必须进入 Web UI 删除旧的弹幕源和持久化备份源，然后重新拉取 `v3.0.3` 弹幕源资源包**，避免旧版 `.so` / 校验清单残留导致弹幕源拒绝加载。
