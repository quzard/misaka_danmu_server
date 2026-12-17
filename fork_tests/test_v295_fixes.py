"""v2.9.5 线上实测 4 个上游 Bug 回归单元测试。

覆盖：
1. 弹幕源自动更新 manifest 归一化与严格校验（package.json resources 兼容、ABI 命名 .so 部署、运行/备份目录一致、无 Docker socket 防循环）
2. 定时增量追更阶段 A 调用 SubscriptionScanJob 签名对齐
3. Web UI /api/ui/task-status/live SSE 认证与前端 Authorization 头 / 401 熔断防护
4. 外部日历 rating Decimal 转 float 及 CacheService / DatabaseBackend / CacheRepository 的 Decimal JSON 序列化
"""
import asyncio
import hashlib
import inspect
import json
import struct
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.api.auth import get_current_user
from src.api.dependencies import get_task_manager
from src.api.ui.task_status import router as task_status_router
from src.core.cache import MemoryBackend, cache_json_default, dumps_cache_json
from src.db.cache.backend import DatabaseBackend
from src.db.orm_models import Config, ExternalCalendarItem
from src.jobs.incremental_refresh import IncrementalRefreshJob
from src.jobs.subscription_scan import SubscriptionScanJob
from src.schemas.auth import User
from src.services.cache_service import CacheService
from src.utils.dandan.serialization import convert_to_serializable
from src.utils.diagnostics.task_exceptions import TaskSuccess
from src.workflows.scraper_resources import auto_update, resources as scraper_resources
from src.workflows.scraper_resources.load_preparation import ScraperLoadPreparation
from src.workflows.scraper_resources.version_comparator import VersionComparator
from src.workflows.scraper_resources.version_manager import ScraperVersionManager


def _make_elf_binary(machine: int, payload: bytes) -> bytes:
    """构造带合法 ELF 头（e_machine 偏移 0x12）的最小二进制测试字节。"""
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2  # 64-bit
    header[5] = 1  # little-endian
    struct.pack_into("<H", header, 0x12, machine)
    return bytes(header) + payload


# ==================== Bug 1: 弹幕源自动更新 manifest 归一化与校验 ====================


def test_normalize_and_verify_package_json_strict(db_env, tmp_path, monkeypatch):
    """package.json（resources 键）能正确归一化并通过校验，同时保留全部严格拒绝条件。"""
    monkeypatch.setattr(ScraperVersionManager, "get_platform_key", staticmethod(lambda: "linux-x86"))

    work_dir = tmp_path.resolve() / "stage"
    work_dir.mkdir(parents=True)

    bili_bytes = _make_elf_binary(0x3E, b"bilibili-v303")
    mgtv_bytes = _make_elf_binary(0x3E, b"mgtv-v303")
    wrong_arch_bytes = _make_elf_binary(0xB7, b"arm64-on-x86")
    tampered_bytes = _make_elf_binary(0x3E, b"tampered-content")
    future_bytes = _make_elf_binary(0x3E, b"future-min-ver")
    unlisted_bytes = _make_elf_binary(0x3E, b"unlisted-so")

    (work_dir / "bilibili.so").write_bytes(bili_bytes)
    (work_dir / "mgtv.cpython-312-x86_64-linux-gnu.so").write_bytes(mgtv_bytes)
    (work_dir / "wrongarch.so").write_bytes(wrong_arch_bytes)
    (work_dir / "tampered.so").write_bytes(tampered_bytes)
    (work_dir / "futurever.so").write_bytes(future_bytes)
    (work_dir / "unlisted.so").write_bytes(unlisted_bytes)

    package_json = {
        "version": "3.0.3",
        "min_fetchable_version": "2.9.0",
        "resources": {
            "bilibili": {
                "version": "3.0.3",
                "files": {"linux-x86": "linux-x86/bilibili.so"},
                "hashes": {"linux-x86": hashlib.sha256(bili_bytes).hexdigest()},
            },
            "mgtv": {
                "version": "3.0.3",
                "min_server_version": "2.9.0",
                "files": {"linux-x86": "linux-x86/mgtv.cpython-312-x86_64-linux-gnu.so"},
                "hashes": {"linux-x86": hashlib.sha256(mgtv_bytes).hexdigest()},
            },
            "wrongarch": {
                "version": "3.0.3",
                "hashes": {"linux-x86": hashlib.sha256(wrong_arch_bytes).hexdigest()},
            },
            "tampered": {
                "version": "3.0.3",
                "hashes": {"linux-x86": "0" * 64},
            },
            "futurever": {
                "version": "3.0.3",
                "min_server_version": "99.0.0",
                "hashes": {"linux-x86": hashlib.sha256(future_bytes).hexdigest()},
            },
        },
    }

    verified_manifest, rejected = ScraperVersionManager.finalize_verified_manifest(package_json, work_dir)
    assert verified_manifest is not None
    assert "resources" not in verified_manifest
    assert verified_manifest["version"] == "3.0.3"
    assert verified_manifest["min_server_version"] == "2.9.0"
    assert verified_manifest["platform"] == "linux-x86"
    assert set(verified_manifest["sources"].keys()) == {"bilibili", "mgtv"}
    assert verified_manifest["sources"]["bilibili"]["filename"] == "bilibili.so"
    assert verified_manifest["sources"]["mgtv"]["filename"] == "mgtv.cpython-312-x86_64-linux-gnu.so"
    assert verified_manifest["sources"]["mgtv"]["arch"] == "x86_64"
    assert "min_server_version" not in verified_manifest["sources"]["bilibili"]

    # 严格校验项不可被弱化
    assert "架构不符" in rejected["wrongarch"]
    assert "哈希不符" in rejected["tampered"]
    assert "要求服务器版本" in rejected["futurever"]
    assert "不在版本文件列表" in rejected["unlisted"]

    # 既无 sources 又无 resources 的非法字典仍报“缺少权威版本文件”
    valid_invalid, rejected_invalid = ScraperVersionManager.verify_sources(work_dir, {"version": "3.0.3"})
    assert valid_invalid == {}
    assert all(reason == "缺少权威版本文件" for reason in rejected_invalid.values())


