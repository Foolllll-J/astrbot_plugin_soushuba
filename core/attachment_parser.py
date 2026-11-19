"""把帖子页中的附件链接还原为附件实体。

Discuz 中同一附件以多种形态重复出现：

- 正文内联图片：``<img file="...">`` 位于 ``<ignore_js_op>`` 内，
  其下载链接文字固定为「下载附件」，不含文件名
- 悬浮提示：``<div id="aimg_{aid}_menu">`` 内的 ``<strong>`` 为真实文件名
- 附件列表：``<span id="attach_{aid}">`` 内的 ``<a>`` 文字为文件名
- 付费附件：``mod=misc&action=attachpay``

解析时先按 aid 建立证据索引，再据此判定可下载附件。
"""

import base64
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from astrbot.api import logger
from bs4 import BeautifulSoup

from .cache import SsbAttachment

# 通用操作标签，不代表文件身份
GENERIC_LABELS = {
    "下载附件",
    "下载",
    "点击下载",
    "附件",
    "购买",
    "[购买]",
    "记录",
    "[记录]",
    "查看附件",
}

LIST_CLASSES = {"tattl", "attnm", "pattl", "attachlist"}

EXT_RE = re.compile(r"\.([A-Za-z0-9]{1,8})$")
SIZE_SUFFIX_RE = re.compile(r"\s*\(\s*[\d.]+\s*[KMGT]?B\s*,[^)]*\)\s*$", re.I)
AID_SPAN_RE = re.compile(r"^attach_(\d+)$")
AIMG_MENU_RE = re.compile(r"^aimg_(\d+)_menu$")

CONTENT_TYPE_EXTS = {
    "application/epub+zip": "epub",
    "application/pdf": "pdf",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/x-rar-compressed": "rar",
    "application/vnd.rar": "rar",
    "application/x-7z-compressed": "7z",
    "application/x-tar": "tar",
    "text/plain": "txt",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/svg+xml": "svg",
}


@dataclass
class _Entry:
    key: str
    aid: Optional[str]
    order: int
    url: str
    pay_url: Optional[str] = None
    download_url: Optional[str] = None
    names: list[tuple[int, str]] = field(default_factory=list)
    inline_image: bool = False
    in_list: bool = False

    def add_name(self, name: Optional[str], priority: int) -> None:
        cleaned = clean_filename(name)
        if cleaned:
            self.names.append((priority, cleaned))

    @property
    def name(self) -> str:
        if not self.names:
            return f"attachment_{self.aid}" if self.aid else "attachment"
        priority, value = max(self.names, key=lambda item: (item[0], len(item[1])))
        return value

    @property
    def is_image(self) -> bool:
        # 仅认可正文内联的确证；后缀为 .jpg 不足以判定为插图
        if self.inline_image:
            return True
        return bool(self.download_url and "nothumb=yes" in self.download_url.lower())


def normalize_aid(raw: Optional[str]) -> Optional[str]:
    """归一 aid 形态：数字原样返回，base64 形态取解码后首段数字。"""
    if not raw:
        return None
    value = unquote(str(raw)).strip()
    if not value:
        return None
    if value.isdigit():
        return value
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.b64decode(padded, validate=False).decode("ascii", "ignore")
    except (ValueError, UnicodeDecodeError):
        return value
    head = decoded.split("|")[0].strip()
    return head if head.isdigit() else value


def extension_of(name: Optional[str]) -> str:
    match = EXT_RE.search((name or "").strip())
    return match.group(1).lower() if match else ""


def extension_from_content_type(content_type: Optional[str]) -> str:
    main = (content_type or "").split(";")[0].strip().lower()
    if main in CONTENT_TYPE_EXTS:
        return CONTENT_TYPE_EXTS[main]
    if main.startswith("image/"):
        return main.split("/", 1)[1]
    return ""


def extension_from_url(url: Optional[str]) -> str:
    path = unquote(urlparse(url or "").path)
    return extension_of(path.rsplit("/", 1)[-1])


def clean_filename(text: Optional[str]) -> str:
    value = (text or "").strip()
    return SIZE_SUFFIX_RE.sub("", value).strip()


def is_blocked(name: Optional[str], block_exts: Iterable[str]) -> bool:
    exts = {str(ext).strip().lstrip(".").lower() for ext in block_exts or ()}
    if not exts:
        return False
    ext = extension_of(name)
    return bool(ext and ext in exts)


def _name_priority_for_link(anchor_text: str, in_list: bool) -> int:
    if anchor_text in GENERIC_LABELS:
        return 0
    return 4 if in_list else 1


def _ancestor_in_list(anchor) -> bool:
    for parent in anchor.parents:
        classes = parent.get("class") or []
        if any(str(item) in LIST_CLASSES for item in classes):
            return True
        if AID_SPAN_RE.match(str(parent.get("id") or "")):
            return True
    return False


