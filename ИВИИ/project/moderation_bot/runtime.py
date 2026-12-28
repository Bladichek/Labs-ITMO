"""Состояние, определяемое во время работы бота."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Settings


@dataclass(slots=True)
class RuntimeState:
    """Числовые ID канала и группы обсуждения.

    В .env можно указать @username. Тогда окончательный числовой ID будет
    получен через getChat при старте или при первом обновлении от Telegram.
    """

    channel_id: int | None = None
    discussion_chat_id: int | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> RuntimeState:
        return cls(
            channel_id=settings.channel_id if isinstance(settings.channel_id, int) else None,
            discussion_chat_id=(
                settings.discussion_chat_id
                if isinstance(settings.discussion_chat_id, int)
                else None
            ),
        )
