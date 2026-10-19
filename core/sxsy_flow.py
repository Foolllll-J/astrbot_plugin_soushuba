import asyncio

import aiohttp
from astrbot.api import logger

from .cache import UserSearchCache, SsbSearchItem, SsbAttachment
from .http_session import NETWORK_ERRORS
from .search_service import SearchService
from .download_service import SsbDownloadService


class SxsyFlow:
    def __init__(
        self,
        search_service: SearchService,
        download_service: SsbDownloadService,
        cache: UserSearchCache,
        session_factory,
        direct_session_factory,
    ):
        self.search_service = search_service
        self.download_service = download_service
        self.cache = cache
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

    async def _exec_sxsy_search(self, keyword: str):
        try:
            async with self.direct_session_factory() as session:
                return await self.search_service.sxsy_search(session, keyword)
        except NETWORK_ERRORS:
            if not self._has_proxy():
                raise
            logger.warning("[SXSY] 直连搜索失败，回退代理搜索...")
            async with self.session_factory() as session:
                return await self.search_service.sxsy_search(session, keyword)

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
                await self._send_plain_immediately(event, "检测到 1 个附件，开始下载...")
            download_results = await self._download_and_send(
                event, session, attachments[0]
            )
            results.extend(download_results)
            return results

        self.cache.set_pending_attachments(user_id, post, attachments)
        lines = []
        for idx, att in enumerate(attachments, 1):
            lines.append(f"【{idx}】{att.name}")
        tips = "\n".join(lines)
        return [
            event.plain_result(
                "检测到多个附件，请发送 /sxsy 序号 下载对应文件，"
                "或 /sxsy 0 下载全部：\n" + tips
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
        try:
            async with self.direct_session_factory() as session:
                results = await self._exec_post_selection(
                    session, event, post, user_id, progress_sent
                )
        except NETWORK_ERRORS:
            if not self._has_proxy():
                raise
            logger.warning("[SXSY] 直连获取帖子信息失败，回退代理...")
            async with self.session_factory() as session:
                results = await self._exec_post_selection(
                    session, event, post, user_id, progress_sent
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
            self.cache.clear_pending_attachments(user_id)
            return results

        if index < 1 or index > len(attachments):
            return [event.plain_result("附件序号超出范围，请重新选择。")]

        att = attachments[index - 1]
        download_results = await self._download_and_send(event, session, att)
        results.extend(download_results)
        self.cache.clear_pending_attachments(user_id)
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
        attachments = self.cache.get_pending_attachments(user_id)
        if not attachments:
            yield event.plain_result("当前没有待选择的附件，请先选择帖子。")
            return

        progress_sent = [False]
        try:
            async with self.direct_session_factory() as session:
                results = await self._exec_attachment_selection(
                    session, event, index, user_id, attachments, progress_sent
                )
        except NETWORK_ERRORS:
            if not self._has_proxy():
                raise
            logger.warning("[SXSY] 直连下载网络异常，回退代理下载附件...")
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

    async def handle(self, event, arg: str):
        arg = arg.strip()
        if self._is_url_arg(arg):
            post = SsbSearchItem(title="直接链接", link=arg, time_text="")
            async for result in self._handle_post_selection(event, 1, post=post):
                yield result
            return

        if self._is_index_arg(arg):
            index = int(arg)
            pending = self.cache.get_pending_attachments(self._get_user_id(event))
            if pending:
                async for result in self._handle_attachment_selection(event, index):
                    yield result
                return
            async for result in self._handle_post_selection(event, index):
                yield result
            return

        async for result in self._handle_search(event, arg):
            yield result
