from __future__ import annotations
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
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


class _IdentityState:
    __slots__ = ("jar", "direct", "proxy", "login_lock")

    def __init__(self, jar: aiohttp.CookieJar, login_lock: asyncio.Lock):
        self.jar = jar
        # 直连与代理共享同一个 jar，回退链路时登录态可延续
        self.direct: aiohttp.ClientSession | None = None
        self.proxy: ProxyClientSession | None = None
        self.login_lock = login_lock


class SessionPool:
    """按身份隔离 Cookie 的会话池，session 跨命令复用连接。"""

    def __init__(
        self,
        proxy_url: str = "",
        *,
        limit_per_host: int = 8,
        keepalive_timeout: float = 60,
    ):
        self.proxy_url = str(proxy_url or "").strip()
        self._limit_per_host = limit_per_host
        self._keepalive_timeout = keepalive_timeout
        self._states: dict[str, _IdentityState] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._seeds: dict[str, Callable[[aiohttp.CookieJar], None]] = {}
        self._closed = False

    @property
    def has_proxy(self) -> bool:
        return bool(self.proxy_url)

    def register_seed(
        self, identity: str, seed: Callable[[aiohttp.CookieJar], None]
    ) -> None:
        self._seeds[identity] = seed
        state = self._states.get(identity)
        if state is not None:
            self._seed_jar(identity, state.jar)

    def login_lock(self, identity: str) -> asyncio.Lock:
        lock = self._locks.get(identity)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[identity] = lock
        return lock

    def _seed_jar(self, identity: str, jar: aiohttp.CookieJar) -> None:
        seed = self._seeds.get(identity)
        if seed is None:
            return
        try:
            seed(jar)
        except Exception as exc:
            logger.warning(
                f"[HTTP 会话池] 初始化 {identity} Cookie 失败: {describe_error(exc)}"
            )

    def _build_connector(self) -> aiohttp.TCPConnector:
        return aiohttp.TCPConnector(
            limit_per_host=self._limit_per_host,
            keepalive_timeout=self._keepalive_timeout,
        )

    def _create_session(self, jar: aiohttp.CookieJar, use_proxy: bool):
        if use_proxy:
            return ProxyClientSession(
                cookie_jar=jar,
                connector=self._build_connector(),
                proxy_url=self.proxy_url,
            )
        return aiohttp.ClientSession(cookie_jar=jar, connector=self._build_connector())

    def _get_state(self, identity: str) -> _IdentityState:
        state = self._states.get(identity)
        if state is None:
            jar = aiohttp.CookieJar()
            state = _IdentityState(jar, self.login_lock(identity))
            self._states[identity] = state
            self._seed_jar(identity, jar)
        if state.direct is None or state.direct.closed:
            state.direct = self._create_session(state.jar, use_proxy=False)
        if self.proxy_url and (state.proxy is None or state.proxy.closed):
            state.proxy = self._create_session(state.jar, use_proxy=True)
        return state

    @asynccontextmanager
    async def acquire(
        self, identity: str = "anon", *, use_proxy: bool = False
    ) -> AsyncIterator[aiohttp.ClientSession]:
        if self._closed:
            raise RuntimeError("SessionPool already closed")
        state = self._get_state(identity)
        session = (
            state.proxy if (use_proxy and state.proxy is not None) else state.direct
        )
        # 退出不关闭 session，连接留在池中复用
        yield session

    def factory(self, identity: str = "anon", *, use_proxy: bool = False):
        pool = self

        def _factory():
            return pool.acquire(identity, use_proxy=use_proxy)

        # 兼容 url_resolver 等调用方对 proxy_url 属性的探测
        _factory.proxy_url = self.proxy_url
        return _factory

    async def close(self) -> None:
        self._closed = True
        states = list(self._states.values())
        self._states.clear()
        for state in states:
            for session in (state.direct, state.proxy):
                if session is None or session.closed:
                    continue
                try:
                    await session.close()
                except Exception as exc:
                    logger.debug(f"[HTTP 会话池] 关闭会话异常: {describe_error(exc)}")


def parse_cookie_string(cookie_text: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for pair in str(cookie_text or "").split(";"):
        part = pair.strip()
        if not part or "=" not in part:
            continue
        key, val = part.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key:
            cookies[key] = val
    return cookies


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
