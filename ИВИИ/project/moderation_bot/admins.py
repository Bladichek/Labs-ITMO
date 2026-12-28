"""Проверка прав администратора и список получателей карточек."""

from __future__ import annotations

import logging
import time

from telegram import Bot
from telegram.error import TelegramError

from .config import Settings
from .runtime import RuntimeState

logger = logging.getLogger(__name__)


class AdminRegistry:
    """Статические ADMIN_IDS + администраторы канала/обсуждения с кэшем."""

    def __init__(self, settings: Settings, *, cache_ttl: float = 300.0) -> None:
        self._settings = settings
        self._static = frozenset(settings.admin_ids)
        self._dynamic: frozenset[int] = frozenset()
        self._refreshed_at = 0.0
        self._cache_ttl = cache_ttl

    async def get_admin_ids(
        self,
        bot: Bot,
        state: RuntimeState,
        *,
        force: bool = False,
    ) -> frozenset[int]:
        now = time.monotonic()
        if (
            not force
            and self._refreshed_at > 0
            and now - self._refreshed_at < self._cache_ttl
        ):
            return self._static | self._dynamic

        refs: list[int | str] = []
        if state.channel_id is not None:
            refs.append(state.channel_id)
        elif self._settings.channel_id is not None:
            refs.append(self._settings.channel_id)
        if state.discussion_chat_id is not None:
            refs.append(state.discussion_chat_id)
        elif self._settings.discussion_chat_id is not None:
            refs.append(self._settings.discussion_chat_id)

        unique_refs: list[int | str] = []
        for ref in refs:
            if ref not in unique_refs:
                unique_refs.append(ref)

        discovered: set[int] = set()
        for ref in unique_refs:
            try:
                members = await bot.get_chat_administrators(chat_id=ref)
            except TelegramError as exc:
                logger.warning("Не удалось получить администраторов чата %s: %s", ref, exc)
                continue
            for member in members:
                user = getattr(member, "user", None)
                if user is not None and not getattr(user, "is_bot", False):
                    discovered.add(int(user.id))

        self._dynamic = frozenset(discovered)
        self._refreshed_at = now
        return self._static | self._dynamic

    async def is_admin(
        self,
        bot: Bot,
        state: RuntimeState,
        user_id: int,
    ) -> bool:
        if user_id in self._static:
            return True
        ids = await self.get_admin_ids(bot, state)
        return user_id in ids
