import aiohttp
from astrbot.api import logger

from .cache import UserSearchCache, ActiveSelectionStore, SsbSearchItem, SsbAttachment
from .http_session import NETWORK_ERRORS, ProxyError
from .search_service import SearchService
from .download_service import SsbDownloadService, SsbShellChallenge


class SsbFlow:
    def __init__(
        self,
        search_service: SearchService,
        download_service: SsbDownloadService,
        cache: UserSearchCache,
        target_domains: list[str],
        session_factory,
        direct_session_factory,
        selections: ActiveSelectionStore,
    ):
        self.search_service = search_service
        self.download_service = download_service
        self.cache = cache
        self.selections = selections
        self.target_domains = target_domains
        self.session_factory = session_factory
        self.direct_session_factory = direct_session_factory

    def _get_user_id(self, event) -> str:
        return str(event.get_sender_id())

    def _has_proxy(self) -> bool:
        return bool(getattr(self.session_factory, "proxy_url", "") or "")

    def _is_index_arg(self, arg: str) -> bool:
        return arg.isdigit()

    def _is_url_arg(self, arg: str) -> bool:
        return arg.startswith("http://") or arg.startswith("https://")

    async def _send_plain_immediately(self, event, text: str):
        await event.send(event.plain_result(text))

    async def _exec_ssb_search(self, keyword: str):
        """Execute ssb_search with direct-first, proxy fallback + cache refresh.

        刷新触发两类：
        - 网络层异常（NETWORK_ERRORS）：沿用旧逻辑；
        - 登录/搜索页判定旧网址可能失效（404 登录页等）：刷新后重试一次。
        stale 标记随本次 ssb_search 返回值传递，不读共享字段
        （SearchService 被搜索与下载并发共用，共享标记会被覆盖）。
        对外仍返回 3 元组，内部第 4 个元素仅用于刷新判定。
        """
        for attempt in range(2):
            try:
                try:
                    async with self.direct_session_factory() as session:
                        result = await self.search_service.ssb_search(
                            session, keyword, self.target_domains
                        )
                        if (
                            result[1] != SearchService.SSB_URL_NOT_FOUND_MESSAGE
                            or not self._has_proxy()
                        ):
                            if (
                                not result[0]
                                and attempt == 0
                                and len(result) > 3
                                and result[3]
                            ):
                                logger.warning(
                                    "[SSB] 登录/搜索页异常疑似网址变更，刷新缓存后重试..."
                                )
                                self.search_service.url_resolver.invalidate_ssb_url_cache()
                                continue
                            return result[0], result[1], result[2]
                        logger.warning("[SSB] 直连未找到有效网址，回退代理搜索...")
                except NETWORK_ERRORS:
                    if not self._has_proxy():
                        raise
                    logger.warning("[SSB] 直连搜索失败，回退代理搜索...")
                async with self.session_factory() as session:
                    result = await self.search_service.ssb_search(
                        session, keyword, self.target_domains
                    )
                    if (
                        not result[0]
                        and attempt == 0
                        and len(result) > 3
                        and result[3]
                    ):
                        logger.warning(
                            "[SSB] 登录/搜索页异常疑似网址变更，刷新缓存后重试..."
                        )
                        self.search_service.url_resolver.invalidate_ssb_url_cache()
                        continue
                    return result[0], result[1], result[2]
            except NETWORK_ERRORS as e:
                if attempt == 0:
                    logger.warning(
                        f"[SSB] 请求失败({e})，可能网址已变更，尝试刷新缓存..."
                    )
                    self.search_service.url_resolver.invalidate_ssb_url_cache()
                    continue
                raise

    async def _exec_find_ssb_url(self):
        """Execute find_ssb_latest_url with proxy fallback. Returns url or None."""
        try:
            async with self.session_factory() as session:
                return await self.search_service.find_ssb_latest_url(
                    session, self.target_domains, force_refresh=True
                )
        except ProxyError:
            logger.warning("[SSB] 代理连接失败，回退直连获取网址...")
            async with aiohttp.ClientSession() as session:
                return await self.search_service.find_ssb_latest_url(
                    session, self.target_domains, force_refresh=True
                )

    async def _exec_post_selection(self, session, event, post, user_id, progress_sent):
        """Run post-selection logic with a given session. Returns list of results."""
        results = []
        base_url = self.download_service.url_resolver.normalize_base_url(post.link)
        ok, msg = await self.download_service.ensure_login(session, base_url)
        logger.debug(f"[SSB 登录] {msg}")
        if not ok:
            return [event.plain_result(f"❌ {msg}")]

        attachments, fail_reason = await self.download_service.fetch_post_attachments(
            session, post.link
        )
        if not attachments:
            if fail_reason:
                icon = "💰" if fail_reason.startswith("该帖子为悬赏帖") else "❌"
                return [event.plain_result(f"{icon} {fail_reason}")]
            return [event.plain_result("❌ 未解析到附件")]

        if len(attachments) == 1:
            if not progress_sent[0]:
                progress_sent[0] = True
                head = "检测到 1 个附件"
                if fail_reason:
                    head = f"💰 {head}（{fail_reason}）"
                await self._send_plain_immediately(event, f"{head}，开始下载...")
            download_results = await self._download_and_send(
                event, session, attachments[0]
            )
            results.extend(download_results)
            return results

        self.selections.set(user_id, "ssb", post, attachments)
        lines = []
        for idx, att in enumerate(attachments, 1):
            lines.append(f"【{idx}】{att.name}")
        tips = "\n".join(lines)
        head = "检测到多个附件"
        if fail_reason:
            head = f"💰 {head}（{fail_reason}）"
        return [
            event.plain_result(
                f"{head}，请发送 /下书 序号 下载对应文件，"
                "或 /下书 0 下载全部：\n" + tips
            )
        ]

    async def _handle_search(self, event, keyword: str):
        if not self.search_service.check_ssb_rate_limit(40):
            yield event.plain_result("搜书吧在 40 秒内只能进行一次搜索")
            return

        yield event.plain_result(f"🔍 正在搜书吧搜索: {keyword}...")
        ok, message, items = await self._exec_ssb_search(keyword)
        is_admin = event.is_admin()
        if ok and self.search_service.is_download_allowed(
            self._get_user_id(event), is_admin
        ) and self.search_service.check_group_level(event, is_admin)[0]:
            message = self.search_service._append_search_result_tip(message, "ssb")
        yield event.plain_result(message)
        if not ok:
            return
        user_id = self._get_user_id(event)
        self.cache.set_search_items(user_id, items)
        logger.debug(f"[SSB 缓存] 用户 {user_id} 缓存搜索结果 {len(items)} 条")

    async def _handle_post_selection(
        self, event, index: int, post: SsbSearchItem | None = None
    ):
        if not self.search_service.is_download_allowed(
            self._get_user_id(event), event.is_admin()
        ):
            yield event.plain_result("你没有下载权限")
            return
        ok_level, cur_level, need_level = self.search_service.check_group_level(
            event, event.is_admin()
        )
        if not ok_level:
            yield event.plain_result(
                f"下载需群等级≥{need_level}级，你当前{cur_level}级，暂无下载权限"
            )
            return
        user_id = self._get_user_id(event)
        if post is None:
            items = self.cache.get_search_items(user_id)
            if not items:
                yield event.plain_result(
                    "未找到可用的搜索结果，请先执行一次 /ssb 关键词 搜索。"
                )
                return
            if index < 1 or index > len(items):
                yield event.plain_result("选择序号超出范围，请重新选择。")
                return
            post = items[index - 1]
        logger.debug(f"[SSB 选择] 用户 {user_id} 选择帖子: {post.title} {post.link}")
        results, err = await self._exec_post_selection_with_fallback(
            event, post, user_id
        )
        if err is not None:
            yield event.plain_result(err)
            return
        for result in results:
            yield result

    async def _exec_post_selection_with_fallback(self, event, post, user_id):
        """直连优先，异常回退代理。返回 (results, None) 或 (None, 错误文案)。"""
        shell_on_direct = False
        progress_sent = [False]
        try:
            async with self.direct_session_factory() as session:
                return (
                    await self._exec_post_selection(
                        session, event, post, user_id, progress_sent
                    ),
                    None,
                )
        except SsbShellChallenge:
            shell_on_direct = True
        except NETWORK_ERRORS:
            shell_on_direct = False
        if not self._has_proxy():
            if shell_on_direct:
                return None, "❌ 被站点拦截，无法解析出附件"
            raise
        logger.warning(
            "[SSB] 直连%s，回退代理获取帖子信息...",
            "被 JS 验证拦截" if shell_on_direct else "网络异常",
        )
        try:
            async with self.session_factory() as session:
                return (
                    await self._exec_post_selection(
                        session, event, post, user_id, progress_sent
                    ),
                    None,
                )
        except SsbShellChallenge:
            return None, "❌ 被站点拦截，无法解析出附件"

    async def _exec_attachment_selection(
        self, session, event, index, user_id, attachments, progress_sent
    ):
        """Run attachment-selection logic with a given session. Returns list of results."""
        results = []
        if attachments:
            base_url = self.download_service.url_resolver.normalize_base_url(
                attachments[0].post_url or attachments[0].url
            )
            ok, msg = await self.download_service.ensure_login(session, base_url)
            logger.debug(f"[SSB 登录] {msg}")
            if not ok:
                self.selections.clear(user_id)
                return [event.plain_result(f"❌ {msg}")]
        if index == 0:
            if not progress_sent[0]:
                progress_sent[0] = True
                await self._send_plain_immediately(
                    event, f"开始下载全部附件，共 {len(attachments)} 个..."
                )
            for att in attachments:
                download_results = await self._download_and_send(event, session, att)
                results.extend(download_results)
            self.selections.clear(user_id)
            return results

        if index < 1 or index > len(attachments):
            return [event.plain_result("附件序号超出范围，请重新选择。")]

        att = attachments[index - 1]
        download_results = await self._download_and_send(event, session, att)
        results.extend(download_results)
        self.selections.clear(user_id)
        return results

    async def _handle_attachment_selection(self, event, index: int):
        if not self.search_service.is_download_allowed(
            self._get_user_id(event), event.is_admin()
        ):
            yield event.plain_result("你没有下载权限")
            return
        ok_level, cur_level, need_level = self.search_service.check_group_level(
            event, event.is_admin()
        )
        if not ok_level:
            yield event.plain_result(
                f"下载需群等级≥{need_level}级，你当前{cur_level}级，暂无下载权限"
            )
            return
        user_id = self._get_user_id(event)
        selection = self.selections.get(user_id)
        attachments = selection.attachments if selection else []
        if not attachments:
            yield event.plain_result(
                "当前没有待选附件：请先用 /sxsy 序号 或 /ssb 序号 选择帖子。"
            )
            return

        progress_sent = [False]
        try:
            async with self.direct_session_factory() as session:
                results = await self._exec_attachment_selection(
                    session, event, index, user_id, attachments, progress_sent
                )
        except SsbShellChallenge:
            if not self._has_proxy():
                yield event.plain_result("❌ 被站点拦截，无法下载附件")
                return
            logger.warning("[SSB] 直连被 JS 验证拦截，回退代理下载附件...")
            try:
                async with self.session_factory() as session:
                    results = await self._exec_attachment_selection(
                        session, event, index, user_id, attachments, progress_sent
                    )
            except SsbShellChallenge:
                yield event.plain_result("❌ 被站点拦截，无法下载附件")
                return
        except NETWORK_ERRORS:
            if not self._has_proxy():
                raise
            logger.warning("[SSB] 直连网络异常，回退代理下载附件...")
            async with self.session_factory() as session:
                results = await self._exec_attachment_selection(
                    session, event, index, user_id, attachments, progress_sent
                )
        for result in results:
            yield result

    async def _download_and_send(
        self, event, session: aiohttp.ClientSession, att: SsbAttachment
    ) -> list:
        (
            ok,
            msg,
            file_path,
            spent_coin,
            remain_after,
        ) = await self.download_service.download_attachment(
            session, att, self._get_user_id(event), event.is_admin()
        )
        if not ok:
            msg_text = str(msg)
            if "购买失败：" in msg_text:
                msg_text = msg_text[msg_text.find("购买失败：") :]
                return [event.plain_result(f"❌ {att.name} {msg_text}")]
            return [event.plain_result(f"❌ {att.name} 下载失败：{msg}")]
        tip = ""
        user_limit = self.download_service._get_user_coin_limit()
        if (not event.is_admin()) and user_limit > 0:
            remain_show = remain_after if remain_after is not None else user_limit
            tip = f"（本次下载花费 {spent_coin} 银币，今日还可花费 {remain_show} 银币）"
        return await self.download_service.send_downloaded_file(
            event, att.name, file_path, tip
        )

    async def handle_attachment_selection(self, event, index: int):
        """供 /下书 调用：按序号下载待选附件。"""
        async for result in self._handle_attachment_selection(event, index):
            yield result

    async def handle(self, event, arg: str | None):
        if not arg:
            link_url = await self._exec_find_ssb_url()
            if link_url:
                yield event.plain_result(f"📖 成功找到搜书吧最新网址：\n{link_url}")
                return
            yield event.plain_result(
                "❌ 抱歉，所有导航网站均无法访问或未找到可用链接。"
            )
            return

        arg = arg.strip()
        if self._is_url_arg(arg):
            # 直接用 URL 走附件下载流程
            post = SsbSearchItem(title="直接链接", link=arg, time_text="")
            async for result in self._handle_post_selection(event, 1, post=post):
                yield result
            return

        if self._is_index_arg(arg):
            index = int(arg)
            async for result in self._handle_post_selection(event, index):
                yield result
            return

        async for result in self._handle_search(event, arg):
            yield result
