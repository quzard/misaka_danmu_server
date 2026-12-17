"""数据一致性、原子文件替换、自动更新防护与无流控开关回归测试（v2.9.5）。"""
import io
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from src.core import app_lifecycle
from src.db import database
from src.db.orm_models import Anime, AnimeSource, Config, Episode
import src.rate_limiter as rate_limiter_mod
from src.schemas.control.reassociation import EpisodeResolution, ProviderResolution, ReassociationResolveRequest
from src.schemas.import_schemas import DanmakuEpisodeCreate
from src.services.file_storage_service import FileStorageService
from src.workflows import danmaku_import, image_download
from src.workflows.reassociation_flow import (
    reassociate_anime_sources_flow,
    reassociate_episodes_with_resolution_flow,
)
from src.workflows.scraper_resources import auto_update

NOW = datetime(2026, 9, 29)


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


async def _seed_reassociation(db_env, episodes):
    """目标作品 1: bilibili(10), tencent(30); 源作品 2: iqiyi(20), bilibili(11)。"""
    async with db_env.sf() as s:
        s.add_all([
            Anime(id=1, title="目标", season=1, createdAt=NOW),
            Anime(id=2, title="源", season=1, createdAt=NOW),
        ])
        await s.flush()
        s.add_all([
            AnimeSource(id=10, animeId=1, sourceOrder=1, providerName="bilibili", mediaId="b1", createdAt=NOW),
            AnimeSource(id=30, animeId=1, sourceOrder=2, providerName="tencent", mediaId="t1", createdAt=NOW),
            AnimeSource(id=20, animeId=2, sourceOrder=1, providerName="iqiyi", mediaId="i2", createdAt=NOW),
            AnimeSource(id=11, animeId=2, sourceOrder=2, providerName="bilibili", mediaId="b2", createdAt=NOW),
        ])
        await s.flush()
        for eid, sid, idx in episodes:
            aid = 1 if sid in (10, 30) else 2
            path = db_env.danmaku_dir / str(aid) / f"{eid}.xml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"<i><d p='1.0,1,25,16777215,0,0,0,1'>ep{eid}</d></i>", encoding="utf-8")
            s.add(
                Episode(
                    id=eid,
                    sourceId=sid,
                    title="e",
                    episodeIndex=idx,
                    commentCount=1,
                    danmakuFilePath=f"/app/config/danmaku/{aid}/{eid}.xml",
                )
            )
        await s.commit()


async def _reassociation_state(db_env):
    async with db_env.sf() as s:
        rows = (
            await s.execute(
                select(Episode.id, Episode.danmakuFilePath, Episode.episodeIndex, AnimeSource.animeId, AnimeSource.providerName)
                .join(AnimeSource, Episode.sourceId == AnimeSource.id)
            )
        ).all()
        animes = sorted(a for (a,) in (await s.execute(select(Anime.id))).all())
    refs = {r.danmakuFilePath.split("/danmaku/")[1] for r in rows}
    files = {str(p.relative_to(db_env.danmaku_dir)) for p in db_env.danmaku_dir.rglob("*.xml")}
    return animes, sorted(refs - files), sorted(files - refs), {r.id: (r.animeId, r.providerName, r.episodeIndex) for r in rows}


@pytest.mark.asyncio
async def test_reassociation_conflict_source_order(db_env):
    await _seed_reassociation(
        db_env,
        [(25000001010001, 10, 1), (25000001020001, 30, 1), (25000002010001, 20, 1), (25000002020002, 11, 2)],
    )
    req = ReassociationResolveRequest(
        targetAnimeId=1,
        resolutions=[ProviderResolution(providerName="bilibili", episodeResolutions=[])],
    )
    ok = await reassociate_episodes_with_resolution_flow(2, req)
    animes, missing, orphans, eps = await _reassociation_state(db_env)
    assert ok and animes == [1]
    assert not missing and not orphans
    assert all(anime_id == 1 for anime_id, _, _ in eps.values())