def _index_aid_evidence(soup) -> tuple[dict[str, list[tuple[int, str]]], set[str], set[str]]:
    """返回 (aid 到候选文件名, 附件列表中的 aid, 内联图片的 aid)。"""
    names: dict[str, list[tuple[int, str]]] = {}
    listed: set[str] = set()
    inline: set[str] = set()

    for span in soup.find_all("span", id=AID_SPAN_RE):
        aid = AID_SPAN_RE.match(str(span.get("id"))).group(1)
        listed.add(aid)
        anchor = span.find("a")
        if anchor:
            names.setdefault(aid, []).append((4, anchor.get_text(strip=True)))

    for menu in soup.find_all("div", id=AIMG_MENU_RE):
        aid = AIMG_MENU_RE.match(str(menu.get("id"))).group(1)
        strong = menu.find("strong")
        if strong:
            names.setdefault(aid, []).append((3, strong.get_text(strip=True)))
        inline.add(aid)

    for img in soup.find_all("img"):
        path = str(img.get("file") or img.get("zoomfile") or "").strip()
        if not path:
            continue
        holder = img.find_parent("ignore_js_op") or img.parent
        aid = None
        if holder is not None:
            for div in holder.find_all("div", id=AIMG_MENU_RE):
                aid = AIMG_MENU_RE.match(str(div.get("id"))).group(1)
                break
        if not aid:
            continue
        if "zoom" in (img.get("class") or []) or "inpost" in img.attrs:
            inline.add(aid)
        basename = unquote(path.rsplit("/", 1)[-1])
        if extension_of(basename):
            names.setdefault(aid, []).append((2, basename))

    return names, listed, inline


def _merge_link(entries: dict[str, _Entry], order: int, anchor, final_url: str):
    href = str(anchor.get("href") or "").strip()
    onclick = str(anchor.get("onclick") or "").strip()
    if (not href or href.startswith(("javascript:", "#"))) and onclick:
        match = re.search(r"showWindow\([^,]+,\s*'([^']+)'", onclick)
        if match:
            href = match.group(1).strip()
    if not href:
        return

    is_pay = "mod=misc" in href and "action=attachpay" in href
    is_download = "mod=attachment" in href or "attachment.php" in href
    if not is_pay and not is_download:
        return

    full_url = urljoin(final_url, href)
    query = parse_qs(urlparse(full_url).query)
    aid = normalize_aid((query.get("aid") or [None])[0])
    key = f"aid:{aid}" if aid else f"url:{full_url}"

    entry = entries.get(key)
    if entry is None:
        entry = _Entry(key=key, aid=aid, order=order, url=full_url)
        entries[key] = entry

    if is_pay:
        entry.pay_url = entry.pay_url or full_url
        entry.in_list = True
    if is_download:
        entry.download_url = entry.download_url or full_url

    in_list = _ancestor_in_list(anchor)
    entry.in_list = entry.in_list or in_list
    anchor_text = anchor.get_text(strip=True)
    entry.add_name(anchor_text, _name_priority_for_link(anchor_text, in_list))


def _regex_fallback(entries: dict[str, _Entry], html: str, final_url: str) -> None:
    for match in re.finditer(
        r'href=["\']([^"\']*action=attachpay[^"\']*)["\'][^>]*>([^<]+)</a>',
        html,
        re.I,
    ):
        href = match.group(1).strip()
        label = clean_filename(match.group(2))
        if not label or label in GENERIC_LABELS:
            continue
        full_url = urljoin(final_url, href)
        query = parse_qs(urlparse(full_url).query)
        aid = normalize_aid((query.get("aid") or [None])[0])
        key = f"aid:{aid}" if aid else f"url:{full_url}"
        if key in entries:
            continue
        entry = _Entry(key=key, aid=aid, order=len(entries), url=full_url)
        entry.pay_url = full_url
        entry.in_list = True
        entry.add_name(label, 4)
        entries[key] = entry


def parse_post_attachments(
    html: str,
    final_url: str,
    block_exts: Iterable[str] = (),
    site: str = "",
) -> List[SsbAttachment]:
    """解析帖子页附件：按 aid 合并，排除正文内联图，按后缀过滤。"""
    soup = BeautifulSoup(html, "lxml")
    names, listed, inline = _index_aid_evidence(soup)

    entries: dict[str, _Entry] = {}
    for order, anchor in enumerate(soup.find_all("a")):
        _merge_link(entries, order, anchor, final_url)
    if not entries and "action=attachpay" in html:
        _regex_fallback(entries, html, final_url)

    for aid, candidates in names.items():
        for priority, value in candidates:
            for entry in entries.values():
                if entry.aid == aid:
                    entry.add_name(value, priority)
    for aid in listed:
        for entry in entries.values():
            if entry.aid == aid:
                entry.in_list = True
    for aid in inline:
        for entry in entries.values():
            if entry.aid == aid:
                entry.inline_image = True

    ordered = sorted(entries.values(), key=lambda item: item.order)
    files = [item for item in ordered if not (item.is_image and not item.in_list)]
    skipped_inline = len(ordered) - len(files)
    if not files:
        # 帖子仅有内联图片时，退回按附件处理
        files = ordered
        skipped_inline = 0

    blocked_aids = {
        item.aid for item in files if item.aid and is_blocked(item.name, block_exts)
    }
    result: List[SsbAttachment] = []
    for item in files:
        if is_blocked(item.name, block_exts) or (
            item.aid and item.aid in blocked_aids
        ):
            logger.debug(f"[{site or '附件'} 解析] 按后缀过滤附件: {item.name}")
            continue
        result.append(
            SsbAttachment(
                name=item.name,
                url=item.download_url or item.pay_url or item.url,
                aid=item.aid,
                pay_url=item.pay_url,
                download_url=item.download_url,
                post_url=final_url,
                is_image=item.is_image,
            )
        )

    logger.debug(
        f"[{site or '附件'} 解析] total={len(ordered)}, "
        f"skipped_inline_images={skipped_inline}, kept={len(result)}"
    )
    return result
