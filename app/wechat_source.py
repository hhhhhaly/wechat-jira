"""Boundary for a real personal-WeChat connector.

The connector is intentionally not implemented here: WeChat 4.1.13.58
compatibility must be proven with a test account before choosing Hook, UI
Automation, or another adapter. Any connector only needs to call the local
HTTP endpoint with the MessageIn schema.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from .schemas import MessageIn


class PersonalWeChatSource(ABC):
    @abstractmethod
    async def scan_groups(self) -> list[dict]:
        """Return visible groups for startup selection."""

    @abstractmethod
    async def scan_members(self, group_id: str) -> list[dict]:
        """Return members for manual customer/internal marking."""

    @abstractmethod
    async def watch_text_messages(self, group_ids: set[str]) -> AsyncIterator[MessageIn]:
        """Yield new text messages from selected groups."""

    async def recover_since(self, group_ids: set[str], since: str) -> AsyncIterator[MessageIn]:
        """Optional restart recovery; adapters may raise if history is unavailable."""
        if False:
            yield MessageIn  # pragma: no cover
        raise NotImplementedError("当前微信适配器不提供历史补抓能力")