def test_version_comparator_supports_package_json_hash_diff(db_env, tmp_path, monkeypatch):
    """同版本号下，远程仅提供 package.json（resources 键）时仍能检测逐源哈希差异。"""
    monkeypatch.setattr(ScraperVersionManager, "get_platform_key", staticmethod(lambda: "linux-x86"))

    scrapers_dir = tmp_path.resolve() / "scrapers"
    scrapers_dir.mkdir(parents=True)
    local_manifest = {
        "version": "3.0.3",
        "platform": "linux-x86",
        "branch": "main",
        "updated_at": "2026-12-01T00:00:00",
        "sources": {
            "bilibili": {"version": "3.0.3", "hashes": {"linux-x86": "aaa"}},
        },
    }
    ScraperVersionManager.save_manifest(local_manifest, scrapers_dir)

    same_pkg = {
        "version": "3.0.3",
        "resources": {"bilibili": {"version": "3.0.3", "hashes": {"linux-x86": "aaa"}}},
    }
    changed_pkg = {
        "version": "3.0.3",
        "resources": {"bilibili": {"version": "3.0.3", "hashes": {"linux-x86": "bbb"}}},
    }

    assert VersionComparator.should_update(scrapers_dir, "3.0.3", remote_manifest=same_pkg)[0] is False
    should_upd, reason = VersionComparator.should_update(scrapers_dir, "3.0.3", remote_manifest=changed_pkg)
    assert should_upd is True
    assert "bilibili" in reason


