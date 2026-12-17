# fork 扩展测试（v2.9.5）

本目录通过 `pytest` 验证 fork 在上游 `v2.9.5` 架构上的全部定制逻辑与回归用例，默认使用 SQLite + 临时目录，不依赖外部 MySQL，也不触碰仓库配置或正式数据库。

## 覆盖范围

- `test_webhooks.py`：Jellyfin Webhook 解析层（`src/webhook/jellyfin.py` + `src/webhook/_jellyfin_fork.py`）与编排层（`src/workflows/webhook_receive.py` + `src/workflows/webhook_season_probe.py`），涵盖 26 项触发/过滤/去重/409 续跑/`ItemDeleted`+`ItemRemoved` 兼容及入库保鲜事件登记。
- `test_robustness.py`：
  - 上游重关联流程（`src/workflows/reassociation_flow.py`）源顺序与保留源分集冲突路径；
  - 弹幕文件丢失刷新自愈（`src/workflows/danmaku_import.py::save_danmaku_for_episode`，含普通刷新与 `import_if_increased` 路径）；
  - 海报按内容 SHA-256 + WebP 去重（`src/workflows/image_download.py`）；
  - `FileStorageService.resource_copy2` 原子替换（防 SIGBUS）及异常临时文件清理；
  - 弹幕源自动更新无 Docker socket 跳过重启与遗留 `auto_update*` 目录清理；
  - `DISABLE_RATE_LIMITER` 废弃告警与原生 `src.rate_limiter.RateLimiter` 自动回退契约；
  - `asyncmy 0.3.0` 公钥获取兼容及 `connect_args` 透传。
- `test_v295_fixes.py`：v2.9.5 线上实测 4 个上游 Bug 回归用例：
  - 弹幕源自动更新对远程 `package.json`（`resources` 键）的归一化、严格校验（哈希/架构/最低版本）、ABI 命名 `.so` 部署与运行/备份目录清单一致；
  - `IncrementalRefreshJob` 阶段 A 调用 `SubscriptionScanJob` 签名对齐；
  - `/api/ui/task-status/live` 鉴权与前端 `useTaskStatusSSE.js` Bearer 头及 401 熔断；
  - 外部日历 `DECIMAL` 评分读取与 `CacheService` / `DatabaseBackend` / `CacheRepository` 的 `Decimal` 等数据库类型 JSON 序列化。
- `test_freshness.py`：弹幕保鲜（`src/fork_freshness.py`）、`install_freshness_on_play_hook(app)` 启动期零入侵挂载及真实 HTTP 端到端测试（验证 `/api/v2/comment/{episodeId}`、`/api/v1/comment/{episodeId}` 与 `dandan_router` 完整路径均触发 `on_play` 且保留鉴权/异常处理，同时确保 `predownload_flow.py` 与 `comments.py` 保持上游纯净）、内置轮询自动发现（`src/internal_tasks/fork_danmaku_freshness.py`）、`refresh_episode_task(..., config_service=...)` 签名一致，以及分集 URL 变更联动更新 `providerEpisodeId` 和标题（`src/db/repositories/episode.py`）。

## 运行方式

本地（需 Python 3.12+ 虚拟环境，包含应用依赖与 `pytest`、`pytest-asyncio`、`aiosqlite`）：

```bash
pytest -v fork_tests
```

在缺少闭源 `.so`（`rate_limiter.so`、`security_core.so`）的本地源码环境中，`fork_tests/conftest.py` 会自动注入轻量测试替身，并在内存/临时目录下完成隔离测试。
