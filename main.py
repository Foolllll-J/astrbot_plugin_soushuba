import aiohttp
from bs4 import BeautifulSoup
from typing import List, Optional
import hashlib
import os
import re
import random

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, StarTools
from astrbot.api import logger

from .core.url_resolver import UrlResolver
from .core.search_service import SearchService
from .core.download_service import SsbDownloadService
from .core.http_session import (
    NETWORK_ERRORS,
    SessionPool,
    describe_error,
    parse_cookie_string,
    run_with_fallback,
    ProxyError,
)
from .core.ssb_flow import SsbFlow
from .core.sxsy_flow import SxsyFlow
from .core.site_monitor import SiteMonitorService
from .core.cache import UserSearchCache, ActiveSelectionStore


class SoushuBaLinkExtractorPlugin(Star):
    MONITOR_SUBSCRIBERS_KEY = "status_monitor_subscribers"
    DEFAULT_MONITOR_CHECK_INTERVAL = 3600
    DEFAULT_MONITOR_FAILURE_RECHECK_DELAY = 300

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.target_domains: List[str] = [
            "https://soushu2030.com",
            "https://soushu2035.com",
        ]
        self.plugin_config = config or {}
        auth_cfg = self.plugin_config.get("auth", {}) or {}
        monitor_cfg = self.plugin_config.get("monitor", {}) or {}
        download_cfg = self.plugin_config.get("download", {}) or {}

        self.search_result_count = self.plugin_config.get("search_result_count", 10)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
        }
        self.monitor_check_interval = monitor_cfg.get(
            "check_interval", self.DEFAULT_MONITOR_CHECK_INTERVAL
        )
        self.monitor_failure_recheck_delay = monitor_cfg.get(
            "failure_recheck_delay",
            self.DEFAULT_MONITOR_FAILURE_RECHECK_DELAY,
        )
        self.session_pool = SessionPool(
            str(self.plugin_config.get("proxy_url", "") or "")
        )
        ssb_auth = str(auth_cfg.get("ssb", "") or "")
        ssb_username = ssb_auth.split("&", 1)[0] if "&" in ssb_auth else ""
        self.ssb_identity = f"ssb:{ssb_username}" if ssb_username else "ssb:default"
        sxsy_cookie = str((auth_cfg.get("sxsy", {}) or {}).get("cookie", "") or "")
        cookie_tag = (
            hashlib.sha1(sxsy_cookie.encode("utf-8")).hexdigest()[:8]
            if sxsy_cookie
            else "default"
        )
        self.sxsy_identity = f"sxsy:{cookie_tag}"
        self.ssb_login_lock = self.session_pool.login_lock(self.ssb_identity)

        self.data_dir = StarTools.get_data_dir("astrbot_plugin_soushuba")
        os.makedirs(self.data_dir, exist_ok=True)
        self.ssb_cookie_file = os.path.join(self.data_dir, "ssb_cookies.json")
        self.url_resolver = UrlResolver(self.headers, auth_cfg, self.target_domains)
        self.search_service = SearchService(
            self.headers,
            auth_cfg,
            self.search_result_count,
            self.ssb_cookie_file,
            self.url_resolver,
            login_lock=self.ssb_login_lock,
        )
        if ssb_username:
            self.session_pool.register_seed(
                self.ssb_identity,
                lambda jar: jar.update_cookies(
                    self.search_service._load_ssb_cookies(ssb_username)
                ),
            )
        if sxsy_cookie:
            self.session_pool.register_seed(
                self.sxsy_identity,
                lambda jar: jar.update_cookies(parse_cookie_string(sxsy_cookie)),
            )
        self.ssb_cache = UserSearchCache()
        self.selections = ActiveSelectionStore()
        self.ssb_download = SsbDownloadService(
            self.headers,
            self.data_dir,
            self.url_resolver,
            self.search_service,
            self.get_kv_data,
            self.put_kv_data,
            auth_cfg,
            download_cfg,
            login_lock=self.ssb_login_lock,
        )
        allow_users = download_cfg.get("allow_users", ["0"])
        ban_download_users = download_cfg.get("ban_download_users", [])
        min_group_level = download_cfg.get("min_group_level", 0)
        self.search_service.set_access_control(
            allow_users, ban_download_users, min_group_level
        )
        self.ssb_flow = SsbFlow(
            self.search_service,
            self.ssb_download,
            self.ssb_cache,
            self.session_pool,
            self.selections,
            identity=self.ssb_identity,
        )
        self.sxsy_cache = UserSearchCache()
        self.sxsy_flow = SxsyFlow(
            self.search_service,
            self.ssb_download,
            self.sxsy_cache,
            self.session_pool,
            self.selections,
            identity=self.sxsy_identity,
        )
        self.site_monitor = SiteMonitorService(
            url_resolver=self.url_resolver,
            context=self.context,
            monitor_check_interval=self.monitor_check_interval,
            monitor_failure_recheck_delay=self.monitor_failure_recheck_delay,
            get_kv_data=self.get_kv_data,
            put_kv_data=self.put_kv_data,
            session_pool=self.session_pool,
            subscribers_key=self.MONITOR_SUBSCRIBERS_KEY,
        )

    async def initialize(self):
        await self.site_monitor.start()
        await self.ssb_download.sweep_stale_downloads()
        logger.debug(
            f"[状态监控] 后台任务已启动，检测间隔: {self.monitor_check_interval}s, "
            f"异常复检延迟: {self.monitor_failure_recheck_delay}s, "
            f"搜书吧订阅: {self.site_monitor.get_subscriber_count('ssb')}, "
            f"SXSY订阅: {self.site_monitor.get_subscriber_count('sxsy')}"
        )

    def _get_sxsy_search_base_url(self) -> Optional[str]:
        return self.url_resolver.get_sxsy_search_base_url()

    async def _extract_sxsy_nav_link(
        self,
        session: aiohttp.ClientSession,
        nav_url: str = "https://sxsy.org/",
    ) -> Optional[str]:
        return await self.url_resolver.extract_sxsy_nav_link(session, nav_url)

    async def _get_text(self, response: aiohttp.ClientResponse) -> str:
        return await self.url_resolver.get_text(response)

    @filter.command("ssb", alias={"搜书吧"})
    async def ssb_command(self, event: AstrMessageEvent):
        """获取搜书吧的网址或搜索书籍"""
        args = event.message_str.strip().split(maxsplit=1)
        arg = args[1] if len(args) > 1 else None
        try:
            async for result in self.ssb_flow.handle(event, arg):
                yield result
        except ProxyError as e:
            yield event.plain_result(
                f"❌ 代理连接异常，请检查代理配置: {describe_error(e)}"
            )
        except Exception as e:
            logger.error(f"ssb 处理出错: {describe_error(e)}", exc_info=True)
            yield event.plain_result("❌ 处理过程中发生错误，请稍后重试。")

    @filter.command("sxsy", alias={"尚香书苑"})
    async def sxsy_command(self, event: AstrMessageEvent):
        """尚香书苑搜索"""
        args = event.message_str.strip().split(maxsplit=1)
        if len(args) < 2:
            try:
                async with self.session_pool.acquire(
                    "anon", use_proxy=True
                ) as session:
                    nav_link = await self._extract_sxsy_nav_link(session)
            except ProxyError:
                logger.warning("[SXSY] 代理连接失败，回退直连获取导航链接...")
                async with self.session_pool.acquire(
                    "anon", use_proxy=False
                ) as session:
                    nav_link = await self._extract_sxsy_nav_link(session)
            except Exception as e:
                logger.error(f"[获取sxsy导航链接] 错误: {describe_error(e)}")
                nav_link = None
            if nav_link:
                # 回写缓存供搜索复用
                self.url_resolver.remember_sxsy_url(nav_link)
                yield event.plain_result(f"🌸 成功找到尚香书苑最新网址：\n{nav_link}")
                return
            failure_message = "❌ 抱歉，尚香书苑导航站目前无法访问或未找到最新网址。"
            configured_url = self._get_sxsy_search_base_url()
            if configured_url:
                failure_message += (
                    f"\n📌 可供参考的地址：{configured_url}"
                )
            yield event.plain_result(failure_message)
            return

        arg = args[1].strip()
        try:
            async for result in self.sxsy_flow.handle(event, arg):
                yield result
        except ProxyError as e:
            yield event.plain_result(
                f"❌ 代理连接异常，请检查代理配置: {describe_error(e)}"
            )
        except Exception as e:
            logger.error(f"sxsy 处理出错: {describe_error(e)}", exc_info=True)
            yield event.plain_result("❌ 处理过程中发生错误，请稍后重试。")

    @filter.command("下书", alias={"下载附件"})
    async def xiazai_command(self, event: AstrMessageEvent):
        """下载最近一次列出的待选附件"""
        args = event.message_str.strip().split(maxsplit=1)
        arg = args[1].strip() if len(args) > 1 else ""
        user_id = str(event.get_sender_id())

        if not arg.isdigit():
            yield event.plain_result("用法：/下书 序号 下载对应附件，/下书 0 下载全部。")
            return

        selection = self.selections.get(user_id)
        if not selection or not selection.attachments:
            yield event.plain_result(
                "当前没有待选附件：请先用 /sxsy 序号 或 /ssb 序号 选择帖子。"
            )
            return

        flow = self.sxsy_flow if selection.site_key == "sxsy" else self.ssb_flow
        index = int(arg)
        try:
            async for result in flow.handle_attachment_selection(event, index):
                yield result
        except ProxyError as e:
            yield event.plain_result(
                f"❌ 代理连接异常，请检查代理配置: {describe_error(e)}"
            )
        except Exception as e:
            logger.error(f"下书 处理出错: {describe_error(e)}", exc_info=True)
            yield event.plain_result("❌ 处理过程中发生错误，请稍后重试。")

    async def _handle_monitor_command(
        self,
        event: AstrMessageEvent,
        site_key: str,
        site_name: str,
    ):
        args = event.message_str.strip().split(maxsplit=1)
        action = args[1].strip() if len(args) > 1 else "on"
        action_lower = action.lower()
        disable_actions = {"off", "close", "disable", "关闭", "取消", "停止"}
        enable = action_lower not in disable_actions and action not in disable_actions
        session = event.unified_msg_origin

        changed = await self.site_monitor.set_site_subscription(
            site_key, session, enable
        )
        if enable:
            if changed:
                logger.debug(
                    f"[状态监控] 已订阅 {site_name}: session={session}, "
                    f"interval={self.monitor_check_interval}s"
                )
                yield event.plain_result(f"✅ 已订阅 {site_name} 状态监控通知。")
            else:
                yield event.plain_result(
                    f"ℹ️ 当前会话已在 {site_name} 状态监控订阅中。\n"
                    "可使用 `off` / `关闭` / `取消` 取消订阅。"
                )
            return

        if changed:
            yield event.plain_result(f"✅ 已取消 {site_name} 状态监控订阅。")
        else:
            yield event.plain_result(f"ℹ️ 当前会话未订阅 {site_name} 状态监控。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("ssbmon", alias={"监控搜书吧"})
    async def ssb_monitor_command(self, event: AstrMessageEvent):
        """订阅或取消订阅搜书吧状态监控（管理员）"""
        async for result in self._handle_monitor_command(event, "ssb", "搜书吧"):
            yield result

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("sxsymon", alias={"监控尚香书苑"})
    async def sxsy_monitor_command(self, event: AstrMessageEvent):
        """订阅或取消订阅尚香书苑状态监控（管理员）"""
        async for result in self._handle_monitor_command(event, "sxsy", "尚香书苑"):
            yield result

    async def _find_nav_links(self, session, target_urls, link_regex) -> list:
        """Collect all nav links from a list of nav URLs using given session."""
        collected: List[str] = []
        transport_error: BaseException | None = None
        got_response = False
        for url in target_urls:
            try:
                async with session.get(
                    url, headers=self.headers, timeout=10
                ) as response:
                    got_response = True
                    if response.status != 200:
                        logger.warning(f"[导航解析] {url} HTTP {response.status}")
                        continue
                    text = await self._get_text(response)
                    soup = BeautifulSoup(text, "lxml")
                    matched = soup.find_all("a", string=link_regex)
                    if not matched:
                        title = soup.title.get_text(strip=True) if soup.title else ""
                        logger.warning(
                            f"[导航解析] {url} 未匹配到链接: title={title!r} len={len(text)}"
                        )
                    for link_element in matched:
                        href = link_element.get("href")
                        if href and href not in collected:
                            collected.append(href)
            except (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError):
                raise
            except Exception as e:
                if isinstance(e, NETWORK_ERRORS):
                    transport_error = transport_error or e
                logger.warning(f"[导航解析] {url} 请求失败: {describe_error(e)}")
                continue
        # 只有没收到任何正常响应且存在链路错误时才触发回退；正常响应解析不到链接属于站点状态
        if not collected and not got_response and transport_error is not None:
            raise transport_error
        return collected

    async def _collect_nav_links(self, target_navs, link_regex, log_label) -> list:
        has_proxy = self.session_pool.has_proxy
        return await run_with_fallback(
            lambda session: self._find_nav_links(session, target_navs, link_regex),
            self.session_pool.factory("anon", use_proxy=True),
            self.session_pool.factory("anon", use_proxy=False)
            if has_proxy
            else None,
            log_label=log_label,
        )

    async def _find_uaa_links(self, session) -> list:
        """Collect all uaa nav links using given session."""
        url = "https://uaadizhi.com/"
        collected: List[str] = []
        try:
            async with session.get(
                url, headers=self.headers, timeout=10
            ) as response:
                if response.status == 200:
                    text = await self._get_text(response)
                    soup = BeautifulSoup(text, "lxml")
                    for li in soup.find_all("li"):
                        span = li.find("span")
                        if span and "最新" in span.get_text():
                            a_tag = li.find("a")
                            if a_tag and a_tag.get("href"):
                                href = a_tag["href"]
                                if href not in collected:
                                    collected.append(href)
        except (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError):
            raise
        except Exception as e:
            if isinstance(e, NETWORK_ERRORS):
                raise
            logger.warning(f"[导航解析] {url} 请求失败: {describe_error(e)}")
        return collected

    async def _find_jm_links(self, session_factory) -> dict:
        """Collect JM comic site links and app download link using given session factory."""
        nav_urls = ("https://jmcomicmi.net/", "https://jmcomicvv.site/")
        collected: dict = {"sites": [], "app": None}
        async with session_factory() as session:
            for url in nav_urls:
                try:
                    async with session.get(
                        url, headers=self.headers, timeout=10, allow_redirects=True
                    ) as response:
                        if response.status != 200:
                            continue
                        if str(response.url) != url:
                            logger.debug(f"[JM] {url} 重定向至 {response.url}")
                        text = await self._get_text(response)
                    soup = BeautifulSoup(text, "lxml")
                    for cls in ("china", "first_line", "second_line"):
                        div = soup.find("div", class_=cls)
                        if div:
                            for span in div.find_all("span"):
                                site = span.get_text(strip=True)
                                if site and site not in collected["sites"]:
                                    collected["sites"].append(site)
                    app_div = soup.find("div", class_="app")
                    if app_div:
                        spans = [
                            span.get_text(strip=True)
                            for span in app_div.find_all("span")
                        ]
                        if spans:
                            collected["app"] = spans[0]
                    if collected["sites"] or collected["app"]:
                        return collected
                except (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError):
                    raise
                except Exception:
                    continue
        return collected

    @filter.command("jm", alias={"禁漫天堂"})
    async def jm_command(self, event: AstrMessageEvent):
        """获取禁漫天堂的网址和APP下载地址"""
        try:
            links = await self._find_jm_links(
                self.session_pool.factory("anon", use_proxy=True)
            )
        except (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError):
            logger.warning("[JM] 代理连接失败，回退直连获取网址...")
            links = await self._find_jm_links(
                self.session_pool.factory("anon", use_proxy=False)
            )
        sites = links.get("sites") or []
        app = links.get("app")
        if sites or app:
            parts = ["📖 成功找到禁漫天堂最新网址："]
            if sites:
                parts.append(random.choice(sites))
            if app:
                parts.append(f"📱 APP下载：{app}")
            yield event.plain_result("\n".join(parts))
        else:
            yield event.plain_result("❌ 抱歉，禁漫天堂导航站目前无法访问。")

    @filter.command("sis", alias={"第一会所"})
    async def sis_command(self, event: AstrMessageEvent):
        """获取第一会所的网址"""
        target_navs = ["http://sis001dz.org/", "http://www.sis001home.com/"]
        try:
            links = await self._collect_nav_links(
                target_navs, re.compile(r"地址一"), "[SIS] "
            )
        except Exception as e:
            logger.warning(f"[SIS] 导航站解析异常: {describe_error(e)}")
            links = []
        if links:
            link = random.choice(links)
            yield event.plain_result(f"🔞 成功找到第一会所最新网址：\n{link}")
        else:
            yield event.plain_result("❌ 抱歉，第一会所导航站目前无法访问。")

    @filter.command("01bz", alias={"第一版主"})
    async def dybz_command(self, event: AstrMessageEvent):
        """获取第一版主的网址"""
        target_navs = ["https://www.龙腾小说.com/", "http://01bz.cc/"]
        try:
            links = await self._collect_nav_links(
                target_navs, re.compile(r"最新线路"), "[01BZ] "
            )
        except Exception as e:
            logger.warning(f"[01BZ] 导航站解析异常: {describe_error(e)}")
            links = []
        if links:
            link = random.choice(links)
            yield event.plain_result(f"📚 成功找到第一版主最新网址：\n{link}")
        else:
            yield event.plain_result("❌ 抱歉，第一版主导航站目前无法访问。")

    @filter.command("uaa", alias={"有爱爱"})
    async def uaa_command(self, event: AstrMessageEvent):
        """获取有爱爱的网址"""
        has_proxy = self.session_pool.has_proxy
        try:
            links = await run_with_fallback(
                self._find_uaa_links,
                self.session_pool.factory("anon", use_proxy=True),
                self.session_pool.factory("anon", use_proxy=False)
                if has_proxy
                else None,
                log_label="[UAA] ",
            )
        except Exception as e:
            logger.warning(f"[UAA] 导航站解析异常: {describe_error(e)}")
            links = []
        if links:
            link = random.choice(links)
            yield event.plain_result(f"💕 成功找到有爱爱最新网址：\n{link}")
        else:
            yield event.plain_result("❌ 抱歉，有爱爱导航站目前无法访问。")

    async def terminate(self):
        await self.site_monitor.stop()
        await self.session_pool.close()
        logger.debug("搜书吧链接获取插件已卸载")
