import asyncio
import logging

from telegram import BotCommand, Update
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, Conflict, Forbidden, InvalidToken, NetworkError, TelegramError
from telegram.ext import Application, ChatMemberHandler, CommandHandler, MessageHandler, filters

from config import ConfigError, Settings, load_settings
from handlers import (alarm_button, bot_member_changed, checkout, confirm_stop, decline_stop,
                      group_member_changed, start, stop)

logger = logging.getLogger(__name__)


async def on_startup(application: Application) -> None:
    """Проверяем доступность группы при запуске (без отправки тестовой тревоги)."""
    if application.job_queue is None:
        raise RuntimeError("JobQueue недоступен. Установите зависимости из requirements.txt.")
    settings = application.bot_data["settings"]
    chat = await application.bot.get_chat(settings.group_chat_id)
    if chat.type not in ("group", "supergroup"):
        raise ConfigError("GROUP_CHAT_ID должен указывать на группу или супергруппу Telegram.")
    member = await application.bot.get_chat_member(chat.id, application.bot.id)
    if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
        raise ConfigError("Бот должен быть администратором указанной группы для проверки её участников.")
    application.bot_data["admin_ok"] = True
    # Публичное меню команд содержит только инструкцию и остановку.
    # Служебная команда в меню не публикуется.
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Инструкция"),
            BotCommand("stop", "Остановить тревогу"),
        ])
    except TelegramError as exc:
        logger.warning("Не удалось обновить публичное меню команд: %s", type(exc).__name__)
    logger.info("Бот запущен. Доступ только участникам группы; интервал %.1f с.", settings.alarm_interval)


async def on_error(update: object, context) -> None:
    # Не выводим полные HTTP-запросы: URL запросов Telegram содержит токен.
    if isinstance(context.error, Conflict):
        logger.error("Conflict: другой экземпляр бота получает обновления. Остановите его.")
    else:
        logger.error("Ошибка обработки обновления: %s", type(context.error).__name__)


def build_application(settings: Settings) -> Application:
    application = Application.builder().token(settings.bot_token).post_init(on_startup).build()
    application.bot_data["settings"] = settings
    application.bot_data["active_alarms"] = {}
    application.bot_data["pending_stops"] = {}
    application.bot_data["alarm_lock"] = asyncio.Lock()
    application.bot_data["admin_ok"] = False

    private = filters.ChatType.PRIVATE
    application.add_handler(CommandHandler("start", start, filters=private))
    application.add_handler(CommandHandler("checkout", checkout, filters=private))
    application.add_handler(CommandHandler("stop", stop, filters=private))
    # Text принимает коллекцию строк; так проверяется точное совпадение.
    application.add_handler(MessageHandler(filters.Text(["Поднять тревогу"]) & private, alarm_button))
    application.add_handler(MessageHandler(filters.Text(["Остановить тревогу"]) & private, stop))
    application.add_handler(MessageHandler(filters.Regex(r"(?i)\Aда\Z") & private, confirm_stop))
    application.add_handler(MessageHandler(filters.Regex(r"(?i)\Aнет\Z") & private, decline_stop))
    application.add_handler(ChatMemberHandler(group_member_changed, ChatMemberHandler.CHAT_MEMBER, chat_id=settings.group_chat_id))
    application.add_handler(ChatMemberHandler(bot_member_changed, ChatMemberHandler.MY_CHAT_MEMBER, chat_id=settings.group_chat_id))
    application.add_error_handler(on_error)
    return application


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    try:
        settings = load_settings()
        application = build_application(settings)
        application.run_polling(bootstrap_retries=0, drop_pending_updates=False,
                                allowed_updates=[Update.MESSAGE, Update.CHAT_MEMBER, Update.MY_CHAT_MEMBER])
    except ConfigError as exc:
        logger.error("Ошибка настроек: %s", exc)
        raise SystemExit(1) from None
    except InvalidToken:
        logger.error("Telegram не принял BOT_TOKEN. Проверьте токен в .env.")
        raise SystemExit(1) from None
    except (Forbidden, BadRequest):
        logger.error("Нет доступа к группе. Проверьте GROUP_CHAT_ID и участие бота в группе.")
        raise SystemExit(1) from None
    except Conflict:
        logger.error("Другой экземпляр бота уже запущен. Остановите его.")
        raise SystemExit(1) from None
    except NetworkError:
        logger.error("Не удалось подключиться к Telegram. Проверьте сеть.")
        raise SystemExit(1) from None
    except TelegramError as exc:
        logger.error("Ошибка Telegram: %s", type(exc).__name__)
        raise SystemExit(1) from None
    except RuntimeError as exc:
        logger.error("Ошибка запуска (%s). Проверьте установку requirements.txt.", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