@pytest.mark.asyncio
async def test_auto_update_file_by_file_with_package_json_and_no_docker_socket(db_env, tmp_path, monkeypatch):
    """自动更新在仅有 package.json 且已有旧版 .so、无 Docker socket 时完成校验、落盘双目录且不循环下载。"""
    monkeypatch.setattr(ScraperVersionManager, "get_platform_key", staticmethod(lambda: "linux-x86"))

    root = tmp_path.resolve()
    scrapers_dir = root / "scrapers"
    backup_dir = root / "scrapers_backup"
    temp_base = root / "temp_dl"
    scrapers_dir.mkdir(parents=True)
    backup_dir.mkdir(parents=True)

    bili_bytes = _make_elf_binary(0x3E, b"bilibili-new-303")
    mgtv_bytes = _make_elf_binary(0x3E, b"mgtv-new-303")
    bili_hash = hashlib.sha256(bili_bytes).hexdigest()
    mgtv_hash = hashlib.sha256(mgtv_bytes).hexdigest()

    # 预先放入旧版 .so（含不同 ABI 命名）以验证清理与原子替换
    (scrapers_dir / "bilibili.so").write_bytes(_make_elf_binary(0x3E, b"bilibili-old-302"))
    (scrapers_dir / "mgtv.cpython-311-x86_64-linux-gnu.so").write_bytes(_make_elf_binary(0x3E, b"mgtv-old-302"))
    (scrapers_dir / "package.json").write_text("{}", encoding="utf-8")

    remote_pkg = {
        "version": "3.0.3",
        "min_fetchable_version": "2.9.0",
        "resources": {
            "bilibili": {
                "version": "3.0.3",
                "files": {"linux-x86": "linux-x86/bilibili.so"},
                "hashes": {"linux-x86": bili_hash},
            },
            "mgtv": {
                "version": "3.0.3",
                "files": {"linux-x86": "linux-x86/mgtv.cpython-312-x86_64-linux-gnu.so"},
                "hashes": {"linux-x86": mgtv_hash},
            },
        },
    }

    payload_map = {
        "bilibili": ("bilibili.so", bili_bytes, bili_hash),
        "mgtv": ("mgtv.cpython-312-x86_64-linux-gnu.so", mgtv_bytes, mgtv_hash),
    }

    async def fake_download_single(
        client, scraper_name, scraper_info, platform_key, base_url, scrapers_dir, versions_data, hashes_data
    ):
        fname, data, h = payload_map[scraper_name]
        (scrapers_dir / fname).write_bytes(data)
        versions_data[scraper_name] = scraper_info["version"]
        hashes_data[scraper_name] = h
        return "downloaded"

    reload_calls = []

    class _FakeScraperManager:
        scrapers = {"bilibili": object(), "mgtv": object()}

        async def load_and_sync_scrapers(self):
            reload_calls.append(True)

    monkeypatch.setattr(auto_update, "get_scraper_manager", lambda: _FakeScraperManager())
    monkeypatch.setattr(auto_update, "_get_scrapers_dir", lambda: scrapers_dir)
    monkeypatch.setattr(auto_update, "_get_backup_dir_path", lambda: backup_dir)
    monkeypatch.setattr(auto_update, "_get_temp_download_base_dir", lambda: temp_base)
    monkeypatch.setattr(auto_update, "get_platform_key", lambda: "linux-x86")
    monkeypatch.setattr(auto_update, "get_platform_info", lambda: {"platform": "linux", "arch": "x86_64"})
    monkeypatch.setattr(auto_update, "_download_single_scraper", fake_download_single)
    monkeypatch.setattr(auto_update, "is_docker_socket_available", lambda: False)
    monkeypatch.setattr(auto_update, "is_running_in_docker", lambda: True)
    monkeypatch.setattr(scraper_resources, "_get_scrapers_dir", lambda: scrapers_dir)
    monkeypatch.setattr(scraper_resources, "BACKUP_DIR", backup_dir)

    await auto_update._perform_update(
        app=None,
        manifest_data=remote_pkg,
        base_url="https://raw.githubusercontent.com/l429609201/Misaka-Scraper-Resources/main",
        headers={},
        proxy_to_use=None,
        local_version="3.0.2",
        remote_version="3.0.3",
        repo_info=None,
    )

    # 已有已加载 .so 且无 Docker socket 时禁止进程内热加载
    assert reload_calls == []

    # 运行目录与备份目录均写入权威 scraper_manifest.json 且内容一致
    run_manifest = ScraperVersionManager.load_manifest(scrapers_dir)
    bak_manifest = ScraperVersionManager.load_manifest(backup_dir)
    assert ScraperVersionManager.validate_manifest(run_manifest)
    assert ScraperVersionManager.validate_manifest(bak_manifest)
    assert "resources" not in run_manifest
    assert "resources" not in bak_manifest
    assert run_manifest["version"] == bak_manifest["version"] == "3.0.3"
    assert run_manifest["min_server_version"] == bak_manifest["min_server_version"] == "2.9.0"
    assert set(run_manifest["sources"].keys()) == set(bak_manifest["sources"].keys()) == {"bilibili", "mgtv"}

    # 旧 ABI 文件已清理，新 ABI 文件与普通文件均已部署并可校验通过
    assert not (scrapers_dir / "mgtv.cpython-311-x86_64-linux-gnu.so").exists()
    assert not (scrapers_dir / "package.json").exists()
    assert (scrapers_dir / "mgtv.cpython-312-x86_64-linux-gnu.so").read_bytes() == mgtv_bytes
    assert (backup_dir / "mgtv.cpython-312-x86_64-linux-gnu.so").read_bytes() == mgtv_bytes

    # 运行目录和备份目录的二进制均能独立通过 verify_sources
    run_valid, run_rej = ScraperVersionManager.verify_sources(scrapers_dir, run_manifest)
    bak_valid, bak_rej = ScraperVersionManager.verify_sources(backup_dir, bak_manifest)
    assert set(run_valid) == {"bilibili", "mgtv"} and not run_rej
    assert set(bak_valid) == {"bilibili", "mgtv"} and not bak_rej

    # 下一轮轮询应判定无需更新，杜绝死循环下载
    should_upd, _ = VersionComparator.should_update(scrapers_dir, "3.0.3", remote_manifest=remote_pkg)
    assert should_upd is False

    # 验证 ScraperLoadPreparation._perform_backup_restore 同样能正确恢复 ABI 命名的 .so
    restore_target = root / "restored_scrapers"
    restore_target.mkdir()
    ScraperLoadPreparation()._perform_backup_restore(backup_dir, restore_target, "test")
    assert (restore_target / "mgtv.cpython-312-x86_64-linux-gnu.so").read_bytes() == mgtv_bytes
    assert (restore_target / "bilibili.so").read_bytes() == bili_bytes


