import logging
from typing import Any, Dict, Tuple

from src.core.timezone import get_now

logger = logging.getLogger(__name__)


class RateLimitExceededError(Exception):
    """保留原异常类型以兼容现有捕获逻辑。"""

    def __init__(self, message: str = "", retry_after_seconds: float = 0):
        super().__init__(message or "Rate limit exceeded")
        self.retry_after_seconds = retry_after_seconds


class ConfigVerificationError(Exception):
    """保留流控配置校验异常类型以兼容 TaskManager 捕获逻辑。"""


class RateLimiter:
    """
    关闭限速的实现（适配 v2.9.5 DatabaseService + Repository 架构）：
    - check()/check_fallback(): 永远放行；按 global_period_seconds 周期清零计数，并在非状态探测调用时累计计数。
    - increment()/increment_fallback(): 只做计数，便于状态页展示或旧调用方兼容；不做限制。
    - get_global_limit_status(): 始终返回未触发限速。
    - get_status(): 同步返回全局计数快照（取自最近一次 check/increment 读到的 __global__ 状态）。
    - 暴露 enabled/global_limit/global_period_seconds/fallback_limit/_verification_failed 以兼容 UI 与控制 API。
    """

    _STATUS_SENTINELS = ("__control_api_status_check__", "__ui_status_check__")

    def __init__(self, database_service: Any, scraper_manager: Any):
        self._db = database_service
        self._scraper_manager = scraper_manager

        self.enabled = False
        self.global_limit = 10000
        self.global_period_seconds = 3600
        self.fallback_limit = 50
        self._verification_failed = False
        self._global_used = 0

    @staticmethod
    def _get_fallback_key(fallback_type: str) -> str:
        if fallback_type == "match":
            return "__fallback_match__"
        if fallback_type == "search":
            return "__fallback_search__"
        return f"__fallback_{fallback_type}__"

    async def _ensure_period(self) -> Any:
        """在当前事务内确保 __global__ 状态存在，并在周期过期后重置全部计数。"""
        global_state = await self._db.rate_limit.get_or_create("__global__")
        # 不限速，但仍按周期清零计数，否则状态页用量会一直累加并显示为超限
        last_reset = getattr(global_state, "lastResetTime", None)
        if last_reset is None or (get_now() - last_reset.replace(tzinfo=None)).total_seconds() >= self.global_period_seconds:
            await self._db.rate_limit.reset_all()
        return global_state

    async def check(self, provider_name: str) -> None:
        try:
            async with self._db.transaction():
                global_state = await self._ensure_period()
                if provider_name not in self._STATUS_SENTINELS:
                    await self._db.rate_limit.increment(provider_name)
                    global_state = await self._db.rate_limit.increment("__global__")
                self._global_used = global_state.requestCount
        except Exception as e:
            logger.debug(f"RateLimiterDisabled.check() 忽略异常: {e}")

    async def increment(self, provider_name: str) -> None:
        try:
            async with self._db.transaction():
                await self._db.rate_limit.increment(provider_name)
                global_state = await self._db.rate_limit.increment("__global__")
                self._global_used = global_state.requestCount
        except Exception as e:
            logger.debug(f"RateLimiterDisabled.increment() 忽略异常: {e}")

    async def check_fallback(self, fallback_type: str, provider_name: str) -> None:
        try:
            async with self._db.transaction():
                global_state = await self._ensure_period()
                await self._db.rate_limit.increment(self._get_fallback_key(fallback_type))
                await self._db.rate_limit.increment(provider_name)
                self._global_used = global_state.requestCount
        except Exception as e:
            logger.debug(f"RateLimiterDisabled.check_fallback() 忽略异常: {e}")

    async def increment_fallback(self, fallback_type: str, provider_name: str) -> None:
        try:
            async with self._db.transaction():
                await self._db.rate_limit.increment(self._get_fallback_key(fallback_type))
                await self._db.rate_limit.increment(provider_name)
        except Exception as e:
            logger.debug(f"RateLimiterDisabled.increment_fallback() 忽略异常: {e}")

    async def get_global_limit_status(self) -> Tuple[bool, float]:
        return False, 0.0

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "globalUsed": self._global_used,
            "globalLimit": self.global_limit,
        }
