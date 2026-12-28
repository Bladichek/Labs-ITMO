"""Прикладная логика бота: модерация, карточки админам, действия по кнопкам."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from telegram import Bot, CallbackQuery, Message, ReplyParameters, User
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

from .admins import AdminRegistry
from .config import Settings
from .keyboards import review_keyboard
from .models import ModerationDecision
from .moderation import ModerationWorkflow
from .runtime import RuntimeState
from .storage import AmnestyResult, JsonStorage, StorageError
from .texts import (
    mention,
    review_card_text,
    review_resolved_text,
    warning_text,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class EnforcementResult:
    warnings: int
    banned: bool
    ban_attempted: bool
    ban_error: str | None
    warning_event_id: int
    ban_event_id: int | None


@dataclass(slots=True)
class AmnestyOutcome:
    result: AmnestyResult
    unban_attempted: bool
    unban_ok: bool | None
    unban_error: str | None


class ModerationService:
    """Связывает Telegram-события, workflow, хранилище и LLM."""

    def __init__(
        self,
        settings: Settings,
        storage: JsonStorage,
        workflow: ModerationWorkflow,
        state: RuntimeState,
        admins: AdminRegistry,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.workflow = workflow
        self.state = state
        self.admins = admins
        self._review_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Запуск и определение чатов
    # ------------------------------------------------------------------

    async def initialize(self, bot: Bot) -> None:
        await self.storage.initialize()
        await self.resolve_chats(bot)
        await self.admins.get_admin_ids(bot, self.state, force=True)
        if self.state.discussion_chat_id is None:
            logger.warning(
                "Чат обсуждения не определён. Укажите DISCUSSION_CHAT_ID или дождитесь нового поста канала."
            )

    async def resolve_chats(self, bot: Bot) -> None:
        channel_ref = self.state.channel_id or self.settings.channel_id
        if channel_ref is not None and (
            self.state.channel_id is None or self.state.discussion_chat_id is None
        ):
            try:
                chat = await bot.get_chat(channel_ref)
            except TelegramError as exc:
                logger.warning("Не удалось получить информацию о канале %s: %s", channel_ref, exc)
            else:
                self.state.channel_id = int(chat.id)
                linked = getattr(chat, "linked_chat_id", None)
                if linked and self.state.discussion_chat_id is None:
                    self.state.discussion_chat_id = int(linked)

        if self.state.discussion_chat_id is None and self.settings.discussion_chat_id is not None:
            try:
                chat = await bot.get_chat(self.settings.discussion_chat_id)
            except TelegramError as exc:
                logger.warning(
                    "Не удалось получить информацию о чате обсуждения %s: %s",
                    self.settings.discussion_chat_id,
                    exc,
                )
            else:
                self.state.discussion_chat_id = int(chat.id)

    def _accept_channel(self, chat: Any) -> bool:
        """Проверяет, что обновление относится к нужному каналу.

        Если CHANNEL_ID не задан, канал запоминается по первому обновлению.
        """

        if self.state.channel_id is not None:
            return int(chat.id) == self.state.channel_id

        configured = self.settings.channel_id
        if configured is None:
            self.state.channel_id = int(chat.id)
            return True
        if isinstance(configured, int):
            if int(chat.id) != configured:
                return False
            self.state.channel_id = configured
            return True

        username = str(configured).lstrip("@").lower()
        if (getattr(chat, "username", None) or "").lower() == username:
            self.state.channel_id = int(chat.id)
            return True
        return False

    async def handle_channel_post(self, bot: Bot, message: Message) -> None:
        chat = message.chat
        if getattr(chat, "type", None) != "channel":
            return
        was_unknown = self.state.channel_id is None
        if not self._accept_channel(chat):
            return
        if self.state.discussion_chat_id is None:
            await self.resolve_chats(bot)
        if was_unknown:
            await self.admins.get_admin_ids(bot, self.state, force=True)
        logger.info("Получен пост канала %s", chat.id)

    async def handle_auto_forward(self, bot: Bot, message: Message) -> None:
        """Срабатывает на автоматическом форварде поста в группу обсуждения."""

        if not message.is_automatic_forward:
            return
        sender = message.sender_chat
        if sender is None:
            return
        was_unknown = self.state.channel_id is None
        if not self._accept_channel(sender):
            return

        changed = self.state.discussion_chat_id != int(message.chat.id)
        self.state.discussion_chat_id = int(message.chat.id)
        if was_unknown or changed:
            await self.admins.get_admin_ids(bot, self.state, force=True)

        try:
            await message.reply_text(
                self.settings.config.moderation_notice,
                disable_web_page_preview=True,
            )
        except TelegramError as exc:
            logger.warning("Не удалось оставить комментарий о модерации: %s", exc)

    async def handle_comment(self, bot: Bot, message: Message) -> None:
        """Модерирует обычный комментарий в связанной группе обсуждения."""

        if message.is_automatic_forward:
            return
        if self.state.discussion_chat_id is None:
            return
        if int(message.chat.id) != self.state.discussion_chat_id:
            return

        user = message.from_user
        if user is None or user.is_bot:
            return
        # Сообщения от анонимных администраторов/канала не модерируем.
        if message.sender_chat is not None:
            pass
            #return

        text = message.text or message.caption or ""
        if not text.strip() or text.lstrip().startswith("/"):
            return

        if self.settings.config.ignore_admins and await self.admins.is_admin(
            bot, self.state, int(user.id)
        ):
            pass
            #return
        print(text)
        profile = await self.storage.get_user(int(user.id))
        warnings_before = int(profile.get("warnings", 0)) if profile else 0
        thread_root_id = self._thread_root_id(message)
        sent_at = message.date.isoformat() if message.date else None
        display_name = user.full_name

        decision = await self.workflow.run_workflow(text)
        logger.info(
            "Комментарий %s пользователя %s: действие=%s тип=%s",
            message.message_id,
            user.id,
            decision.action,
            decision.violation_type,
        )
        if decision.action == "none":
            return

        if decision.action == "review":
            await self._send_review(
                bot,
                message=message,
                user=user,
                comment_text=text,
                decision=decision,
                warnings_count=warnings_before,
                reason=decision.reason,
                sent_at=sent_at,
                thread_root_id=thread_root_id,
            )
            return

        deleted, error = await self._delete_comment(bot, message.chat.id, message.message_id)
        if not deleted:
            await self._send_review(
                bot,
                message=message,
                user=user,
                comment_text=text,
                decision=decision,
                warnings_count=warnings_before,
                reason=f"{decision.reason}\nНе удалось удалить комментарий автоматически: {error}",
                sent_at=sent_at,
                thread_root_id=thread_root_id,
            )
            return

        if decision.action == "delete":
            await self.storage.record_delete(
                user_id=int(user.id),
                username=user.username,
                display_name=display_name,
                comment_text=text,
                reason=decision.reason,
                violation_type=decision.violation_type,
                violation_title=decision.violation_title,
                severity=decision.severity,
                chat_id=int(message.chat.id),
                comment_message_id=message.message_id,
                source="llm",
            )
            return

        if decision.action == "warn":
            await self._apply_warning(
                bot,
                chat_id=int(message.chat.id),
                thread_root_id=thread_root_id,
                user_id=int(user.id),
                username=user.username,
                display_name=display_name,
                comment_text=text,
                reason=decision.reason,
                violation_type=decision.violation_type,
                violation_title=decision.violation_title,
                severity=decision.severity,
                source="llm",
                review_id=None,
                comment_message_id=message.message_id,
            )

    @staticmethod
    def _thread_root_id(message: Message) -> int | None:
        if message.reply_to_message is not None:
            return message.reply_to_message.message_id
        return message.message_thread_id

    async def _send_review(
        self,
        bot: Bot,
        *,
        message: Message,
        user: User,
        comment_text: str,
        decision: ModerationDecision,
        warnings_count: int,
        reason: str,
        sent_at: str | None,
        thread_root_id: int | None,
    ) -> None:
        review = await self.storage.create_review(
            chat_id=int(message.chat.id),
            comment_message_id=message.message_id,
            thread_root_id=thread_root_id,
            user_id=int(user.id),
            username=user.username,
            display_name=user.full_name,
            comment_text=comment_text,
            sent_at=sent_at,
            reason=reason,
            violation_type=decision.violation_type,
            violation_title=decision.violation_title,
            severity=decision.severity,
            confidence=decision.confidence,
            warnings_at_creation=warnings_count,
        )
        targets = await self._admin_targets(bot)
        text = review_card_text(review, self.settings.config, self.settings.timezone)
        markup = review_keyboard(int(review["id"]))
        sent = 0
        for target in targets:
            try:
                card = await bot.send_message(
                    chat_id=target,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
            except TelegramError as exc:
                logger.warning(
                    "Не удалось отправить карточку #%s администратору %s: %s",
                    review["id"],
                    target,
                    exc,
                )
            else:
                await self.storage.add_review_card(
                    int(review["id"]),
                    chat_id=target,
                    message_id=card.message_id,
                )
                sent += 1
        if sent == 0:
            logger.error("Карточка #%s не отправлена ни одному администратору", review["id"])

    async def _admin_targets(self, bot: Bot) -> list[int | str]:
        admin_ids = await self.admins.get_admin_ids(bot, self.state)
        targets: list[int | str] = list(self.settings.admin_ids)
        if self.settings.admin_chat_id is not None:
            targets.append(self.settings.admin_chat_id)
        for admin_id in sorted(admin_ids):
            if admin_id not in targets:
                targets.append(admin_id)
        bot_id = getattr(bot, "id", None)
        if bot_id in targets:
            targets.remove(bot_id)
        return targets

    async def _delete_comment(
        self,
        bot: Bot,
        chat_id: int | str,
        message_id: int,
    ) -> tuple[bool, str | None]:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            return True, None
        except BadRequest as exc:
            text = str(exc).lower()
            if "message to delete not found" in text:
                # Комментарий уже удалён (например, самим пользователем).
                return True, None
            logger.warning("Не удалось удалить комментарий %s: %s", message_id, exc)
            return False, str(exc)
        except TelegramError as exc:
            logger.warning("Не удалось удалить комментарий %s: %s", message_id, exc)
            return False, str(exc)

    async def _send_thread_message(
        self,
        bot: Bot,
        chat_id: int | str,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        reply_markup: Any = None,
    ) -> Message | None:
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": ParseMode.HTML,
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        }
        if reply_to_message_id is not None:
            kwargs["reply_parameters"] = ReplyParameters(
                message_id=reply_to_message_id,
                allow_sending_without_reply=True,
            )
        try:
            return await bot.send_message(**kwargs)
        except TelegramError as exc:
            logger.warning("Не удалось отправить сообщение в обсуждение: %s", exc)
            if reply_to_message_id is not None:
                kwargs.pop("reply_parameters", None)
                try:
                    return await bot.send_message(**kwargs)
                except TelegramError as second_exc:
                    logger.warning(
                        "Не удалось отправить сообщение в обсуждение без reply: %s",
                        second_exc,
                    )
            return None

    async def _apply_warning(
        self,
        bot: Bot,
        *,
        chat_id: int | str,
        thread_root_id: int | None,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        reason: str,
        violation_type: str | None,
        violation_title: str | None,
        severity: str | None,
        source: str,
        review_id: int | None,
        comment_message_id: int | None,
    ) -> EnforcementResult:
        result = await self.storage.add_warning(
            user_id=user_id,
            username=username,
            display_name=display_name,
            comment_text=comment_text,
            reason=reason,
            violation_type=violation_type,
            violation_title=violation_title,
            severity=severity,
            chat_id=chat_id,
            comment_message_id=comment_message_id,
            source=source,
            review_id=review_id,
        )

        banned = False
        ban_attempted = False
        ban_error: str | None = None
        ban_event_id: int | None = None

        if result.ban_due:
            ban_attempted = True
            ok, error = await self._ban_user(bot, user_id)
            if ok:
                ban_event = await self.storage.record_ban(
                    user_id=user_id,
                    username=username,
                    display_name=display_name,
                    comment_text=comment_text,
                    reason=(
                        "Автоматический бан: достигнут лимит предупреждений "
                        f"({self.settings.config.warnings_to_ban})"
                    ),
                    violation_type=violation_type,
                    violation_title=violation_title,
                    severity=severity,
                    chat_id=self.state.discussion_chat_id or chat_id,
                    source="system",
                    review_id=review_id,
                    related_record_id=int(result.event["id"]),
                )
                ban_event_id = int(ban_event["id"])
                banned = True
            else:
                ban_error = error
                logger.error(
                    "Не удалось забанить пользователя %s после лимита предупреждений",
                    user_id,
                )
                await self.notify_admins(
                    bot,
                    "⚠️ Не удалось автоматически забанить "
                    + mention(user_id, username, display_name)
                    + f" после лимита предупреждений.\nОшибка: {error or 'неизвестна'}",
                )
        else:
            profile = await self.storage.get_user(user_id)
            banned = bool(profile and profile.get("banned"))

        text = warning_text(
            user_id=user_id,
            username=username,
            display_name=display_name,
            reason=reason,
            violation_title=violation_title,
            severity=severity,
            warnings=result.warnings,
            threshold=self.settings.config.warnings_to_ban,
            banned=banned,
        )
        await self._send_thread_message(
            bot,
            chat_id,
            text,
            reply_to_message_id=thread_root_id,
        )
        return EnforcementResult(
            warnings=result.warnings,
            banned=banned,
            ban_attempted=ban_attempted,
            ban_error=ban_error,
            warning_event_id=int(result.event["id"]),
            ban_event_id=ban_event_id,
        )

    async def _ban_user(self, bot: Bot, user_id: int) -> tuple[bool, str | None]:
        discussion_chat_id = self.state.discussion_chat_id
        if discussion_chat_id is None:
            return False, "не определён чат обсуждения"
        try:
            await bot.ban_chat_member(chat_id=discussion_chat_id, user_id=user_id)
        except TelegramError as exc:
            logger.warning("Не удалось забанить пользователя %s: %s", user_id, exc)
            return False, str(exc)

        if self.settings.config.ban_in_channel:
            channel_ref = self.state.channel_id or self.settings.channel_id
            if channel_ref is not None:
                try:
                    await bot.ban_chat_member(chat_id=channel_ref, user_id=user_id)
                except TelegramError as exc:
                    logger.warning(
                        "Пользователь %s забанен в обсуждении, но не в канале: %s",
                        user_id,
                        exc,
                    )
        return True, None

    async def _unban_user(self, bot: Bot, user_id: int) -> tuple[bool, str | None]:
        discussion_chat_id = self.state.discussion_chat_id
        if discussion_chat_id is None:
            return False, "не определён чат обсуждения"
        try:
            await bot.unban_chat_member(
                chat_id=discussion_chat_id,
                user_id=user_id,
                only_if_banned=True,
            )
        except TelegramError as exc:
            logger.warning("Не удалось разбанить пользователя %s: %s", user_id, exc)
            return False, str(exc)

        if self.settings.config.ban_in_channel:
            channel_ref = self.state.channel_id or self.settings.channel_id
            if channel_ref is not None:
                try:
                    await bot.unban_chat_member(
                        chat_id=channel_ref,
                        user_id=user_id,
                        only_if_banned=True,
                    )
                except TelegramError as exc:
                    logger.warning(
                        "Пользователь %s разбанен в обсуждении, но не в канале: %s",
                        user_id,
                        exc,
                    )
        return True, None

    async def notify_admins(self, bot: Bot, text: str) -> None:
        for target in await self._admin_targets(bot):
            try:
                await bot.send_message(
                    chat_id=target,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except TelegramError as exc:
                logger.warning("Не удалось уведомить администратора %s: %s", target, exc)

    # ------------------------------------------------------------------
    # Решения администратора по спорным комментариям
    # ------------------------------------------------------------------

    @staticmethod
    async def _answer_callback(
        callback_query: CallbackQuery,
        text: str | None = None,
        *,
        alert: bool = False,
    ) -> None:
        try:
            await callback_query.answer(text, show_alert=alert)
        except TelegramError as exc:
            logger.warning("Не удалось ответить на callback: %s", exc)

    async def resolve_review_action(
        self,
        bot: Bot,
        callback_query: CallbackQuery,
        action: str,
        review_id: int,
    ) -> None:
        actor = callback_query.from_user
        if actor is None:
            return
        if not await self.admins.is_admin(bot, self.state, int(actor.id)):
            await self._answer_callback(callback_query, "Недостаточно прав.", alert=True)
            return
        if action not in {"skip", "delete", "warn"}:
            await self._answer_callback(callback_query, "Неизвестное действие.", alert=True)
            return

        lock = self._review_locks.setdefault(review_id, asyncio.Lock())
        async with lock:
            review = await self.storage.get_review(review_id)
            if review is None:
                await self._answer_callback(callback_query, "Карточка не найдена.", alert=True)
                return
            if review.get("status") != "pending":
                await self._answer_callback(callback_query, "Карточка уже обработана.", alert=True)
                await self._edit_review_cards(bot, review)
                return

            try:
                if action == "skip":
                    await self.storage.record_skip(
                        user_id=int(review["user_id"]),
                        username=review.get("username"),
                        display_name=review.get("display_name"),
                        comment_text=str(review.get("comment_text") or ""),
                        reason=str(review.get("reason") or ""),
                        violation_type=review.get("violation_type"),
                        violation_title=review.get("violation_title"),
                        severity=review.get("severity"),
                        chat_id=review.get("chat_id"),
                        comment_message_id=int(review["comment_message_id"]),
                        source="admin",
                        review_id=review_id,
                    )
                    note = "Комментарий оставлен без изменений."
                elif action == "delete":
                    deleted, error = await self._delete_comment(
                        bot,
                        review["chat_id"],
                        int(review["comment_message_id"]),
                    )
                    if not deleted:
                        await self._answer_callback(
                            callback_query,
                            f"Не удалось удалить комментарий: {error}",
                            alert=True,
                        )
                        return
                    await self.storage.record_delete(
                        user_id=int(review["user_id"]),
                        username=review.get("username"),
                        display_name=review.get("display_name"),
                        comment_text=str(review.get("comment_text") or ""),
                        reason=str(review.get("reason") or ""),
                        violation_type=review.get("violation_type"),
                        violation_title=review.get("violation_title"),
                        severity=review.get("severity"),
                        chat_id=review.get("chat_id"),
                        comment_message_id=int(review["comment_message_id"]),
                        source="admin",
                        review_id=review_id,
                    )
                    note = "Комментарий удалён."
                else:  # warn
                    deleted, error = await self._delete_comment(
                        bot,
                        review["chat_id"],
                        int(review["comment_message_id"]),
                    )
                    if not deleted:
                        await self._answer_callback(
                            callback_query,
                            f"Не удалось удалить комментарий: {error}",
                            alert=True,
                        )
                        return
                    enforcement = await self._apply_warning(
                        bot,
                        chat_id=review["chat_id"],
                        thread_root_id=review.get("thread_root_id"),
                        user_id=int(review["user_id"]),
                        username=review.get("username"),
                        display_name=review.get("display_name"),
                        comment_text=str(review.get("comment_text") or ""),
                        reason=str(review.get("reason") or ""),
                        violation_type=review.get("violation_type"),
                        violation_title=review.get("violation_title"),
                        severity=review.get("severity"),
                        source="admin",
                        review_id=review_id,
                        comment_message_id=review.get("comment_message_id"),
                    )
                    note = (
                        "Комментарий удалён, выдано предупреждение "
                        f"{enforcement.warnings} из {self.settings.config.warnings_to_ban}."
                    )
                    if enforcement.banned:
                        note += " Пользователь забанен."
                    elif enforcement.ban_attempted:
                        note += " Бан выполнить не удалось, администраторы уведомлены."

                resolved = await self.storage.resolve_review(
                    review_id,
                    action=action,
                    admin_id=int(actor.id),
                    admin_username=actor.username,
                    note=note,
                )
            except StorageError as exc:
                logger.exception("Ошибка хранилища при обработке карточки #%s", review_id)
                await self._answer_callback(
                    callback_query,
                    f"Ошибка сохранения данных: {exc}",
                    alert=True,
                )
                return
            except TelegramError as exc:
                logger.exception("Ошибка Telegram при обработке карточки #%s", review_id)
                await self._answer_callback(
                    callback_query,
                    f"Ошибка Telegram: {exc}",
                    alert=True,
                )
                return

            await self._answer_callback(callback_query, "Готово")
            await self._edit_review_cards(bot, resolved)

    async def _edit_review_cards(self, bot: Bot, review: dict[str, Any]) -> None:
        text = review_resolved_text(review, self.settings.timezone)
        for card in review.get("cards") or []:
            try:
                await bot.edit_message_text(
                    chat_id=card["chat_id"],
                    message_id=int(card["message_id"]),
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                    disable_web_page_preview=True,
                )
            except BadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    continue
                logger.warning("Не удалось обновить карточку #%s: %s", review.get("id"), exc)
            except TelegramError as exc:
                logger.warning("Не удалось обновить карточку #%s: %s", review.get("id"), exc)

    # ------------------------------------------------------------------
    # Амнистия и разбан
    # ------------------------------------------------------------------

    async def amnesty_warning(
        self,
        bot: Bot,
        record_id: int,
        admin: User,
    ) -> AmnestyOutcome:
        result = await self.storage.amnesty_warning(
            record_id,
            admin_id=int(admin.id),
            admin_username=admin.username,
        )
        unban_attempted = False
        unban_ok: bool | None = None
        unban_error: str | None = None

        if result.should_unban:
            unban_attempted = True
            unban_ok, unban_error = await self._unban_user(bot, result.user_id)
            if unban_ok:
                record = result.warning
                await self.storage.record_unban(
                    user_id=result.user_id,
                    username=record.get("username"),
                    display_name=record.get("display_name"),
                    comment_text=str(record.get("comment_text") or ""),
                    reason=(
                        "Пользователь разбанен после амнистии "
                        f"предупреждения #{record_id}"
                    ),
                    violation_type=record.get("violation_type"),
                    violation_title=record.get("violation_title"),
                    severity=record.get("severity"),
                    chat_id=record.get("chat_id"),
                    source="admin",
                    related_record_id=record_id,
                )
        return AmnestyOutcome(
            result=result,
            unban_attempted=unban_attempted,
            unban_ok=unban_ok,
            unban_error=unban_error,
        )

    async def unban_user(
        self,
        bot: Bot,
        user: dict[str, Any],
    ) -> tuple[bool, str | None]:
        if not bool(user.get("banned")):
            return False, "Пользователь не забанен."
        ok, error = await self._unban_user(bot, int(user["user_id"]))
        if not ok:
            return False, error
        await self.storage.record_unban(
            user_id=int(user["user_id"]),
            username=user.get("username"),
            display_name=user.get("display_name"),
            reason="Ручной разбан администратором",
            chat_id=self.state.discussion_chat_id,
            source="admin",
        )
        return True, None
