import asyncio
import re
from typing import List, Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
from astrbot.api import logger

from .http_session import (
    NETWORK_ERRORS,
    ProxyError,
    describe_error,
    is_definitely_proxy_error,
    run_with_fallback,
)


_SXSY_NAV_URL = "https://sxsy.org/"

# 发布页把最新地址写在 JS 的 CONFIG 里
_SXSY_NAV_SITE_RE = re.compile(r"""websiteUrl\s*[:=]\s*["'](https?://[^"']+)["']""", re.I)
_SXSY_NAV_DOMAIN_RE = re.compile(r"""latestDomain\s*[:=]\s*["']([^"']+)["']""", re.I)
_SXSY_NAV_DOMTEXT_RE = re.compile(
    r"""id=["']domainText["'][^>]*>\s*([^<]{1,120}?)\s*<""", re.I
)


class UrlResolver:
    def __init__(self, headers: dict, auth_cfg: dict, target_domains: List[str]):
        self.headers = headers
        self.auth_cfg = auth_cfg or {}
        self.target_domains = target_domains
        self._ssb_url_cache: str | None = None
        self._ssb_url_lock = asyncio.Lock()
        self._sxsy_url_cache: str | None = None
        self._sxsy_url_lock = asyncio.Lock()

    def invalidate_ssb_url_cache(self):
        self._ssb_url_cache = None

    def invalidate_sxsy_url_cache(self):
        self._sxsy_url_cache = None

    def remember_sxsy_url(self, url: str) -> Optional[str]:
        """写入外部解析到的地址，供后续搜索复用。"""
        if not url:
            return None
        normalized = self.normalize_base_url(str(url).strip())
        if not normalized or normalized == self.normalize_base_url(_SXSY_NAV_URL):
            return None
        if normalized != self._sxsy_url_cache:
            logger.debug(f"[SXSY 网址缓存] 更新: {self._sxsy_url_cache} -> {normalized}")
        self._sxsy_url_cache = normalized
        return normalized

    def normalize_base_url(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/"
        return url

    def get_sxsy_search_base_url(self) -> Optional[str]:
        raw_url = str(
            ((self.auth_cfg.get("sxsy", {}) or {}).get("url", "") or "")
        ).strip()
        if not raw_url:
            return None
        if not raw_url.startswith(("http://", "https://")):
            raw_url = f"https://{raw_url}"
        parsed = urlparse(raw_url)
        if not parsed.scheme or not parsed.netloc:
            return None
        return f"{parsed.scheme}://{parsed.netloc}/"

    async def get_text(self, response: aiohttp.ClientResponse) -> str:
        """获取响应内容并处理编码问题"""
        content = await response.read()

        charset = response.charset
        if charset:
            try:
                return content.decode(charset)
            except Exception:
                pass

        for encoding in ["utf-8", "gbk", "gb2312", "big5"]:
            try:
                return content.decode(encoding)
            except UnicodeDecodeError:
                continue

        return content.decode("utf-8", errors="ignore")

    async def extract_link_from_url(
        self, session: aiohttp.ClientSession, url: str
    ) -> Optional[str]:
        """尝试访问URL并提取指定链接。成功则返回链接，失败返回 None。"""
        try:
            ssl_verify = False if url.startswith("https://") else True

            async with session.get(url, timeout=20, ssl=ssl_verify) as response:
                final_url = str(response.url)
                html_content = await self.get_text(response)

            js_redirect_match = re.search(
                r"window\.location\.href\s*=\s*['\"](.*?)['\"];",
                html_content,
            )
            if js_redirect_match:
                redirect_target_url = urljoin(final_url, js_redirect_match.group(1))
                return await self.extract_link_from_url(session, redirect_target_url)

            meta_refresh_match = re.search(
                r"<meta http-equiv=\"refresh\" content=\"[\d\.]*;\s*url=(.*?)\"",
                html_content,
                re.IGNORECASE,
            )
            if meta_refresh_match:
                redirect_target_url = urljoin(final_url, meta_refresh_match.group(1))
                return await self.extract_link_from_url(session, redirect_target_url)

            soup = BeautifulSoup(html_content, "lxml")
            link_element = soup.select_one("a.link")
            if not link_element:
                link_element = soup.find("a", string="搜书吧")
            if not link_element:
                link_element = soup.find("a")

            if link_element and link_element.has_attr("href"):
                link_url = link_element["href"]
                if not link_url.startswith(("http://", "https://")):
                    link_url = urljoin(final_url, link_url)
                return link_url

        except Exception as e:
            if is_definitely_proxy_error(e) or isinstance(
                e, (aiohttp.ClientConnectionError, asyncio.TimeoutError)
            ):
                raise
            logger.error(f"访问 {url} 失败: {describe_error(e)}")
        return None

    def parse_sxsy_nav_link(self, html: str) -> Optional[str]:
        content = html or ""
        match = _SXSY_NAV_SITE_RE.search(content)
        if match:
            return match.group(1).strip().rstrip("/")

        match = _SXSY_NAV_DOMAIN_RE.search(content) or _SXSY_NAV_DOMTEXT_RE.search(
            content
        )
        if not match:
            return None
        domain = match.group(1).strip().strip("/")
        if "://" in domain:
            domain = urlparse(domain).netloc or domain
        # example.com 是页面模板默认值，未替换时不能当成有效地址
        if domain == "example.com" or "." not in domain or " " in domain:
            return None
        return f"https://{domain}"

    async def extract_sxsy_nav_link(
        self,
        session: aiohttp.ClientSession,
        nav_url: str = _SXSY_NAV_URL,
    ) -> Optional[str]:
        try:
            async with session.get(
                nav_url,
                headers=self.headers,
                timeout=10,
                ssl=False,
                allow_redirects=True,
            ) as response:
                if response.status != 200:
                    return None
                html_content = await self.get_text(response)
        except Exception as e:
            if is_definitely_proxy_error(e):
                raise ProxyError(describe_error(e)) from e
            if isinstance(e, NETWORK_ERRORS):
                raise
            logger.warning(
                f"[SXSY 网址解析] 获取导航站页面失败: {describe_error(e)}"
            )
            return None

        return self.parse_sxsy_nav_link(html_content)

    async def resolve_ssb_monitor_url(
        self, session: aiohttp.ClientSession, force_refresh: bool = False
    ) -> Optional[str]:
        if not force_refresh and self._ssb_url_cache:
            return self._ssb_url_cache
        async with self._ssb_url_lock:
            if not force_refresh and self._ssb_url_cache:
                return self._ssb_url_cache
            navigation_urls = {
                self.normalize_base_url(domain_url) for domain_url in self.target_domains
            }
            transport_error: BaseException | None = None
            for domain_url in self.target_domains:
                try:
                    link_url = await self.extract_link_from_url(session, domain_url)
                except (aiohttp.ClientConnectionError, asyncio.TimeoutError, ProxyError) as e:
                    transport_error = transport_error or e
                    continue
                if link_url:
                    url = self.normalize_base_url(link_url)
                    if url in navigation_urls:
                        logger.warning(f"[SSB 网址解析] 忽略导航站自身链接: {url}")
                        continue
                    if url != self._ssb_url_cache:
                        logger.debug(f"[SSB 网址缓存] 更新: {self._ssb_url_cache} -> {url}")
                    self._ssb_url_cache = url
                    return url
            if transport_error is not None:
                raise transport_error
            return None

    async def resolve_sxsy_monitor_url(
        self, session: aiohttp.ClientSession, force_refresh: bool = False
    ) -> Optional[str]:
        # 配置优先：用户填的地址可能不是导航站发布的那条
        configured_base_url = self.get_sxsy_search_base_url()
        if configured_base_url:
            return configured_base_url
        if not force_refresh and self._sxsy_url_cache:
            return self._sxsy_url_cache
        async with self._sxsy_url_lock:
            if not force_refresh and self._sxsy_url_cache:
                return self._sxsy_url_cache
            nav_url = await self.extract_sxsy_nav_link(session)
            if nav_url:
                url = self.normalize_base_url(nav_url)
                # 导航站本身不是论坛，不能作为搜索目标
                if url == self.normalize_base_url(_SXSY_NAV_URL):
                    logger.warning(f"[SXSY 网址解析] 忽略导航站自身链接: {url}")
                    return None
                if url != self._sxsy_url_cache:
                    logger.debug(
                        f"[SXSY 网址缓存] 更新: {self._sxsy_url_cache} -> {url}"
                    )
                self._sxsy_url_cache = url
                return url
            # 导航站暂时不可用时沿用上次结果，否则搜索会直接失败
            if self._sxsy_url_cache:
                logger.warning(
                    f"[SXSY 网址解析] 导航站未解析到地址，沿用缓存: {self._sxsy_url_cache}"
                )
                return self._sxsy_url_cache
            logger.warning("[状态监控] 未配置 sxsy_url 且导航站未解析到地址")
            return None

    async def resolve_nav_url(
        self,
        site_key: str,
        proxy_factory,
        direct_factory,
        force_refresh: bool = False,
    ) -> Optional[str]:
        has_proxy = bool(getattr(proxy_factory, "proxy_url", "") or "")

        async def _resolve(session):
            if site_key == "ssb":
                return await self.resolve_ssb_monitor_url(
                    session, force_refresh=force_refresh
                )
            return await self.resolve_sxsy_monitor_url(
                session, force_refresh=force_refresh
            )

        try:
            return await run_with_fallback(
                _resolve,
                proxy_factory,
                direct_factory if has_proxy else None,
                log_label=f"[{site_key.upper()} 导航站] ",
            )
        except (ProxyError, *NETWORK_ERRORS) as e:
            reason = describe_error(e)
            logger.warning(f"[{site_key.upper()} 导航站] 代理与直连均不可用: {reason}")
            return None

    def check_ssb_page_health(self, html: str) -> Optional[str]:
        content = html.lower()
        ssb_error_signs = [
            "database error",
            "discuz! database error",
            "mysql error",
            "sql syntax",
            "table './",
            "db_driver_mysqli",
        ]
        for sign in ssb_error_signs:
            if sign in content:
                return "检测到数据库错误页面"
        return None

    def check_sxsy_page_health(self, html: str) -> Optional[str]:
        content = html.lower()
        ngx_default_signs = [
            "welcome to nginx",
            "test page for the nginx",
            "if you see this page, the nginx web server is successfully installed",
        ]
        for sign in ngx_default_signs:
            if sign in content:
                return "检测到 nginx 默认页面"

        sxsy_healthy_signs = [
            "powered by discuz",
            "forum.php",
            "search.php",
            "member.php",
            "discuz!",
        ]
        has_healthy_sign = any(sign in content for sign in sxsy_healthy_signs)
        if "nginx" in content and not has_healthy_sign:
            return "检测到代理异常页面"
        if not has_healthy_sign and len(content.strip()) < 1200:
            return "页面内容异常"
        return None

    async def probe_ssb_login_page(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
    ) -> tuple[bool, str]:
        """深探 SSB 登录页：首页正常但 member.php 已 404 时应判失败。

        网络层异常直接抛出，由调用方决定是否回退直连；
        仅站点侧失败（状态码/内容）以元组返回。
        """
        login_url = urljoin(
            self.normalize_base_url(base_url),
            "member.php?mod=logging&action=login",
        )
        try:
            async with session.get(
                login_url,
                headers=self.headers,
                timeout=15,
                ssl=False,
                allow_redirects=True,
            ) as response:
                if response.status != 200:
                    return False, f"登录页 HTTP {response.status}"
                html_content = await self.get_text(response)
                content_error = self.check_ssb_page_health(html_content)
                if content_error:
                    return False, content_error
                return True, f"HTTP {response.status}"
        except asyncio.TimeoutError:
            raise asyncio.TimeoutError("登录页请求超时") from None
        except Exception as e:
            if is_definitely_proxy_error(e):
                raise ProxyError(describe_error(e)) from e
            if isinstance(e, NETWORK_ERRORS):
                raise
            return False, describe_error(e)

    async def probe_site_access(
        self,
        session: aiohttp.ClientSession,
        url: str,
        site_key: str,
    ) -> tuple[bool, str, str]:
        """探测站点可访问性。

        网络层异常直接抛出，由调用方决定是否回退直连；
        仅站点侧失败（状态码/内容）以元组返回。
        """
        try:
            async with session.get(
                url,
                headers=self.headers,
                timeout=15,
                ssl=False,
                allow_redirects=True,
            ) as response:
                final_url = str(response.url) if response.url else url
                if 200 <= response.status < 400:
                    html_content = await self.get_text(response)
                    content_error = None
                    if site_key == "ssb":
                        content_error = self.check_ssb_page_health(html_content)
                    elif site_key == "sxsy":
                        content_error = self.check_sxsy_page_health(html_content)
                    if content_error:
                        return False, content_error, self.normalize_base_url(final_url)
                    if site_key == "ssb":
                        login_ok, login_detail = await self.probe_ssb_login_page(
                            session, final_url
                        )
                        if not login_ok:
                            return (
                                False,
                                login_detail,
                                self.normalize_base_url(final_url),
                            )
                    return (
                        True,
                        f"HTTP {response.status}",
                        self.normalize_base_url(final_url),
                    )
                return (
                    False,
                    f"HTTP {response.status}",
                    self.normalize_base_url(final_url),
                )
        except asyncio.TimeoutError:
            raise
        except Exception as e:
            if is_definitely_proxy_error(e):
                raise ProxyError(describe_error(e)) from e
            if isinstance(e, NETWORK_ERRORS):
                raise
            return False, describe_error(e), self.normalize_base_url(url)
