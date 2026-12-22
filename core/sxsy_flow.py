import asyncio

import aiohttp
from astrbot.api import logger

from .cache import UserSearchCache, ActiveSelectionStore, SsbSearchItem, SsbAttachment
from .http_session import NETWORK_ERRORS, run_with_fallback, describe_error
from .search_service import SearchService
from .download_service import SsbDownloadService


class SxsyFlow:
    def __init__(
        self,
        search_service: SearchService,
        download_service: SsbDownloadService,
        cache: UserSearchCache,
        session_pool,
        selections: ActiveSelectionStore,
        identity: str = "sxsy",
    ):
        self.search_service = search_service
        self.download_service = download_service
        self.cache = cache
        self.selections = selections
        self.session_pool = session_pool
        self.identity = identity

    def _get_user_id(self, event) -> str:
        return str(event.get_sender_id())

    def _has_proxy(self) -> bool:
        return self.session_pool.has_proxy

    def _anon_factory(self, use_proxy: bool = False):
        return self.session_pool.factory("anon", use_proxy=use_proxy)

    def _account_factory(self, use_proxy: bool = False):
        return self.session_pool.factory(self.identity, use_proxy=use_proxy)

    def _is_index_arg(self, arg: str) -> bool:
        return arg.isdigit()

    def _is_url_arg(self, arg: str) -> bool:
        return arg.startswith("http://") or arg.startswith("https://")

    async def _send_plain_immediately(self, event, text: str):
        await event.send(event.plain_result(text))

    async def _search_body(self, keyword: str, base_url: str, use_proxy: bool):
        if use_proxy:
            attempts = None
            factory = self._account_factory(True)
        else:
            attempts = 1 if self._has_proxy() else None
            factory = self._account_factory(False)
        async with factory() as session:
            return await self.search_service.sxsy_search(
                session, keyword, base_url, max_attempts=attempts
            )

    def _search_failure(self):
        return (
            False,
            self.search_service._get_sxsy_failure_message("search_network_error"),
            [],
            False,
        )

    async def _search_after_network_error(self, exc, keyword: str, base_url: str):
        """直连网络异常：有代理则换代理重试，否则降级为错误文案。"""
        if not self._has_proxy():
            logger.error(f"[SXSY] 直连搜索异常: {describe_error(exc)}")
            return self._search_failure()
        logger.warning(f"[SXSY] 直连搜索失败({describe_error(exc)})，回退代理搜索...")
        try:
            return await self._search_body(keyword, base_url, use_proxy=True)
        except NETWORK_ERRORS as e:
            logger.error(f"[SXSY] 代理搜索同样失败: {describe_error(e)}")
            # 网络失败不代表地址失效，保留缓存
            return self._search_failure()

    async def _exec_sxsy_search(self, keyword: str):
        """直连优先，网络异常回退代理；网址疑似失效时清缓存重试一次。"""
        result = self._search_failure()
        for attempt in range(2):
            base_url = await self.search_service.resolve_nav_url(
                "sxsy",
                self._anon_factory(True),
                self._anon_factory(False),
            )
            if not base_url:
                return False, SearchService.SXSY_URL_NOT_FOUND_MESSAGE, []
            try:
                result = await self._search_body(keyword, base_url, use_proxy=False)
            except NETWORK_ERRORS as e:
                result = await self._search_after_network_error(e, keyword, base_url)
            ok, _, _, stale = result
            if ok or not stale or attempt:
                break
            if self.search_service.url_resolver.get_sxsy_search_base_url():
                # 配置地址唯一，清缓存后仍相同
                logger.debug("[SXSY] 使用配置地址，跳过清缓存重试")
                break
            logger.warning("[SXSY] 搜索疑似网址失效，清空网址缓存后重试...")
            self.search_service.url_resolver.invalidate_sxsy_url_cache()
        ok, message, items, _ = result
        return ok, message, items

    async def _handle_search(self, event, keyword: str):
        yield event.plain_result(f"🔍 正在尚香书苑搜索: {keyword}...")
        ok, message, items = await self._exec_sxsy_search(keyword)
        is_admin = event.is_admin()
        if ok and self.search_service.is_download_allowed(
            self._get_user_id(event), is_admin
        ) and self.search_service.check_group_level(event, is_admin)[0]:
            message = self.search_service._append_search_result_tip(message, "sxsy")
        yield event.plain_result(message)
        if not ok:
            return
        user_id = self._get_user_id(event)
        self.cache.set_search_items(user_id, items)
        logger.debug(f"[SXSY 缓存] 用户 {user_id} 缓存搜索结果 {len(items)} 条")

    async def _exec_post_selection(self, session, event, post, user_id, progress_sent):
        results = []
        attachments, reason = await self.download_service.fetch_sxsy_post_attachments(
            session, post.link
        )
        if not attachments and reason == "未解析到附件":
            await asyncio.sleep(2)
            (
                attachments,
                reason,
            ) = await self.download_service.fetch_sxsy_post_attachments(
                session, post.link
            )
        if not attachments:
            msg = reason or "未解析到附件，可能帖子无附件或 Cookie 已失效。"
            icon = "💰" if msg.startswith("该帖子为悬赏帖") else "❌"
            results.append(event.plain_result(f"{icon} {msg}"))
            return results

        if len(attachments) == 1:
            if not progress_sent[0]:
                progress_sent[0] = True
                head = "检测到 1 个附件"
                if reason:
                    head = f"💰 {head}（{reason}）"
                await self._send_plain_immediately(event, f"{head}，开始下载...")
            download_results = await self._download_and_send(
                event, session, attachments[0]
            )
            results.extend(download_results)
            return results

        self.selections.set(user_id, "sxsy", post, attachments)
        lines = []
        for idx, att in enumerate(attachments, 1):
            lines.append(f"【{idx}】{att.name}")
        tips = "\n".join(lines)
        head = "检测到多个附件"
        if reason:
            head = f"💰 {head}（{reason}）"
        return [
            event.plain_result(
                f"{head}，请发送 /下书 序号 下载对应文件，"
                "或 /下书 0 下载全部：\n" + tips
            )
        ]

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
                    "未找到可用的搜索结果，请先执行一次 /sxsy 关键词 搜索。"
                )
                return
            if index < 1 or index > len(items):
                yield event.plain_result("选择序号超出范围，请重新选择。")
                return
            post = items[index - 1]

        progress_sent = [False]
        results = await run_with_fallback(
            lambda session: self._exec_post_selection(
                session, event, post, user_id, progress_sent
            ),
            self._account_factory(False),
            self._account_factory(True) if self._has_proxy() else None,
            log_label="[SXSY 帖子] ",
        )
        for result in results:
            yield result

    async def _exec_attachment_selection(
        self, session, event, index, user_id, attachments, progress_sent
    ):
        results = []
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
        results = await run_with_fallback(
            lambda session: self._exec_attachment_selection(
                session, event, index, user_id, attachments, progress_sent
            ),
            self._account_factory(False),
            self._account_factory(True) if self._has_proxy() else None,
            log_label="[SXSY 下载] ",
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
        ) = await self.download_service.download_sxsy_attachment(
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
            tip = f"（本次下载花费 {spent_coin} 金钱，今日还可花费 {remain_show} 金钱）"
        return await self.download_service.send_downloaded_file(
            event, att.name, file_path, tip
        )

    async def handle_attachment_selection(self, event, index: int):
        """供 /下书 调用：按序号下载待选附件。"""
        async for result in self._handle_attachment_selection(event, index):
            yield result

    async def handle(self, event, arg: str):
        arg = arg.strip()
        if self._is_url_arg(arg):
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
