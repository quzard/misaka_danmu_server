"""fork_tests 公共 pytest 配置：SQLite 兼容层、本地无 .so 替身与隔离测试环境。"""
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import BigInteger
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# SQLite 中 BigInteger 主键默认不自增，测试期将其映射为 INTEGER 以支持 autoincrement=True
@compiles(BigInteger, "sqlite")
def _compile_big_integer_sqlite(element, compiler, **kw):
    return "INTEGER"


# 本地源码运行环境缺少闭源 .so（仅 Docker 镜像内下载）时注入轻量测试替身
try:
    import src.rate_limiter  # noqa: F401
except ImportError:
    _rl = types.ModuleType("src.rate_limiter")

    class _RateLimitExceededError(Exception):
        def __init__(self, message: str = "", retry_after_seconds: float = 0):
            super().__init__(message or "Rate limit exceeded")
            self.retry_after_seconds = retry_after_seconds

    class _ConfigVerificationError(Exception):
        pass

    class _StubRateLimiter:
        """本地无 rate_limiter.so 时的测试替身，保持与原生 RateLimiter 构造和接口兼容。"""

        def __init__(self, database_service, scraper_manager):
            self._db = database_service
            self._scraper_manager = scraper_manager
            self.enabled = True
            self.global_limit = 200
            self.global_period_seconds = 3600
            self.fallback_limit = 50
            self._verification_failed = False

        async def check(self, provider_name: str) -> None:
            return None

        async def check_fallback(self, fallback_type: str, provider_name: str) -> None:
            return None

        async def acquire(self, provider_name: str, pool: str = "global") -> None:
            return None

        async def download_comments(
            self, provider_name: str, episode_id: str, progress_callback=None, *, pool: str = "global"
        ):
            scraper = self._scraper_manager.get_scraper(provider_name) if self._scraper_manager else None
            if scraper is None:
                return None
            return await scraper.fetch_comments(episode_id, progress_callback=progress_callback)

        async def get_global_limit_status(self):
            return False, 0.0

        def get_status(self):
            return {"enabled": self.enabled, "globalUsed": 0, "globalLimit": self.global_limit}

    _rl.RateLimitExceededError = _RateLimitExceededError
    _rl.ConfigVerificationError = _ConfigVerificationError
    _rl.RateLimiter = _StubRateLimiter
    sys.modules["src.rate_limiter"] = _rl

try:
    import src.security_core  # noqa: F401
except ImportError:
    _sec = types.ModuleType("src.security_core")

    def _require_download_permission(*_args, **_kwargs):
        def _decorator(fn):
            return fn
        return _decorator

    _sec.require_download_permission = _require_download_permission
    sys.modules["src.security_core"] = _sec


@pytest.fixture(autouse=True)
def reset_fork_state():
    """每个用例前后重置进程内去重/状态缓存，防止跨用例串扰。"""
    import src.fork_freshness as ff
    from src.webhook import _jellyfin_fork
    from src.workflows import webhook_season_probe

    ff._tables_ready = False
    ff._last_heal_date = None
    ff._play_seen.clear()
    _jellyfin_fork._recent_triggers.clear()
    webhook_season_probe._background_tasks.clear()
    yield
    ff._tables_ready = False
    ff._last_heal_date = None
    ff._play_seen.clear()
    _jellyfin_fork._recent_triggers.clear()
    webhook_season_probe._background_tasks.clear()


@pytest_asyncio.fixture
async def db_env(tmp_path, monkeypatch):
    """创建隔离的异步 SQLite 数据库、临时配置目录与核心服务单例。"""
    import src.services.cache_service as cache_service_mod
    import src.services.config_service as config_service_mod
    import src.services.file_storage_service as fss_mod
    import src.services.service_container as service_container
    import src.workflows.image_download as image_download_mod
    from src.core.cache import MemoryBackend
    from src.db.orm_models import Base
    from src.services.cache_service import CacheService
    from src.services.config_service import ConfigService
    from src.services.database_service import DatabaseService

    resolved_tmp = tmp_path.resolve()
    tmp_config = resolved_tmp / "config"
    tmp_danmaku = tmp_config / "danmaku"
    tmp_danmaku.mkdir(parents=True, exist_ok=True)
    (tmp_config / "image").mkdir(parents=True, exist_ok=True)

    monkeypatch.chdir(resolved_tmp)
    monkeypatch.setattr(fss_mod, "BASE_DIR", resolved_tmp)
    monkeypatch.setattr(fss_mod, "CONFIG_DIR", tmp_config)
    monkeypatch.setattr(fss_mod, "DANMAKU_BASE_DIR", tmp_danmaku)
    monkeypatch.setattr(image_download_mod, "CONFIG_DIR", tmp_config)

    prev_db = service_container._database_service
    prev_cfg = config_service_mod._config_service
    prev_cache = cache_service_mod._global_cache_service
    prev_fs = fss_mod._file_storage_service

    engine = create_async_engine(f"sqlite+aiosqlite:///{resolved_tmp / 'fork_test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    db = DatabaseService(sf)
    cfg = ConfigService(sf, database_service=db)
    cache = CacheService(backend_type="memory", memory=MemoryBackend())
    fs = fss_mod.FileStorageService(base_dir=tmp_danmaku)

    service_container._database_service = db
    config_service_mod._config_service = cfg
    cache_service_mod._global_cache_service = cache
    fss_mod._file_storage_service = fs

    try:
        yield SimpleNamespace(
            engine=engine,
            sf=sf,
            db=db,
            cfg=cfg,
            cache=cache,
            fs=fs,
            tmp_path=resolved_tmp,
            config_dir=tmp_config,
            danmaku_dir=tmp_danmaku,
        )
    finally:
        await cache.close()
        service_container._database_service = prev_db
        config_service_mod._config_service = prev_cfg
        cache_service_mod._global_cache_service = prev_cache
        fss_mod._file_storage_service = prev_fs
        await engine.dispose()
