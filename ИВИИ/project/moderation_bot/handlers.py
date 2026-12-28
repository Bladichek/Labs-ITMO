"""Обработчики Telegram-обновлений: команды, сообщения и inline-кнопки."""

from __future__ import annotations

import logging
import re
from html import escape
from typing import Any

from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .admins import AdminRegistry
from .config import Settings
from .keyboards import amnesty_keyboard
from .service import AmnestyOutcome, ModerationService
from .storage import JsonStorage, StorageError
from .texts import (
    ACTION_LABELS,
    active_warnings_text,
    amnesty_usage,
    help_text,
    history_text,
    history_usage,
    mention,
    status_text,
)

logger = logging.getLogger(__name__)

REVIEW_CALLBACK_RE = re.compile(r"^review:(skip|delete|warn):(\d+)$")
AMNESTY_CALLBACK_RE = re.compile(r"^amnesty:(\d+)$")


BOT_COMMANDS = [
    BotCommand("start", "Запуск бота"),
    BotCommand("help", "Справка"),
    BotCommand("history", "История модерации"),
    BotCommand("amnesty", "Амнистировать предупреждение"),
    BotCommand("status", "Статус пользователя"),
    BotCommand("unban", "Снять бан"),
]


class BotHandlers:
    def __init__(
        self,
        settings: Settings,
        storage: JsonStorage,
        service: ModerationService,
        admins: AdminRegistry,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.service = service
        self.admins = admins

    # ------------------------------------------------------------------
    # Вспомогательные методы
    # ------------------------------------------------------------------

    async def _is_admin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
        user = update.effective_user
        if user is None:
            return False
        return await self.admins.is_admin(context.bot, self.service.state, int(user.id))

    async def _require_admin(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> bool:
        if await self._is_admin(update, context):
            return True
        message = update.effective_message
        if message is not None:
            await message.reply_text("Команда доступна только администраторам канала.")
        return False

    @staticmethod
    async def _reply_html(message: Any, text: str, **kwargs: Any) -> None:
        await message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            **kwargs,
        )

    # ------------------------------------------------------------------
    # Команды
    # ------------------------------------------------------------------

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None:
            return
        if await self._is_admin(update, context):
            await self._reply_html(message, help_text())
        else:
            await message.reply_text(
                "Привет! Я бот модерации комментариев в канале. "
                "Я удаляю нарушения, выдаю предупреждения и отправляю спорные "
                "случаи администраторам."
            )

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.start(update, context)

    async def history(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update, context):
            return
        message = update.effective_message
        if message is None:
            return

        args = list(context.args or [])
        if len(args) > 2:
            await message.reply_text(history_usage())
            return

        username: str | None = None
        user_id: int | None = None
        action: str | None = None

        if args:
            first = args[0]
            if first in ACTION_LABELS:
                action = first
            elif first.startswith("@"):
                username = first
            elif first.isdigit():
                user_id = int(first)
            else:
                username = first

            if len(args) == 2:
                if args[1] not in ACTION_LABELS:
                    await message.reply_text(history_usage())
                    return
                action = args[1]

        records = await self.storage.get_history(
            username=username,
            user_id=user_id,
            action=action,
            limit=5,
        )
        await self._reply_html(
            message,
            history_text(records, self.settings.timezone),
        )

    async def amnesty(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update, context):
            return
        message = update.effective_message
        if message is None:
            return

        args = list(context.args or [])
        if not args:
            await message.reply_text(amnesty_usage())
            return

        first = args[0].strip()

        if first.startswith("user:"):
            raw_id = first.split(":", 1)[1]
            if not raw_id.isdigit():
                await message.reply_text(amnesty_usage())
                return
            user_id = int(raw_id)
            user = await self.storage.find_user(user_id=user_id)
            username = user.get("username") if user else None
            await self._list_warnings(message, username=username, user_id=user_id)
            return

        if first == "user":
            if len(args) < 2 or not args[1].isdigit():
                await message.reply_text(amnesty_usage())
                return
            user_id = int(args[1])
            user = await self.storage.find_user(user_id=user_id)
            username = user.get("username") if user else None
            await self._list_warnings(message, username=username, user_id=user_id)
            return

        if first.startswith("@"):
            await self._list_warnings(message, username=first, user_id=None)
            return

        if first.isdigit() and len(args) == 1:
            await self._amnesty_by_id(update, context, int(first))
            return

        await message.reply_text(amnesty_usage())

    async def _list_warnings(
        self,
        message: Any,
        *,
        username: str | None,
        user_id: int | None,
    ) -> None:
        records = await self.storage.get_active_warnings(
            username=username,
            user_id=user_id,
        )
        if not records:
            text = "Активных предупреждений не найдено."
            if username:
                text = f"У @{username.lstrip('@')} нет активных предупреждений."
            await message.reply_text(text)
            return

        shown = records[:10]
        text = active_warnings_text(
            shown,
            username=username.lstrip("@") if username else None,
            timezone_name=self.settings.timezone,
        )
        if len(records) > len(shown):
            text += f"\n\nПоказаны первые {len(shown)} из {len(records)}. Уточните поиск."
        await self._reply_html(
            message,
            text,
            reply_markup=amnesty_keyboard(shown),
        )

    async def _amnesty_by_id(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        record_id: int,
    ) -> None:
        message = update.effective_message
        user = update.effective_user
        if message is None or user is None:
            return
        try:
            outcome = await self.service.amnesty_warning(context.bot, record_id, user)
        except StorageError as exc:
            await message.reply_text(f"Не удалось аннулировать предупреждение: {exc}")
            return
        await self._reply_html(message, await self._amnesty_result_text(outcome))

    async def _amnesty_result_text(self, outcome: AmnestyOutcome) -> str:
        record = outcome.result.warning
        user_id = int(record["user_id"])
        lines = [
            f"✅ <b>Предупреждение #{record['id']} аннулировано</b>",
            f"👤 {mention(user_id, record.get('username'), record.get('display_name'))}",
            f"⚠️ <b>Активных предупреждений:</b> {outcome.result.warnings} из {self.settings.config.warnings_to_ban}",
        ]
        if outcome.unban_attempted:
            if outcome.unban_ok:
                lines.append("✅ Пользователь разбанен после снижения числа предупреждений.")
            else:
                lines.append(
                    "⚠️ Не удалось разбанить пользователя: "
                    f"{escape(str(outcome.unban_error or 'неизвестная ошибка'))}"
                )
        else:
            profile = await self.storage.get_user(user_id)
            if profile and profile.get("banned"):
                lines.append(
                    "🚫 Пользователь остаётся забаненным: число предупреждений "
                    "всё ещё не ниже порога."
                )
        return "\n".join(lines)

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update, context):
            return
        message = update.effective_message
        if message is None:
            return
        args = list(context.args or [])
        if len(args) != 1:
            await message.reply_text("Использование: /status @username или /status <user_id>")
            return
        target = args[0].strip()
        user = await self._find_user(target)
        if user is None:
            await message.reply_text("Пользователь не найден.")
            return
        await self._reply_html(
            message,
            status_text(user, self.settings.config.warnings_to_ban),
        )

    async def unban(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update, context):
            return
        message = update.effective_message
        if message is None:
            return
        args = list(context.args or [])
        if len(args) != 1:
            await message.reply_text("Использование: /unban @username или /unban <user_id>")
            return
        target = args[0].strip()
        user = await self._find_user(target)
        if user is None:
            await message.reply_text("Пользователь не найден.")
            return
        if not user.get("banned"):
            await message.reply_text("Пользователь не забанен.")
            return
        ok, error = await self.service.unban_user(context.bot, user)
        if not ok:
            await message.reply_text(f"Не удалось разбанить: {error}")
            return
        await self._reply_html(
            message,
            "✅ Пользователь "
            + mention(int(user["user_id"]), user.get("username"), user.get("display_name"))
            + " разбанен.",
        )

    async def _find_user(self, target: str) -> dict[str, Any] | None:
        target = target.strip()
        if target.startswith("user:"):
            target = target.split(":", 1)[1]
        if target.isdigit():
            return await self.storage.find_user(user_id=int(target))
        return await self.storage.find_user(username=target)

    # ------------------------------------------------------------------
    # Сообщения Telegram
    # ------------------------------------------------------------------

    async def on_group_message(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        if message.is_automatic_forward:
            await self.service.handle_auto_forward(context.bot, message)
            return
        await self.service.handle_comment(context.bot, message)

    async def on_channel_post(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if update.channel_post is not None:
            await self.service.handle_channel_post(context.bot, update.channel_post)

    # ------------------------------------------------------------------
    # Inline-кнопки
    # ------------------------------------------------------------------

    async def on_review_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        query = update.callback_query
        if query is None or query.data is None:
            return
        match = REVIEW_CALLBACK_RE.match(query.data)
        if match is None:
            await query.answer("Некорректная кнопка.", show_alert=True)
            return
        action = match.group(1)
        review_id = int(match.group(2))
        await self.service.resolve_review_action(context.bot, query, action, review_id)

    async def on_amnesty_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        query = update.callback_query
        if query is None or query.data is None:
            return
        match = AMNESTY_CALLBACK_RE.match(query.data)
        if match is None:
            await query.answer("Некорректная кнопка.", show_alert=True)
            return
        actor = query.from_user
        if actor is None or not await self.admins.is_admin(
            context.bot, self.service.state, int(actor.id)
        ):
            await query.answer("Недостаточно прав.", show_alert=True)
            return

        record_id = int(match.group(1))
        try:
            outcome = await self.service.amnesty_warning(context.bot, record_id, actor)
            text = await self._amnesty_result_text(outcome)
        except StorageError as exc:
            await query.answer(
                f"Не удалось аннулировать предупреждение: {exc}",
                show_alert=True,
            )
            return
        except TelegramError as exc:
            await query.answer(f"Ошибка Telegram: {exc}", show_alert=True)
            return

        try:
            await query.answer("Готово")
        except TelegramError as exc:
            logger.warning("Не удалось ответить на callback: %s", exc)
        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramError as exc:
            logger.warning("Не удалось обновить сообщение амнистии: %s", exc)


async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    logger.error("Необработанная ошибка при обработке update", exc_info=context.error)
