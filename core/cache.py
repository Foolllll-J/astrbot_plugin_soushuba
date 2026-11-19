from dataclasses import dataclass, field
from typing import List, Optional
import time


@dataclass
class SsbSearchItem:
    title: str
    link: str
    time_text: str = "未知"


@dataclass
class SsbAttachment:
    name: str
    url: str
    aid: str | None = None
    pay_url: str | None = None
    download_url: str | None = None
    post_url: str | None = None
    is_image: bool = False


@dataclass
class UserSearchState:
    search_items: List[SsbSearchItem] = field(default_factory=list)
    updated_at: float = field(default_factory=lambda: time.time())


class UserSearchCache:
    def __init__(self, ttl_seconds: int = 1800):
        self._ttl_seconds = ttl_seconds
        self._data: dict[str, UserSearchState] = {}

    def _is_expired(self, state: UserSearchState) -> bool:
        return (time.time() - state.updated_at) > self._ttl_seconds

    def _get_state(self, user_id: str) -> UserSearchState:
        state = self._data.get(user_id)
        if state and self._is_expired(state):
            self._data.pop(user_id, None)
            state = None
        if not state:
            state = UserSearchState()
            self._data[user_id] = state
        return state

    def set_search_items(self, user_id: str, items: List[SsbSearchItem]) -> None:
        state = self._get_state(user_id)
        state.search_items = items
        state.updated_at = time.time()

    def get_search_items(self, user_id: str) -> List[SsbSearchItem]:
        state = self._get_state(user_id)
        return state.search_items


@dataclass
class ActiveSelection:
    """最近一次列出待选附件的帖子。"""

    site_key: str
    post: Optional[SsbSearchItem]
    attachments: List[SsbAttachment]
    updated_at: float = field(default_factory=lambda: time.time())


class ActiveSelectionStore:
    """两站共用的待选附件槽位：新记录覆盖旧记录，「最新」由写入顺序决定。"""

    def __init__(self, ttl_seconds: int = 1800):
        self._ttl_seconds = ttl_seconds
        self._data: dict[str, ActiveSelection] = {}

    def set(
        self,
        user_id: str,
        site_key: str,
        post: Optional[SsbSearchItem],
        attachments: List[SsbAttachment],
    ) -> None:
        self._data[user_id] = ActiveSelection(
            site_key=site_key,
            post=post,
            attachments=attachments,
        )

    def get(self, user_id: str) -> Optional[ActiveSelection]:
        selection = self._data.get(user_id)
        if not selection:
            return None
        if (time.time() - selection.updated_at) > self._ttl_seconds:
            self._data.pop(user_id, None)
            return None
        return selection

    def clear(self, user_id: str) -> None:
        self._data.pop(user_id, None)