@pytest.mark.asyncio
async def test_reassociation_conflict_keep_source(db_env):
    await _seed_reassociation(
        db_env,
        [(25000001010001, 10, 1), (25000001020001, 30, 1), (25000002020001, 11, 1)],
    )
    req = ReassociationResolveRequest(
        targetAnimeId=1,
        resolutions=[
            ProviderResolution(
                providerName="bilibili",
                episodeResolutions=[EpisodeResolution(episodeIndex=1, keepSource=True)],
            )
        ],
    )
    ok = await reassociate_episodes_with_resolution_flow(2, req)
    animes, missing, orphans, eps = await _reassociation_state(db_env)
    assert ok and animes == [1]
    assert 25000002020001 in eps and 25000001010001 not in eps
    assert not missing and not orphans


@pytest.mark.asyncio
async def test_reassociation_normal_merge(db_env):
    await _seed_reassociation(
        db_env,
        [(25000001010001, 10, 1), (25000001020001, 30, 1), (25000002010001, 20, 1), (25000002020002, 11, 2)],
    )
    ok = await reassociate_anime_sources_flow(2, 1)
    animes, missing, orphans, _ = await _reassociation_state(db_env)
    assert ok and animes == [1]
    assert not missing and not orphans


@pytest.mark.asyncio
async def test_danmaku_missing_file_self_heals(db_env):
    async with db_env.sf() as s:
        s.add(Anime(id=40, title="T", season=1, createdAt=NOW))
        await s.flush()
        s.add(AnimeSource(id=51, animeId=40, sourceOrder=1, providerName="iqiyi", mediaId="i", createdAt=NOW))
        await s.flush()
        # 库里记着路径和 5 条，磁盘文件不存在
        s.add(
            Episode(
                id=25000040010001,
                sourceId=51,
                title="e",
                episodeIndex=1,
                providerEpisodeId="ep-iqiyi-1",
                commentCount=5,
                danmakuFilePath="/app/config/danmaku/40/25000040010001.xml",
            )
        )
        await s.commit()

    comments = [{"cid": i, "p": f"{i}.0,1,16777215,[iqiyi]", "m": f"c{i}"} for i in range(3)]
    added = await danmaku_import.save_danmaku_for_episode(25000040010001, comments, db_env.cfg)
    target_file = db_env.danmaku_dir / "40" / "25000040010001.xml"
    assert added == 3 and target_file.is_file()

    # 文件存在时条数未增加仍按原逻辑跳过
    skipped = await danmaku_import.save_danmaku_for_episode(25000040010001, comments[:2], db_env.cfg)
    assert skipped == 0

    # 删掉文件后走 import_if_increased=True 路径，同样触发丢失自愈
    target_file.unlink()
    rehealed = await danmaku_import.save_danmaku_for_episode(
        None,
        comments[:2],
        db_env.cfg,
        create_episode=DanmakuEpisodeCreate(
            anime_id=40,
            source_id=51,
            episode_index=1,
            title="e",
            provider_episode_id="ep-iqiyi-1",
        ),
        import_if_increased=True,
    )
    assert rehealed == 2 and target_file.is_file()


@pytest.mark.asyncio
async def test_image_download_content_addressed_dedup(db_env, monkeypatch):
    payload = {"a": _png_bytes((255, 0, 0)), "b": _png_bytes((0, 128, 255))}

    async def fake_fetch_image(image_url, **_kw):
        key = image_url.rsplit("/", 1)[-1]
        return payload[key], "image/png"

    monkeypatch.setattr(image_download, "fetch_image", fake_fetch_image)
    image_dir = db_env.config_dir / "image"
    before = set(image_dir.glob("*"))

    p1 = await image_download.download_image("http://img.test/a")
    p2 = await image_download.download_image("http://img.test/a")
    p3 = await image_download.download_image("http://img.test/b")
    created = set(image_dir.glob("*")) - before

    assert p1 and p1 == p2 and p1.endswith(".webp")
    assert p3 and p3 != p1 and p3.endswith(".webp")
    assert len(created) == 2


