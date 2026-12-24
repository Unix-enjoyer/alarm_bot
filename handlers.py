"""Обработчики тревоги. Один повторяющийся таймер на весь админский чат."""

import asyncio
import html
import logging
import math
import time
import uuid

from telegram import ReplyKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)
WARNING_JOB = "alarm_warnings"


class GroupBackoff(Exception):
    """Telegram временно ограничил отправку в группу."""

    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(f"Ожидание {seconds} с")


def _is_group_member(member) -> bool:
    """В группу входят также обычные участники и реально присутствующие restricted."""
    return member.status in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.MEMBER,
    ) or (member.status == ChatMemberStatus.RESTRICTED and member.is_member)


async def _membership(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool | None:
    """True — участник, False — вышел/исключён, None — нельзя подтвердить доступ."""
    data = context.bot_data
    if not data.get("admin_ok", False):
        return None
    if time.monotonic() < data.get("membership_backoff_until", 0.0):
        return None
    try:
        member = await context.bot.get_chat_member(
            chat_id=data["settings"].group_chat_id, user_id=user_id
        )
        return _is_group_member(member)
    except RetryAfter as exc:
        data["membership_backoff_until"] = time.monotonic() + max(1, math.ceil(exc.retry_after)) + 1
        logger.warning("Telegram временно ограничил проверки участников.")
    except BadRequest:
        # Например, Telegram не нашёл пользователя. Доступ не предоставляем.
        logger.debug("Не удалось подтвердить членство пользователя.")
    except TelegramError as exc:
        logger.warning("Членство не удалось проверить: %s", type(exc).__name__)
    return None


async def _check_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not chat or chat.type != "private" or not user or not update.effective_message:
        return False
    # Только достоверно подтверждённые участники. Посторонним не отвечаем.
    return await _membership(context, user.id) is True


def _active(context: ContextTypes.DEFAULT_TYPE) -> dict:
    return context.bot_data.setdefault("active_alarms", {})


def _pending_stops(context: ContextTypes.DEFAULT_TYPE) -> dict:
    # user_id -> поколение тревоги, для которой пользователь запросил подтверждение остановки.
    return context.bot_data.setdefault("pending_stops", {})


def _main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["Поднять тревогу"], ["Остановить тревогу"]], resize_keyboard=True)


def _confirm_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["Да", "Нет"]], resize_keyboard=True)


def _cancel_job(context: ContextTypes.DEFAULT_TYPE, name: str) -> None:
    for job in context.job_queue.get_jobs_by_name(name):
        job.schedule_removal()