@pytest.mark.asyncio
async def test_auto_update_skips_redownload_when_backup_ready_without_docker_socket(db_env, tmp_path, monkeypatch):
    """无 Docker socket 且备份目录已是目标版本（哈希一致）时，跳过重复下载也不调用重启。"""
    async with db_env.sf() as s:
        s.add(Config(configKey="scraper_resource_repo", configValue="https://github.com/example/repo"))
        await s.commit()

    monkeypatch.setattr(ScraperVersionManager, "get_platform_key", staticmethod(lambda: "linux-x86"))
    backup_dir = tmp_path.resolve() / "backup"
    backup_dir.mkdir()
    bili_bytes = _make_elf_binary(0x3E, b"bili-303")
    bili_hash = hashlib.sha256(bili_bytes).hexdigest()
    (backup_dir / "bilibili.so").write_bytes(bili_bytes)
    ScraperVersionManager.save_manifest(
        {
            "version": "3.0.3",
            "platform": "linux-x86",
            "branch": "main",
            "updated_at": "2026-12-17T00:00:00",
            "sources": {"bilibili": {"version": "3.0.3", "hashes": {"linux-x86": bili_hash}}},
        },
        backup_dir,
    )

    remote_pkg = {
        "version": "3.0.3",
        "resources": {"bilibili": {"version": "3.0.3", "hashes": {"linux-x86": bili_hash}}},
    }

    restart_called = []
    perform_called = []

    async def fake_restart(*_a, **_kw):
        restart_called.append(True)

    async def fake_perform(*_a, **_kw):
        perform_called.append(True)

    async def _ret(val):
        return val

    monkeypatch.setattr(auto_update, "get_scraper_manager", lambda: object())
    monkeypatch.setattr(auto_update, "_get_local_version", lambda: _ret("3.0.2"))
    monkeypatch.setattr(auto_update, "_get_proxy_config", lambda *_a: _ret(None))
    monkeypatch.setattr(auto_update, "_get_repo_headers", lambda *_a: _ret(({}, None, None)))
    monkeypatch.setattr(auto_update, "_build_base_url", lambda *_a: "https://example.com")
    monkeypatch.setattr(auto_update, "_fetch_remote_manifest", lambda *_a: _ret(remote_pkg))
    monkeypatch.setattr(auto_update, "_get_backup_dir_path", lambda: backup_dir)
    monkeypatch.setattr(auto_update, "_get_scrapers_dir", lambda: tmp_path.resolve() / "scrapers")
    monkeypatch.setattr(auto_update, "is_docker_socket_available", lambda: False)
    monkeypatch.setattr(auto_update, "is_running_in_docker", lambda: True)
    monkeypatch.setattr(auto_update, "_restart_to_apply_backup", fake_restart)
    monkeypatch.setattr(auto_update, "_perform_update", fake_perform)

    await auto_update.scraper_auto_update_handler(None)
    assert restart_called == []
    assert perform_called == []


# ==================== Bug 2: 定时增量追更阶段 A 签名修复 ====================


