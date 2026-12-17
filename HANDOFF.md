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
9. **无流控开关 `DISABLE_RATE_LIMITER` 已废弃并自动回退原生流控**（`src/core/app_lifecycle.py`，原 `src/rate_limiter_disabled.py` 已移除）：
   - 上游 `v2.9.5` + `v3.0.3` 闭源弹幕源将 `BaseScraper.get_comments` 统一委托给 `get_rate_limiter().download_comments(...)`，并在各 `.so` 的 `fetch_comments` 入口调用闭源 `security_core.so::require_download_permission(self, episode_id)` 与原生 `rate_limiter.so` 协同鉴权；
   - 第三方/替代 `RateLimiter` 无法通过 `security_core.so` 的下载许可校验，且绝不逆向或绕过闭源校验模块；
   - 现于 `app_lifecycle.py::_create_rate_limiter()` 检测到 `DISABLE_RATE_LIMITER=true` 时输出明确中文 `WARNING` 并自动回退至原生 `src.rate_limiter.RateLimiter`（原生限额 200 次/小时）。
10. **弹幕保鲜**（`src/fork_freshness.py` + `src/internal_tasks/fork_danmaku_freshness.py` + `src/core/app_lifecycle.py`）：
    - 播放钩子通过 `src/fork_freshness.py::install_freshness_on_play_hook(app)` 在 `src/core/app_lifecycle.py::run_startup(app)` 中动态、幂等地包装已注册的 dandanplay 弹幕拉取 `APIRoute`（返回非空弹幕时触发 `on_play`，不依赖 `preDownloadNextEpisodeEnabled`）；`src/workflows/danmaku/predownload_flow.py` 与 `src/api/dandan/comments.py` 均 100% 保持上游 `v2.9.5` 原版（避免触发原生 `rate_limiter.so` 完整性校验失败）；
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
7. **`DISABLE_RATE_LIMITER` 与 `v2.9.5` + `v3.0.3` 闭源弹幕源不兼容（已废弃并自动回退原生 `rate_limiter.so`）**：
   - 线上加载 18 个 `v3.0.3` `.so` 后开启 `DISABLE_RATE_LIMITER=true` 触发 `AttributeError: 'RateLimiter' object has no attribute 'download_comments'`；进一步排查确认 `BaseScraper.get_comments` 强制经由 `get_rate_limiter().download_comments(...)` 转发，而所有 `v3.0.3` `.so` 的 `fetch_comments` 均通过闭源 `security_core.so::require_download_permission(self, episode_id)` 核验原生 `rate_limiter.so` 授权。
   - **处置**：移除 `src/rate_limiter_disabled.py`，在 `src/core/app_lifecycle.py::_create_rate_limiter()` 检测到 `DISABLE_RATE_LIMITER` 开启时记录中文 `WARNING` 并自动回退至原生 `src.rate_limiter.RateLimiter`（200 次/小时）。部署配置请移除 `DISABLE_RATE_LIMITER`。
8. **⚠️ 严禁修改受上游 `rate_limiter.so` 完整性哈希保护的文件（已证实含 `src/workflows/danmaku/predownload_flow.py` 与 `src/api/dandan/comments.py`）**：
   - 原生 `rate_limiter.so` 启动时会校验 9 个核心流控相关文件的完整性哈希，任一文件不匹配都会导致全部弹幕下载任务被暂停（`已暂停：全局流控限制或校验异常`，即使配额未满）。线上两轮实测已确认以下文件属于受保护名单，**绝对禁止修改**：
     - `src/workflows/danmaku/predownload_flow.py`（PR #29 触碰导致校验失败）
     - `src/api/dandan/comments.py`（PR #31 触碰导致校验失败）
     - 其他直接调用 `rate_limiter.check` / `check_fallback` 的核心 workflow 与未验证入口（如 `src/main.py`）亦应避免修改。
   - 线上两轮实测同时已证实 `src/core/app_lifecycle.py`、`src/workflows/scraper_resources/auto_update.py`、`src/jobs/incremental_refresh.py`、`src/core/cache.py`、`src/db/repositories/episode.py`、`src/workflows/danmaku_import.py`、`src/services/file_storage_service.py`、`src/webhook/*` 不在完整性保护名单内。
   - **修复与铁律**：`src/workflows/danmaku/predownload_flow.py` 与 `src/api/dandan/comments.py` 均已字节级还原至上游 `v2.9.5` 原版（`git diff upstream/main` 均为 0 字节）；`fork_freshness.on_play` 改为由 `src/fork_freshness.py::install_freshness_on_play_hook(app)` 在已证实安全的 `src/core/app_lifecycle.py::run_startup(app)` 中零入侵动态包装 `APIRoute`（更新 `route.endpoint`、`route.dependant.call` 并经 `request_response(route.get_route_handler())` 重建 `route.app`）。后续如需扩展受保护路由或流程，必须采用此类启动期外挂包装模式，严禁直接修改受保护上游文件。