def _cancel_user(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    _cancel_job(context, f"stop_{user_id}")
    _active(context).pop(user_id, None)
    _pending_stops(context).pop(user_id, None)
    if not _active(context):
        _cancel_job(context, WARNING_JOB)


def _ensure_warning_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.job_queue.get_jobs_by_name(WARNING_JOB):
        interval = context.bot_data["settings"].alarm_interval
        context.job_queue.run_repeating(
            send_warning,
            interval=interval,
            first=interval,
            name=WARNING_JOB,
        )


def _set_alarm(context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int, duration: int | None) -> None:
    # При смене режима отменяем старый таймер /checkout.
    _cancel_job(context, f"stop_{user_id}")
    _pending_stops(context).pop(user_id, None)
    generation = uuid.uuid4().hex
    _active(context)[user_id] = {"chat_id": chat_id, "generation": generation, "duration": duration}
    if duration is not None:
        context.job_queue.run_once(
            stop_alarm_job,
            when=duration,
            name=f"stop_{user_id}",
            data={"user_id": user_id, "generation": generation},
        )
    _ensure_warning_job(context)


async def _send_group(
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    mention: bool = False,
    wait_for_slot: bool = True,
) -> bool:
    """Вызывается только внутри alarm_lock. Ограничивает ВСЕ отправки в группу."""
    data = context.bot_data
    settings = data["settings"]
    now = time.monotonic()
    cooldown = data.get("group_backoff_until", 0.0) - now
    if cooldown > 0:
        raise GroupBackoff(math.ceil(cooldown))

    delay = data.get("next_group_send_at", 0.0) - now
    if delay > 0:
        if not wait_for_slot and delay > 0.25:
            # Не накапливаем очередь предупреждений после другого сообщения.
            # Короткую задержку планировщика компенсируем ожиданием до 250 мс.
            return False
        await asyncio.sleep(delay)

    data["next_group_send_at"] = time.monotonic() + settings.alarm_interval
    try:
        await context.bot.send_message(
            chat_id=settings.group_chat_id,
            text=text,
            **({"parse_mode": ParseMode.HTML} if mention else {}),
        )
    except RetryAfter as exc:
        seconds = max(1, math.ceil(exc.retry_after)) + 1
        data["group_backoff_until"] = time.monotonic() + seconds
        raise GroupBackoff(seconds) from None
    return True


def _group_error_message(exc: TelegramError) -> str:
    if isinstance(exc, ChatMigrated):
        return "Группа была преобразована в супергруппу. Обновите GROUP_CHAT_ID в .env."
    if isinstance(exc, Forbidden):
        return "Боту запрещено отправлять сообщения в группу. Проверьте его участие и права."
    if isinstance(exc, BadRequest):
        return "Telegram отклонил сообщение. Проверьте GROUP_CHAT_ID и права бота в группе."
    return "Не удалось отправить тревогу через Telegram. Проверьте сеть и повторите попытку."


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    async with context.bot_data["alarm_lock"]:
        if not await _check_access(update, context):
            return
        _pending_stops(context).pop(update.effective_user.id, None)
        interval = context.bot_data["settings"].alarm_interval
        await update.effective_message.reply_text(
            f"🚨 Поднять тревогу — отправлять предупреждения в общий чат каждые {interval:g} с.\n"
            "🛑 Остановить тревогу — подтвердить остановку.",
            reply_markup=_main_keyboard(),
        )


async def group_member_changed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Выход участника не останавливает уже запущенную тревогу."""
    change = update.chat_member
    if not change or change.chat.id != context.bot_data["settings"].group_chat_id:
        return
    if not _is_group_member(change.new_chat_member):
        async with context.bot_data["alarm_lock"]:
            # Отменяем только старый запрос подтверждения: после возвращения
            # в группу пользователь должен запросить остановку заново.
            _pending_stops(context).pop(change.new_chat_member.user.id, None)


async def bot_member_changed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Если бот лишился прав администратора, блокируем доступ до их восстановления."""
    change = update.my_chat_member
    if not change or change.chat.id != context.bot_data["settings"].group_chat_id:
        return
    async with context.bot_data["alarm_lock"]:
        ok = change.new_chat_member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        context.bot_data["admin_ok"] = ok
        if not ok:
            for user_id in list(_active(context)):
                _cancel_user(context, user_id)
            logger.warning("Бот лишился прав администратора: доступ и тревоги отключены.")
        else:
            logger.info("Права администратора подтверждены.")


async def alarm_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_alarm(update, context)


async def checkout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_alarm(update, context, duration=60)


async def start_alarm(update: Update, context: ContextTypes.DEFAULT_TYPE, duration: int | None = None) -> None:
    async with context.bot_data["alarm_lock"]:
        if not await _check_access(update, context):
            return
        user = update.effective_user
        chat_id = update.effective_chat.id
        msg = update.effective_message
        # Новое действие сбрасывает предыдущий запрос остановки.
        _pending_stops(context).pop(user.id, None)
        current = _active(context).get(user.id)
        if current:
            if current["duration"] is None and duration is None:
                await msg.reply_text("Тревога уже активна. Для остановки нажмите «Остановить тревогу».", reply_markup=_main_keyboard())
                return
            # Смена режима не создаёт вторую тревогу и не засоряет чат.
            _set_alarm(context, user.id, chat_id, duration)
            if duration is None:
                await msg.reply_text("Тревога продолжится до подтверждённой остановки.", reply_markup=_main_keyboard())
            else:
                await msg.reply_text("Таймер тревоги установлен на 1 минуту.", reply_markup=_main_keyboard())
            return

        mention = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
        try:
            await _send_group(context, f"🚨 {mention} поднял тревогу!", mention=True)
        except GroupBackoff as exc:
            logger.warning("Telegram временно ограничил отправку в группу.")
            await msg.reply_text(f"Тревога НЕ запущена: Telegram ограничил отправку. Повторите через {exc.seconds} с.", reply_markup=_main_keyboard())
            return
        except TelegramError as exc:
            logger.warning("Не удалось отправить начальную тревогу: %s", type(exc).__name__)
            await msg.reply_text("Тревога НЕ запущена. " + _group_error_message(exc), reply_markup=_main_keyboard())
            return

        _set_alarm(context, user.id, chat_id, duration)
        await msg.reply_text("Тревога запущена." if duration is None else "Тревога запущена на 1 минуту.", reply_markup=_main_keyboard())


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Первый этап остановки: только запрос подтверждения."""
    async with context.bot_data["alarm_lock"]:
        if not await _check_access(update, context):
            return
        user_id = update.effective_user.id
        current = _active(context).get(user_id)
        if current is None:
            _pending_stops(context).pop(user_id, None)
            await update.effective_message.reply_text("Нет активной тревоги.", reply_markup=_main_keyboard())
            return
        _pending_stops(context)[user_id] = current["generation"]
        await update.effective_message.reply_text(
            "Точно хотите остановить тревогу?",
            reply_markup=_confirm_keyboard(),
        )


async def confirm_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Второй этап: «Да» останавливает только свою подтверждаемую тревогу."""
    async with context.bot_data["alarm_lock"]:
        if not await _check_access(update, context):
            return
        user_id = update.effective_user.id
        generation = _pending_stops(context).pop(user_id, None)
        if generation is None:
            return  # Обычное «Да» без запроса остановки ничего не делает.
        current = _active(context).get(user_id)
        if current is None or current["generation"] != generation:
            await update.effective_message.reply_text("Запрос остановки устарел.", reply_markup=_main_keyboard())
            return
        _cancel_user(context, user_id)
        reply = "Ваша тревога остановлена."
        if _active(context):
            reply += " Тревога других пользователей остаётся активной."
        await update.effective_message.reply_text(reply, reply_markup=_main_keyboard())


async def decline_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«Нет» закрывает подтверждение, оставляя тревогу активной."""
    async with context.bot_data["alarm_lock"]:
        if not await _check_access(update, context):
            return
        user_id = update.effective_user.id
        generation = _pending_stops(context).pop(user_id, None)
        if generation is None:
            return
        current = _active(context).get(user_id)
        reply = "Тревога продолжает работать." if current and current["generation"] == generation else "Запрос остановки отменён."
        await update.effective_message.reply_text(reply, reply_markup=_main_keyboard())


async def send_warning(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправка предупреждения, пока активна хотя бы одна тревога."""
    async with context.bot_data["alarm_lock"]:
        if not _active(context):
            _cancel_job(context, WARNING_JOB)
            return
        # Членство было проверено при запуске. Уже поднятая тревога
        # продолжает работать и после выхода её инициатора из группы.
        if not context.bot_data.get("admin_ok", False):
            return
        try:
            await _send_group(context, "ВНИМАНИЕ!", wait_for_slot=False)
        except GroupBackoff:
            # Пауза по RetryAfter: продолжаем проверять при следующих вызовах.
            return
        except (Forbidden, BadRequest, ChatMigrated) as exc:
            # Постоянная ошибка: не вводим пользователей в заблуждение.
            logger.error("Отправка тревог остановлена: %s", type(exc).__name__)
            alarms = list(_active(context).items())
            for user_id, _ in alarms:
                _cancel_user(context, user_id)
            for user_id, alarm in alarms:
                # О технической ошибке сообщаем только нынешним участникам.
                if await _membership(context, user_id) is not True:
                    continue
                try:
                    await context.bot.send_message(alarm["chat_id"], "Тревога прервана. " + _group_error_message(exc), reply_markup=_main_keyboard())
                except TelegramError:
                    logger.warning("Не удалось сообщить пользователю об остановке тревоги.")
        except TelegramError as exc:
            # При временной сетевой ошибке пробуем на следующем интервале.
            logger.warning("Ошибка отправки предупреждения: %s", type(exc).__name__)


async def stop_alarm_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Автоматическая остановка именно той тревоги, для которой создан таймер."""
    data = context.job.data
    user_id = data["user_id"]
    async with context.bot_data["alarm_lock"]:
        current = _active(context).get(user_id)
        if not current or current["generation"] != data["generation"]:
            return  # Старый таймер не может остановить новую тревогу.
        chat_id = current["chat_id"]
        _cancel_user(context, user_id)
        if await _membership(context, user_id) is not True:
            return
    try:
        await context.bot.send_message(chat_id=chat_id, text="Тревога завершена.", reply_markup=_main_keyboard())
    except TelegramError:
        logger.warning("Не удалось сообщить о завершении тревоги.")