@pytest.mark.asyncio
async def test_incremental_refresh_stage_a_calls_subscription_scan_with_valid_signature(db_env, monkeypatch):
    """阶段 A 调用 SubscriptionScanJob._scan_due_targets/_import_waiting_items 不再报 TypeError。"""
    assert list(inspect.signature(SubscriptionScanJob._scan_due_targets).parameters) == ["self", "progress_callback"]
    assert list(inspect.signature(SubscriptionScanJob._import_waiting_items).parameters) == ["self", "progress_callback"]

    called = []
    orig_scan = SubscriptionScanJob._scan_due_targets
    orig_import = SubscriptionScanJob._import_waiting_items

    async def spy_scan(self, progress_callback):
        called.append(("scan", callable(progress_callback)))
        return await orig_scan(self, progress_callback)

    async def spy_import(self, progress_callback):
        called.append(("import", callable(progress_callback)))
        return await orig_import(self, progress_callback)

    monkeypatch.setattr(SubscriptionScanJob, "_scan_due_targets", spy_scan)
    monkeypatch.setattr(SubscriptionScanJob, "_import_waiting_items", spy_import)

    job = IncrementalRefreshJob(
        session_factory=db_env.sf,
        task_manager=SimpleNamespace(),
        scraper_manager=SimpleNamespace(),
        rate_limiter=SimpleNamespace(),
        metadata_manager=SimpleNamespace(),
        config_service=db_env.cfg,
    )
    progress_events = []

    async def progress_cb(pct, desc):
        progress_events.append((pct, desc))

    with pytest.raises(TaskSuccess) as exc_info:
        await job.run(session=None, progress_callback=progress_cb)

    assert called == [("scan", True), ("import", True)]
    assert "阶段A 扫描候选 0 个、导入 0 个" in str(exc_info.value)


# ==================== Bug 3: /api/ui/task-status/live 鉴权与前端 SSE 认证头 ====================


@pytest.mark.asyncio
async def test_task_status_live_auth_and_frontend_hook(db_env, monkeypatch):
    """验证后端 /task-status/live 受 get_current_user 保护，且前端 useTaskStatusSSE.js 带 Bearer 认证与 401 熔断。"""
    import src.api.ui.task_status as task_status_mod

    app = FastAPI()
    app.include_router(task_status_router, prefix="/api/ui")

    fake_tm = SimpleNamespace(
        get_queue_snapshot=lambda: {"running": [], "pendingCount": 0, "pausedCount": 0}
    )
    app.dependency_overrides[get_task_manager] = lambda: fake_tm

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. 无 Authorization 请求必须返回 401
        unauth_resp = await client.get("/api/ui/task-status/live")
        assert unauth_resp.status_code == 401

        # 2. 鉴权通过后返回 text/event-stream 与任务快照 JSON（首条推送后模拟客户端断开结束流）
        async def stop_after_first_tick(_delay):
            raise asyncio.CancelledError()

        monkeypatch.setattr(task_status_mod.asyncio, "sleep", stop_after_first_tick)
        app.dependency_overrides[get_current_user] = lambda: User(id=1, username="admin")
        resp = await client.get("/api/ui/task-status/live")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        data_line = next((l for l in resp.text.splitlines() if l.startswith("data: ")), None)
        assert data_line is not None
        payload = json.loads(data_line.removeprefix("data: "))
        assert payload == {"running": [], "pendingCount": 0, "pausedCount": 0}

    # 3. 核查前端 hook 源码：读取 danmu_token、未登录跳过、携带 Authorization 头、401/403 终止重连
    hook_path = Path(__file__).resolve().parent.parent / "web" / "src" / "hooks" / "useTaskStatusSSE.js"
    hook_src = hook_path.read_text(encoding="utf-8")
    assert "Cookies.get('danmu_token')" in hook_src
    assert "if (!token)" in hook_src
    assert "Authorization: `Bearer ${token}`" in hook_src
    assert "response.status === 401 || response.status === 403" in hook_src
    assert "if (err?.fatal || !Cookies.get('danmu_token'))" in hook_src


# ==================== Bug 4: 外部日历 Decimal 写入 L2 数据库缓存 ====================


class _SampleStatus(Enum):
    ACTIVE = "active"


