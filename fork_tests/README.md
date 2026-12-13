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
  - 无流控开关 `DISABLE_RATE_LIMITER`（`src/rate_limiter_disabled.py`）基于 `DatabaseService.rate_limit` Repository 的计数、哨兵豁免与周期重置契约。
- `test_freshness.py`：弹幕保鲜（`src/fork_freshness.py`）、播放钩子（`src/workflows/danmaku/predownload_flow.py`）、内置轮询自动发现（`src/internal_tasks/fork_danmaku_freshness.py`）、`refresh_episode_task(..., config_service=...)` 签名一致，以及分集 URL 变更联动更新 `providerEpisodeId` 和标题（`src/db/repositories/episode.py`）。

## 运行方式

本地（需 Python 3.12+ 虚拟环境，包含应用依赖与 `pytest`、`pytest-asyncio`、`aiosqlite`）：

```bash
pytest -v fork_tests
```

在缺少闭源 `.so`（`rate_limiter.so`、`security_core.so`）的本地源码环境中，`fork_tests/conftest.py` 会自动注入 `rate_limiter_disabled` 与轻量安全替身，并在内存/临时目录下完成隔离测试。