def test_resource_copy2_atomic_replace_new_inode(tmp_path, monkeypatch):
    src1 = tmp_path / "mod_v1.so"
    src2 = tmp_path / "mod_v2.so"
    dst = tmp_path / "scrapers" / "mod.so"
    src1.write_bytes(b"ELF-v1")
    src2.write_bytes(b"ELF-v2-longer")
    src2.chmod(0o755)

    FileStorageService.resource_copy2(src1, dst)
    ino1 = os.stat(dst).st_ino
    assert dst.read_bytes() == b"ELF-v1"

    # 覆盖已存在的目标文件：必须换新 inode（os.replace），不原地截断
    FileStorageService.resource_copy2(src2, dst)
    ino2 = os.stat(dst).st_ino
    assert ino2 != ino1
    assert dst.read_bytes() == b"ELF-v2-longer"
    assert list(dst.parent.glob("*.tmp")) == []

    # 复制异常时应清理临时文件并保留原文件
    def boom(src, tmp):
        Path(tmp).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", boom)
    with pytest.raises(OSError, match="disk full"):
        FileStorageService.resource_copy2(src1, dst)
    assert dst.read_bytes() == b"ELF-v2-longer"
    assert list(dst.parent.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_auto_update_no_docker_socket_and_stale_tmp_cleanup(db_env, tmp_path, monkeypatch):
    async with db_env.sf() as s:
        s.add(Config(configKey="scraper_resource_repo", configValue="https://github.com/example/repo"))
        await s.commit()

    restart_called = []

    async def fake_restart(*_a, **_kw):
        restart_called.append(True)

    monkeypatch.setattr(auto_update, "get_scraper_manager", lambda: object())
    monkeypatch.setattr(auto_update, "_get_local_version", lambda: _async_val("1.0.0"))
    monkeypatch.setattr(auto_update, "_get_proxy_config", lambda *_a: _async_val(None))
    monkeypatch.setattr(auto_update, "_get_repo_headers", lambda *_a: _async_val(({}, None, None)))
    monkeypatch.setattr(auto_update, "_build_base_url", lambda *_a: "https://example.com")
    monkeypatch.setattr(auto_update, "_fetch_remote_manifest", lambda *_a: _async_val({"version": "2.0.0"}))
    monkeypatch.setattr(auto_update, "_verify_backup_version", lambda *_a: True)
    monkeypatch.setattr(auto_update, "is_docker_socket_available", lambda: False)
    monkeypatch.setattr(auto_update, "is_running_in_docker", lambda: True)
    monkeypatch.setattr(auto_update, "_restart_to_apply_backup", fake_restart)
    monkeypatch.setattr(auto_update.VersionComparator, "should_update", staticmethod(lambda **_kw: (False, "up-to-date")))

    await auto_update.scraper_auto_update_handler(None)
    assert restart_called == []

    # 校验 _perform_update 清理遗留 auto_update* 临时目录
    temp_base = tmp_path / "temp_dl"
    stale_dir = temp_base / "auto_update_999"
    stale_dir.mkdir(parents=True)
    (stale_dir / "stale.so").write_bytes(b"old")

    monkeypatch.setattr(auto_update, "_get_temp_download_base_dir", lambda: temp_base)
    monkeypatch.setattr(auto_update, "get_platform_key", lambda: "linux-amd64")
    monkeypatch.setattr(auto_update, "get_platform_info", lambda: ("linux", "amd64"))

    async def stop_after_mkdir(**_kw):
        assert not stale_dir.exists()
        return "failed"

    monkeypatch.setattr(auto_update, "_download_single_scraper", stop_after_mkdir)
    await auto_update._perform_update(
        app=None,
        manifest_data={"version": "2.0.0", "resources": {"demo": {}}},
        base_url="https://example.com",
        headers={},
        proxy_to_use=None,
        local_version="1.0.0",
        remote_version="2.0.0",
        repo_info=None,
    )
    assert not stale_dir.exists()


async def _async_val(val):
    return val


def test_disable_rate_limiter_deprecated_falls_back_to_native(monkeypatch, caplog):
    assert not (Path(__file__).resolve().parent.parent / "src" / "rate_limiter_disabled.py").exists()
    assert app_lifecycle.RateLimiter is rate_limiter_mod.RateLimiter

    created_calls = []

    class _SpyNativeRateLimiter:
        def __init__(self, database_service, scraper_manager):
            self.database_service = database_service
            self.scraper_manager = scraper_manager
            created_calls.append((database_service, scraper_manager))

    monkeypatch.setattr(app_lifecycle, "RateLimiter", _SpyNativeRateLimiter)
    db_sentinel = object()
    scraper_sentinel = object()

    # 1. DISABLE_RATE_LIMITER 开启时，必须打印废弃 WARNING 并回退至原生 RateLimiter
    for truthy in ("true", "1", "yes", "ON"):
        created_calls.clear()
        caplog.clear()
        monkeypatch.setenv("DISABLE_RATE_LIMITER", truthy)
        with caplog.at_level(logging.WARNING, logger=app_lifecycle.logger.name):
            limiter = app_lifecycle._create_rate_limiter(db_sentinel, scraper_sentinel)
        assert isinstance(limiter, _SpyNativeRateLimiter)
        assert created_calls == [(db_sentinel, scraper_sentinel)]
        warning_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        assert "DISABLE_RATE_LIMITER" in warning_text
        assert "rate_limiter.so" in warning_text
        assert "security_core.so" in warning_text
        assert "200" in warning_text

    # 2. DISABLE_RATE_LIMITER 未设置或为 false 时，直接构造原生 RateLimiter 且不打废弃告警
    for falsy in (None, "", "false", "0"):
        created_calls.clear()
        caplog.clear()
        if falsy is None:
            monkeypatch.delenv("DISABLE_RATE_LIMITER", raising=False)
        else:
            monkeypatch.setenv("DISABLE_RATE_LIMITER", falsy)
        with caplog.at_level(logging.WARNING, logger=app_lifecycle.logger.name):
            limiter = app_lifecycle._create_rate_limiter(db_sentinel, scraper_sentinel)
        assert isinstance(limiter, _SpyNativeRateLimiter)
        assert created_calls == [(db_sentinel, scraper_sentinel)]
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_get_connect_args_asyncmy_compatibility(monkeypatch):
    # 版本字符串解析边界值
    assert database._parse_version_tuple("0.3.0") == (0, 3, 0)
    assert database._parse_version_tuple("0.3.0rc1") == (0, 3, 0)
    assert database._parse_version_tuple("0.3") == (0, 3, 0)
    assert database._parse_version_tuple("0.2.10") == (0, 2, 10)
    assert database._parse_version_tuple("0.3.0.post1") == (0, 3, 0)
    assert database._parse_version_tuple("") is None
    assert database._parse_version_tuple(None) is None
    assert database._parse_version_tuple("invalid") is None

    monkeypatch.setattr(database.settings.database, "type", "mysql")
    monkeypatch.setattr(database.platform, "system", lambda: "Linux")

    # 1a. asyncmy 0.3.0+ 显式签名包含 allow_public_key_retrieval
    def connect_030(user=None, connect_timeout=10, allow_public_key_retrieval=False):
        pass

    monkeypatch.setattr(
        database,
        "_asyncmy",
        SimpleNamespace(connect=connect_030, version=SimpleNamespace(__version__="0.3.0")),
    )
    assert database._get_connect_args() == {
        "connect_timeout": 10,
        "allow_public_key_retrieval": True,
    }

    # 1b. asyncmy 0.3.0+ 无可检测签名（Cython builtin）+ 仅 version.__version__ 暴露版本
    monkeypatch.setattr(
        database,
        "_asyncmy",
        SimpleNamespace(
            connect=dict,
            Connection=dict,
            version=SimpleNamespace(__version__="0.3.0"),
        ),
    )
    assert database._get_connect_args() == {
        "connect_timeout": 10,
        "allow_public_key_retrieval": True,
    }

    # 1c. asyncmy 0.3.0+ **kwargs 包装器 + version.__VERSION__
    def connect_kwargs(*args, **kwargs):
        pass

    monkeypatch.setattr(
        database,
        "_asyncmy",
        SimpleNamespace(
            connect=connect_kwargs,
            version=SimpleNamespace(__VERSION__="0.3.0rc1"),
        ),
    )
    assert database._get_connect_args() == {
        "connect_timeout": 10,
        "allow_public_key_retrieval": True,
    }

    # 1d. asyncmy 0.3.0+ 空签名类（无 __text_signature__）+ 顶层 __version__
    class PlainClass:
        pass

    monkeypatch.setattr(
        database,
        "_asyncmy",
        SimpleNamespace(connect=PlainClass, Connection=PlainClass, __version__="0.3.1"),
    )
    assert database._get_connect_args() == {
        "connect_timeout": 10,
        "allow_public_key_retrieval": True,
    }

    # 2. asyncmy 0.2.x（显式无该参数、**kwargs 包装、无签名及未安装）不得传入该参数
    def connect_029(user=None, connect_timeout=10):
        pass

    for mod_02x in (
        SimpleNamespace(connect=connect_029, __version__="0.2.9"),
        SimpleNamespace(connect=connect_kwargs, __version__="0.2.9"),
        SimpleNamespace(connect=dict, Connection=dict, version=SimpleNamespace(__VERSION__="0.2.10")),
        None,
    ):
        monkeypatch.setattr(database, "_asyncmy", mod_02x)
        assert database._get_connect_args() == {"connect_timeout": 10}

    # 3. Windows 下使用 aiomysql，即使存在 asyncmy 0.3.0 也不传 allow_public_key_retrieval
    monkeypatch.setattr(database.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        database,
        "_asyncmy",
        SimpleNamespace(connect=connect_030, version=SimpleNamespace(__version__="0.3.0")),
    )
    assert database._get_connect_args() == {"connect_timeout": 10}

    # 4. PostgreSQL 分支逻辑不受影响
    monkeypatch.setattr(database.platform, "system", lambda: "Linux")
    monkeypatch.setattr(database.settings.database, "type", "postgresql")
    assert database._get_connect_args() == {"timeout": 10, "command_timeout": None}


@pytest.mark.asyncio
async def test_create_db_if_not_exists_passes_connect_args(monkeypatch):
    monkeypatch.setattr(database.settings.database, "type", "mysql")
    monkeypatch.setattr(database.settings.database, "name", "danmaku_test")
    monkeypatch.setattr(database.platform, "system", lambda: "Linux")

    def fake_connect(user=None, allow_public_key_retrieval=False):
        pass

    monkeypatch.setattr(
        database,
        "_asyncmy",
        SimpleNamespace(connect=fake_connect, version=SimpleNamespace(__version__="0.3.0")),
    )

    captured = {}

    class _FakeResult:
        def scalar_one_or_none(self):
            return "danmaku_test"

    class _FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, _sql):
            return _FakeResult()

    class _FakeEngine:
        def connect(self):
            return _FakeConn()

        async def dispose(self):
            captured["disposed"] = True

    def fake_create_async_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return _FakeEngine()

    monkeypatch.setattr(database, "create_async_engine", fake_create_async_engine)

    await database._create_db_if_not_exists()

    assert captured["kwargs"]["echo"] is False
    assert captured["kwargs"]["isolation_level"] == "AUTOCOMMIT"
    assert captured["kwargs"]["connect_args"] == {
        "connect_timeout": 10,
        "allow_public_key_retrieval": True,
    }
    assert captured["disposed"] is True