@pytest.mark.asyncio
async def test_external_calendar_decimal_rating_and_cache_l2_serialization(db_env):
    """external_calendar_item.rating 读取为 float，且 DatabaseBackend/CacheService/CacheRepository 可安全序列化 Decimal。"""
    now = datetime(2026, 12, 17, 20, 0, 0)
    async with db_env.sf() as s:
        s.add_all([
            ExternalCalendarItem(
                provider="bangumi",
                externalId="bgm-1",
                animeTitle="测试番剧",
                animeType="tv_series",
                airWeekday=4,
                rating=Decimal("8.7"),
                fetchedAt=now,
                updatedAt=now,
            ),
            ExternalCalendarItem(
                provider="bangumi",
                externalId="bgm-2",
                animeTitle="无评分番剧",
                animeType="tv_series",
                airWeekday=5,
                rating=None,
                fetchedAt=now,
                updatedAt=now,
            ),
        ])
        await s.commit()

    # 1. ExternalCalendarQueryRepository.get_all_fresh 返回原生 float，不泄漏 Decimal
    async with db_env.db.transaction():
        grouped = await db_env.db.external_calendar.get_all_fresh(max_age_hours=None)
    items_by_id = {it["externalId"]: it for it in grouped["bangumi"]}
    assert isinstance(items_by_id["bgm-1"]["rating"], float)
    assert items_by_id["bgm-1"]["rating"] == pytest.approx(8.7)
    assert items_by_id["bgm-2"]["rating"] is None

    # 2. Hybrid CacheService 写 L2 数据库缓存（含原始 Decimal 及其他常见 DB 类型）不再报 TypeError
    memory_l1 = MemoryBackend()
    db_l2 = DatabaseBackend(db_env.sf)
    hybrid = CacheService(backend_type="hybrid", memory=memory_l1, database=db_l2)

    sample_uuid = uuid.uuid4()
    payload_with_decimals = {
        "bangumi": [
            {
                "externalId": "bgm-1",
                "rating": Decimal("8.7"),
                "wholeDecimal": Decimal("8.0"),
                "sumCount": Decimal("42"),
                "nanVal": Decimal("NaN"),
                "airDate": date(2026, 12, 17),
                "fetchedAt": now,
                "ttl": timedelta(hours=2),
                "traceId": sample_uuid,
                "status": _SampleStatus.ACTIVE,
                "tags": {"anime"},
            }
        ]
    }

    await hybrid.set("weekly_all", payload_with_decimals, ttl=7200, region="external_calendar")
    # 等待 hybrid 后台 L2 写入任务完成
    await asyncio.sleep(0.05)

    # 清空 L1 强制从 L2 回填读取，验证落库成功且类型符合预期
    await memory_l1.clear()
    restored = await hybrid.get("weekly_all", region="external_calendar")
    assert restored is not None
    rec = restored["bangumi"][0]
    assert isinstance(rec["rating"], float) and rec["rating"] == pytest.approx(8.7)
    assert isinstance(rec["wholeDecimal"], float) and rec["wholeDecimal"] == pytest.approx(8.0)
    assert isinstance(rec["sumCount"], int) and rec["sumCount"] == 42
    assert rec["nanVal"] is None
    assert rec["airDate"] == "2026-12-17"
    assert rec["fetchedAt"] == now.isoformat()
    assert rec["ttl"] == 7200.0
    assert rec["traceId"] == str(sample_uuid)
    assert rec["status"] == "active"
    assert rec["tags"] == ["anime"]

    # 3. CacheRepository.set_json / set_json_many 同样安全序列化 Decimal
    async with db_env.db.transaction():
        await db_env.db.cache.set_json("decimal_single", {"score": Decimal("9.5")}, 300)
        await db_env.db.cache.set_json_many({"decimal_batch:1": ({"score": Decimal("7.2")}, 300)})
    async with db_env.db.transaction():
        single = await db_env.db.cache.get_json("decimal_single")
        batch = await db_env.db.cache.get_json_by_prefix("decimal_batch:")
    assert single == {"score": 9.5}
    assert batch == {"decimal_batch:1": {"score": 7.2}}

    # 4. convert_to_serializable 也正确转换 Decimal，未知对象仍抛出 TypeError
    assert convert_to_serializable({"r": Decimal("6.5"), "n": Decimal("3")}) == {"r": 6.5, "n": 3}
    with pytest.raises(TypeError):
        cache_json_default(object())
    with pytest.raises(TypeError):
        dumps_cache_json({"bad": object()})