9. **弹幕源自动更新在官方仓库仅提供 `package.json` 时校验全军覆没与 ABI 命名漏复制**：
   - 官方资源仓库 `l429609201/Misaka-Scraper-Resources` 仅提供 `package.json`（源字典键名 `resources`，版本门槛键名可能为 `min_fetchable_version`），没有 `scraper_manifest.json`（键名 `sources`）。
   - 上游 `auto_update.py` 将原始 `package.json` 直接传入 `ScraperVersionManager.verify_sources()` 和 `VersionComparator.should_update()`，且复制文件用 `file.stem == source_name`（对 `mgtv.cpython-312-x86_64-linux-gnu.so` 不匹配），导致全部源报 `缺少权威版本文件` 并每半小时死循环下载。
   - **修复**：在 `ScraperVersionManager.normalize_manifest()` 统一归一化 `resources` / `sources` 与 `min_fetchable_version` / `min_server_version`（绝不弱化列表/版本/最低服务端版本/平台哈希/ELF-PE 架构/SHA-256 校验）；`verify_sources`、`finalize_verified_manifest`、`VersionComparator._collect_hashes` 与 `auto_update` 统一复用归一化结果，使用 `file.name.split('.')[0]` 匹配 ABI 命名 `.so`（同步修复 `load_preparation.py` 备份恢复），并保证运行目录与备份目录均写出不含 `resources` 的权威 `scraper_manifest.json`。
   - **无 Docker socket + 已加载旧版 `.so` 行为说明**：Linux/CPython 无法安全卸载或进程内热重载已 `dlopen` 的 C 扩展 `.so`；自动更新经 `FileStorageService.resource_copy2`（同目录临时文件 + `os.replace`）原子落盘到运行目录与备份目录（不截断旧 inode、无 SIGBUS 风险）后，刻意跳过热加载并提示手动重启容器生效。同时修复了无 Docker socket 时备份目录已是目标版本仍循环重下载、以及全量模式未清理 `.tmp_update` 的问题。
10. **定时增量追更阶段 A 调用 `SubscriptionScanJob` 残留旧 `session` 参数导致 `TypeError`**：
   - `v2.9.x` 将 `SubscriptionScanJob._scan_due_targets` 和 `_import_waiting_items` 签名重构为 `(self, progress_callback)`（内部自用 `get_database_service()`），但 `src/jobs/incremental_refresh.py` 仍传 `(session, _scan_cb)`，导致每 3 小时必崩。
   - 已修复两处调用签名，并对 `src/jobs/` 全部 14 个作业文件做了全量 AST 与签名审计，确认无其他同类错位。
11. **Web UI `/api/ui/task-status/live` SSE 漏传 `Authorization` 头与 401 死循环重连**：
    - `src/api/ui/task_status.py` 依赖 `get_current_user`，但 `web/src/hooks/useTaskStatusSSE.js` 漏传 `Authorization: Bearer <danmu_token>`，且 `onerror` 返回 `undefined` 导致 `@microsoft/fetch-event-source` 每秒死循环重连刷 401。
    - 已补齐 `Cookies.get('danmu_token')` 判空（未登录不建连）、`Authorization: Bearer` 头、`onopen` 校验 401/403 与 `text/event-stream` 并在 `onerror` 对致命认证错误/无 token 抛出终止重连。前端由 `Dockerfile` Stage 1 (`node:20-alpine` + `npm ci && npm run build`) 构建打包，仓库不提交 `web/dist`。
12. **外部日历写 L2 数据库缓存报 `Object of type Decimal is not JSON serializable`**：
    - `ExternalCalendarItem.rating` 为 `DECIMAL(3, 1)`，SQLAlchemy 读取默认返回 `decimal.Decimal`；`ExternalCalendarQueryRepository._row_to_item` / `ExternalCalendarRepository.list_calendar_items` 直接原样透出 `Decimal`，且 `DatabaseBackend.set` / `CacheRepository.set_json` / `set_json_many` 直接调用裸 `json.dumps`，导致 `hybrid` 模式下后台写 L2 数据库缓存（`weekly_all` / `external_calendar`）持续失败。
    - **修复**：一方面在 `ExternalCalendarQueryRepository._row_to_item` 与 `ExternalCalendarRepository.list_calendar_items` 将 `rating` 转为原生 `float`（与 `Mapped[Optional[float]]` 及 L3 外部 API 返回类型保持一致）；另一方面在 `src/core/cache.py` 新增统一的 `cache_json_default` / `dumps_cache_json`（按精度规则将整数刻度 `Decimal` 转 `int`、小数刻度转 `float`、非有限值转 `None`，并兼容 `datetime`/`date`/`time`/`timedelta`/`UUID`/`Enum`/`Path`/`set`，未知类型仍抛 `TypeError`），全面接入 `DatabaseBackend.set`、`CacheRepository.set_json` / `set_json_many` 与 `convert_to_serializable`。

---

## 4. 上线部署必读注意事项

> **⚠️ 升级 `v2.9.5` 上线后必须执行以下操作：**
>
> 由于 `v2.9.x` 启用了严格二进制弹幕源校验及新版清单格式（`scraper_manifest.json`），升级镜像启动后**必须进入 Web UI 删除旧的弹幕源和持久化备份源，然后重新拉取 `v3.0.3` 弹幕源资源包**，避免旧版 `.so` / 校验清单残留导致弹幕源拒绝加载。
