from __future__ import annotations
from collections.abc import Awaitable, Callable
from typing import TypeVar
import asyncio
import aiohttp

from astrbot.api import logger


class ProxyError(Exception):
    """Raised when the proxy itself is unreachable or returns an error."""

    def __init__(self, message: str, original_exc: BaseException | None = None):
        super().__init__(message)
        self.original_exc = original_exc


# 网络层异常集合：直连失败/响应异常/超时
NETWORK_ERRORS = (
    aiohttp.ClientConnectorError,
    aiohttp.ClientConnectionError,
    aiohttp.ClientResponseError,
    asyncio.TimeoutError,
)


def is_definitely_proxy_error(exc: BaseException) -> bool:
    return isinstance(
        exc, (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError)
    )


class ProxyClientSession:
    """Light wrapper that injects a default proxy into all requests."""

    def __init__(self, *args, proxy_url: str = "", **kwargs) -> None:
        self._default_proxy = str(proxy_url or "").strip() or None
        self._session = aiohttp.ClientSession(*args, **kwargs)

    def _merge_request_kwargs(self, kwargs: dict) -> dict:
        if self._default_proxy and "proxy" not in kwargs:
            kwargs["proxy"] = self._default_proxy
        return kwargs

    def request(self, method: str, url: str, **kwargs):
        return self._session.request(method, url, **self._merge_request_kwargs(kwargs))

    def get(self, url: str, **kwargs):
        return self._session.get(url, **self._merge_request_kwargs(kwargs))

    def post(self, url: str, **kwargs):
        return self._session.post(url, **self._merge_request_kwargs(kwargs))

    async def close(self) -> None:
        await self._session.close()

    async def __aenter__(self) -> "ProxyClientSession":
        await self._session.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return await self._session.__aexit__(exc_type, exc, tb)

    def __getattr__(self, item):
        return getattr(self._session, item)


def build_session_factory(
    plugin_config: dict | None,
) -> Callable[..., ProxyClientSession]:
    proxy_url = str((plugin_config or {}).get("proxy_url", "") or "").strip()

    def _factory(*args, **kwargs) -> ProxyClientSession:
        return ProxyClientSession(*args, proxy_url=proxy_url, **kwargs)

    _factory.proxy_url = proxy_url
    return _factory


def build_direct_session_factory() -> Callable[..., aiohttp.ClientSession]:
    """直连会话工厂（不注入任何代理）。"""
    return aiohttp.ClientSession


T = TypeVar("T")


def describe_error(exc: BaseException) -> str:
    """异常描述。空消息异常（如 TimeoutError）退回类型名，避免日志与文案出现空值。"""
    return str(exc) or type(exc).__name__


def is_fallback_error(exc: BaseException) -> bool:
    return isinstance(exc, (ProxyError, *NETWORK_ERRORS)) or is_definitely_proxy_error(
        exc
    )


async def run_with_fallback(
    fn: Callable[[aiohttp.ClientSession], Awaitable[T]],
    primary_factory,
    secondary_factory=None,
    *,
    extra_errors: tuple[type[BaseException], ...] = (),
    retry_if: Callable[[T], bool] | None = None,
    log_label: str = "",
) -> T:
    """主链路失败或结果不合格时换备用链路重试一次；无备用链路则上抛。"""
    try:
        async with primary_factory() as session:
            result = await fn(session)
    except Exception as exc:
        if secondary_factory is None:
            raise
        if not (is_fallback_error(exc) or isinstance(exc, extra_errors)):
            raise
        reason = describe_error(exc)
        logger.warning(f"{log_label}主链路失败({reason})，回退备用链路…")
    else:
        if secondary_factory is None or retry_if is None or not retry_if(result):
            return result
        logger.warning(f"{log_label}主链路未得到有效结果，回退备用链路…")

    async with secondary_factory() as session:
        return await fn(session)