@pytest.mark.asyncio
async def test_sqlalchemy_mysql_asyncmy_forwards_allow_public_key_retrieval(monkeypatch):
    asyncmy = pytest.importorskip("asyncmy")

    monkeypatch.setattr(database.settings.database, "type", "mysql")
    monkeypatch.setattr(database.settings.database, "host", "127.0.0.1")
    monkeypatch.setattr(database.settings.database, "port", 3306)
    monkeypatch.setattr(database.settings.database, "user", "misaka")
    monkeypatch.setattr(database.settings.database, "password", "secret")
    monkeypatch.setattr(database.settings.database, "name", "danmaku_test")
    monkeypatch.setattr(database.platform, "system", lambda: "Linux")

    connect_args = database._get_connect_args()
    assert connect_args == {
        "connect_timeout": 10,
        "allow_public_key_retrieval": True,
    }

    class _ConnectIntercepted(RuntimeError):
        pass

    captured = {}

    async def spy_connect(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        raise _ConnectIntercepted("intercepted before network IO")

    monkeypatch.setattr(asyncmy, "connect", spy_connect)

    engine = create_async_engine(database._get_db_url(), connect_args=connect_args)
    try:
        with pytest.raises(_ConnectIntercepted):
            async with engine.connect():
                pass
    finally:
        await engine.dispose()

    assert captured["kwargs"]["allow_public_key_retrieval"] is True
    assert captured["kwargs"]["connect_timeout"] == 10
    assert captured["kwargs"]["host"] == "127.0.0.1"
    assert captured["kwargs"]["port"] == 3306
    assert captured["kwargs"]["user"] == "misaka"
    assert captured["kwargs"]["db"] == "danmaku_test"
