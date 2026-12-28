"""Сборка и запуск Telegram-приложения."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from .admins import AdminRegistry
from .config import ConfigError, Settings, load_settings
from .handlers import (
    AMNESTY_CALLBACK_RE,
    BOT_COMMANDS,
    REVIEW_CALLBACK_RE,
    BotHandlers,
    error_handler,
)
from .llm import LLMClassifier
from .moderation import ModerationWorkflow
from .runtime import RuntimeState
from .service import ModerationService
from .storage import JsonStorage

logger = logging.getLogger(__name__)


def build_application(settings: Settings) -> Application:
    """Создаёт Application и регистрирует все обработчики."""

    storage = JsonStorage(settings.data_dir, settings.config.warnings_to_ban)
    classifier = LLMClassifier(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        behavior=settings.config,
        timeout=settings.llm_timeout,
        json_mode=settings.llm_json_mode,
    )
    workflow = ModerationWorkflow(settings.config, classifier)
    state = RuntimeState.from_settings(settings)
    admins = AdminRegistry(settings)
    service = ModerationService(settings, storage, workflow, state, admins)
    handlers = BotHandlers(settings, storage, service, admins)

    async def post_init(application: Application) -> None:
        await service.initialize(application.bot)
        try:
            await application.bot.set_my_commands(BOT_COMMANDS)
        except TelegramError as exc:
            logger.warning("Не удалось установить список команд: %s", exc)

    async def post_shutdown(application: Application) -> None:
        await classifier.close()

    application = (
        Application.builder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Команды регистрируются раньше общего обработчика сообщений.
    application.add_handler(CommandHandler("start", handlers.start))
    application.add_handler(CommandHandler("help", handlers.help_command))
    application.add_handler(CommandHandler("history", handlers.history))
    application.add_handler(CommandHandler("amnesty", handlers.amnesty))
    application.add_handler(CommandHandler("status", handlers.status))
    application.add_handler(CommandHandler("unban", handlers.unban))

    application.add_handler(
        CallbackQueryHandler(handlers.on_review_callback, pattern=REVIEW_CALLBACK_RE)
    )
    application.add_handler(
        CallbackQueryHandler(handlers.on_amnesty_callback, pattern=AMNESTY_CALLBACK_RE)
    )

    # Сообщения группы обсуждения: обычные комментарии и auto-forward постов.
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.UpdateType.MESSAGE,
            handlers.on_group_message,
        )
    )

    # Новые посты канала используем для определения канала/обсуждения.
    application.add_handler(
        MessageHandler(
            filters.ChatType.CHANNEL & filters.UpdateType.CHANNEL_POST,
            handlers.on_channel_post,
        )
    )

    application.add_error_handler(error_handler)
    return application


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        logging.basicConfig(level=logging.ERROR)
        logging.getLogger(__name__).error("Ошибка конфигурации: %s", exc)
        raise SystemExit(1) from exc

    logging.basicConfig(
        level=getattr(logging, settings.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx на уровне INFO логирует URL запроса, а в URL Telegram-бота есть токен.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    application = build_application(settings)
    logger.info("Бот запускается")
    application.run_polling(allowed_updates=Update.ALL_TYPES)
