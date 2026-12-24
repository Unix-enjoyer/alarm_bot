import asyncio
import datetime
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from telegram.ext import filters

from config import ConfigError, Settings, load_settings
from handlers import (WARNING_JOB, alarm_button, bot_member_changed, checkout, confirm_stop, decline_stop,
                      group_member_changed, send_warning, start, stop, stop_alarm_job)
from main import build_application, on_startup


class FakeJob:
    def __init__(self, queue, name, data):
        self.queue = queue
        self.name = name
        self.data = data

    def schedule_removal(self):
        if self in self.queue.jobs:
            self.queue.jobs.remove(self)


class FakeQueue:
    def __init__(self):
        self.jobs = []

    def get_jobs_by_name(self, name):
        return tuple(j for j in self.jobs if j.name == name)

    def run_repeating(self, callback, *, interval, first, name, data=None):
        job = FakeJob(self, name, data)
        job.interval = interval
        job.first = first
        self.jobs.append(job)
        return job

    def run_once(self, callback, *, when, name, data=None):
        job = FakeJob(self, name, data)
        job.when = when
        self.jobs.append(job)
        return job


def make_update(user_id=101, name="Alice & <Bob>", kind="private"):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=user_id, type=kind),
        effective_user=SimpleNamespace(id=user_id, full_name=name),
        effective_message=msg,
    )


class ConfigTests(unittest.TestCase):
    def test_config_uses_env_file(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=True):
            env = Path(td) / ".env"
            env.write_text('BOT_TOKEN="123456:example-token"\nGROUP_CHAT_ID=-1001234567890\nALLOWED_USER_IDS=11,22\n', encoding="utf-8")
            settings = load_settings(env)
            self.assertEqual(settings.group_chat_id, -1001234567890)
            self.assertEqual(settings.alarm_interval, 3)
            self.assertFalse(hasattr(settings, "allowed_user_ids"))

    def test_invalid_token(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "invalid**", "GROUP_CHAT_ID": "-100123"}, clear=True):
            with self.assertRaises(ConfigError):
                load_settings(Path("nonexistent.env"))

    def test_invalid_group_id(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "123456:example-token", "GROUP_CHAT_ID": "-100**"}, clear=True):
            with self.assertRaises(ConfigError):
                load_settings(Path("nonexistent.env"))

    def test_rate_limit_config(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "123456:example-token", "GROUP_CHAT_ID": "-100123", "ALARM_INTERVAL": "0.5"}, clear=True):
            with self.assertRaises(ConfigError):
                load_settings(Path("nonexistent.env"))

    def test_button_filter_exact_match(self):
        button_filter = filters.Text(["Поднять тревогу"])
        for text, expected in [("Поднять тревогу", True), ("тревогу", False), ("Поднять", False)]:
            msg = Message(1, datetime.datetime.now(datetime.timezone.utc), Chat(123, "private"), text=text)
            self.assertEqual(button_filter.check_update(Update(1, message=msg)), expected)

    def test_confirmation_filters_exact(self):
        yes = filters.Regex(r"(?i)\Aда\Z")
        no = filters.Regex(r"(?i)\Aнет\Z")
        for text, expected in [("Да", (True, False)), ("ДА", (True, False)), ("нет", (False, True)), ("Да, конечно", (False, False))]:
            msg = Message(1, datetime.datetime.now(datetime.timezone.utc), Chat(123, "private"), text=text)
            update = Update(1, message=msg)
            self.assertEqual((bool(yes.check_update(update)), bool(no.check_update(update))), expected)

    def test_real_application_builds_with_jobqueue(self):
        # Локальная сборка приложения, без initialize/getMe и сети.
        proxy_vars = {k: v for k, v in os.environ.items() if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
        with patch.dict(os.environ, proxy_vars, clear=True):
            app = build_application(Settings("123456:example-token", -100123, 3))
            self.assertIsNotNone(app.job_queue)
            self.assertEqual(len(app.handlers[0]), 9)
            async def close_requests():
                for request in app.bot._request:
                    await request.shutdown()
            asyncio.run(close_requests())


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.context = SimpleNamespace(
            bot_data={"settings": Settings("123456:example-token", -100123, 3), "alarm_lock": asyncio.Lock(), "active_alarms": {}, "pending_stops": {}, "admin_ok": True},
            job_queue=FakeQueue(),
            bot=SimpleNamespace(send_message=AsyncMock(), get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member"))),
        )
        self.u = make_update()

    def ready_to_send(self):
        self.context.bot_data["next_group_send_at"] = 0

    async def test_alarm_start_and_warning(self):
        await alarm_button(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        first = self.context.bot.send_message.await_args.kwargs
        self.assertEqual(first["chat_id"], -100123)
        self.assertIn("Alice &amp; &lt;Bob&gt;", first["text"])
        jobs = self.context.job_queue.get_jobs_by_name(WARNING_JOB)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].interval, 3)
        self.ready_to_send()
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_args.kwargs["text"], "ВНИМАНИЕ!")

    async def test_repeated_button_and_stop(self):
        await alarm_button(self.u, self.context)
        await alarm_button(self.u, self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 1)
        self.assertEqual(len(self.context.job_queue.get_jobs_by_name(WARNING_JOB)), 1)
        await stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertEqual(self.u.effective_message.reply_text.await_args.args[0], "Точно хотите остановить тревогу?")
        keyboard = self.u.effective_message.reply_text.await_args.kwargs["reply_markup"].keyboard
        self.assertEqual([b.text for b in keyboard[0]], ["Да", "Нет"])
        await confirm_stop(self.u, self.context)
        self.assertFalse(self.context.bot_data["active_alarms"])
        self.assertFalse(self.context.job_queue.get_jobs_by_name(WARNING_JOB))
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 1)

    async def test_checkout_then_infinite_old_timer_ignored(self):
        await checkout(self.u, self.context)
        old = self.context.job_queue.get_jobs_by_name("stop_101")[0]
        self.assertEqual(old.when, 60)
        await alarm_button(self.u, self.context)
        self.assertFalse(self.context.job_queue.get_jobs_by_name("stop_101"))
        # Имитируем гонку: отменённый таймер уже успел начать выполнение.
        self.context.job = old
        await stop_alarm_job(self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertIsNone(self.context.bot_data["active_alarms"][101]["duration"])

    async def test_checkout_expires(self):
        await checkout(self.u, self.context)
        self.context.job = self.context.job_queue.get_jobs_by_name("stop_101")[0]
        await stop_alarm_job(self.context)
        self.assertFalse(self.context.bot_data["active_alarms"])
        self.assertFalse(self.context.job_queue.get_jobs_by_name(WARNING_JOB))
        self.assertEqual(self.context.bot.send_message.await_args.kwargs["chat_id"], 101)

    async def test_stop_cancels_checkout(self):
        await checkout(self.u, self.context)
        old = self.context.job_queue.get_jobs_by_name("stop_101")[0]
        await stop(self.u, self.context)
        await confirm_stop(self.u, self.context)
        self.assertFalse(self.context.job_queue.get_jobs_by_name("stop_101"))
        self.context.job = old
        await stop_alarm_job(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 1)

    async def test_multiple_users_single_warning_job(self):
        second = make_update(202, "Second")
        await alarm_button(self.u, self.context)
        self.ready_to_send()
        await alarm_button(second, self.context)
        self.assertEqual(len(self.context.job_queue.get_jobs_by_name(WARNING_JOB)), 1)
        await stop(self.u, self.context)
        # «Да» другого участника не может подтвердить чужой запрос.
        await confirm_stop(second, self.context)
        self.assertEqual(set(self.context.bot_data["active_alarms"]), {101, 202})
        await confirm_stop(self.u, self.context)
        self.assertEqual(list(self.context.bot_data["active_alarms"]), [202])
        self.assertTrue(self.context.job_queue.get_jobs_by_name(WARNING_JOB))
        await stop(second, self.context)
        await confirm_stop(second, self.context)
        self.assertFalse(self.context.job_queue.get_jobs_by_name(WARNING_JOB))

    async def test_member_gets_short_start_guide(self):
        await start(self.u, self.context)
        self.context.bot.get_chat_member.assert_awaited_once_with(chat_id=-100123, user_id=101)
        reply = self.u.effective_message.reply_text.await_args
        self.assertIn("Поднять тревогу", reply.args[0])
        self.assertIn("Остановить тревогу", reply.args[0])
        self.assertNotIn("checkout", reply.args[0])
        self.assertEqual(reply.args[0].count("\n"), 1)

    async def test_outsider_cannot_use_any_command(self):
        for status in ("left", "kicked"):
            self.context.bot.get_chat_member.return_value = SimpleNamespace(status=status)
            for callback in (start, alarm_button, stop, checkout, confirm_stop, decline_stop):
                await callback(self.u, self.context)
        self.u.effective_message.reply_text.assert_not_awaited()
        self.context.bot.send_message.assert_not_awaited()
        self.assertFalse(self.context.bot_data["active_alarms"])

    async def test_private_only(self):
        await alarm_button(make_update(202, kind="group"), self.context)
        self.context.bot.get_chat_member.assert_not_awaited()
        self.context.bot.send_message.assert_not_awaited()
        self.assertFalse(self.context.bot_data["active_alarms"])

    async def test_restricted_membership(self):
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="restricted", is_member=False)
        await alarm_button(self.u, self.context)
        self.context.bot.send_message.assert_not_awaited()
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="restricted", is_member=True)
        await alarm_button(self.u, self.context)
        self.context.bot.send_message.assert_awaited_once()

    async def test_membership_api_error_fails_closed(self):
        self.context.bot.get_chat_member.side_effect = NetworkError("timeout")
        await start(self.u, self.context)
        await alarm_button(self.u, self.context)
        self.u.effective_message.reply_text.assert_not_awaited()
        self.context.bot.send_message.assert_not_awaited()
        self.assertFalse(self.context.bot_data["active_alarms"])

    async def test_warning_continues_after_departure(self):
        await alarm_button(self.u, self.context)
        self.ready_to_send()
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="left")
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 2)
        self.assertEqual(self.context.bot.send_message.await_args.kwargs["text"], "ВНИМАНИЕ!")
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertTrue(self.context.job_queue.get_jobs_by_name(WARNING_JOB))

    async def test_active_warning_independent_of_membership_api(self):
        await alarm_button(self.u, self.context)
        self.ready_to_send()
        self.context.bot.get_chat_member.side_effect = NetworkError("timeout")
        checks_before = self.context.bot.get_chat_member.await_count
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 2)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertEqual(self.context.bot.get_chat_member.await_count, checks_before)

    async def test_group_leave_event_keeps_alarm_and_clears_confirmation(self):
        await alarm_button(self.u, self.context)
        await stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["pending_stops"])
        change = SimpleNamespace(chat=SimpleNamespace(id=-100123), new_chat_member=SimpleNamespace(status="left", user=SimpleNamespace(id=101)))
        await group_member_changed(SimpleNamespace(chat_member=change), self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertNotIn(101, self.context.bot_data["pending_stops"])
        self.assertTrue(self.context.job_queue.get_jobs_by_name(WARNING_JOB))

    async def test_decline_keeps_alarm_and_restores_keyboard(self):
        await alarm_button(self.u, self.context)
        await stop(self.u, self.context)
        await decline_stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertNotIn(101, self.context.bot_data["pending_stops"])
        self.assertEqual(self.u.effective_message.reply_text.await_args.args[0], "Тревога продолжает работать.")
        keyboard = self.u.effective_message.reply_text.await_args.kwargs["reply_markup"].keyboard
        self.assertEqual([row[0].text for row in keyboard], ["Поднять тревогу", "Остановить тревогу"])
        await confirm_stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])

    async def test_yes_without_prompt_does_nothing(self):
        await alarm_button(self.u, self.context)
        count = self.u.effective_message.reply_text.await_count
        await confirm_stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertEqual(self.u.effective_message.reply_text.await_count, count)

    async def test_departed_user_must_rejoin_and_confirm(self):
        await alarm_button(self.u, self.context)
        await stop(self.u, self.context)
        change = SimpleNamespace(chat=SimpleNamespace(id=-100123), new_chat_member=SimpleNamespace(status="left", user=SimpleNamespace(id=101)))
        await group_member_changed(SimpleNamespace(chat_member=change), self.context)
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="left")
        count = self.u.effective_message.reply_text.await_count
        await stop(self.u, self.context)
        await confirm_stop(self.u, self.context)
        await decline_stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertEqual(self.u.effective_message.reply_text.await_count, count)
        self.ready_to_send()
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 2)
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        await confirm_stop(self.u, self.context)  # Предыдущее подтверждение уже сброшено.
        self.assertIn(101, self.context.bot_data["active_alarms"])
        await stop(self.u, self.context)
        await confirm_stop(self.u, self.context)
        self.assertFalse(self.context.bot_data["active_alarms"])
        self.assertFalse(self.context.job_queue.get_jobs_by_name(WARNING_JOB))

    async def test_new_alarm_mode_invalidates_previous_prompt(self):
        await alarm_button(self.u, self.context)
        await stop(self.u, self.context)
        await checkout(self.u, self.context)
        await confirm_stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertEqual(self.context.bot_data["active_alarms"][101]["duration"], 60)

    async def test_no_active_alarm_no_confirmation(self):
        await stop(self.u, self.context)
        self.assertEqual(self.u.effective_message.reply_text.await_args.args[0], "Нет активной тревоги.")
        self.assertFalse(self.context.bot_data["pending_stops"])

    async def test_membership_revoked_between_question_and_yes(self):
        await alarm_button(self.u, self.context)
        await stop(self.u, self.context)
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="left")
        await confirm_stop(self.u, self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])

    async def test_other_group_event_does_not_cancel(self):
        await alarm_button(self.u, self.context)
        change = SimpleNamespace(chat=SimpleNamespace(id=-100999), new_chat_member=SimpleNamespace(status="left", user=SimpleNamespace(id=101)))
        await group_member_changed(SimpleNamespace(chat_member=change), self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])

    async def test_bot_demotion_disables_access(self):
        await alarm_button(self.u, self.context)
        change = SimpleNamespace(chat=SimpleNamespace(id=-100123), new_chat_member=SimpleNamespace(status="member"))
        await bot_member_changed(SimpleNamespace(my_chat_member=change), self.context)
        self.assertFalse(self.context.bot_data["admin_ok"])
        self.assertFalse(self.context.bot_data["active_alarms"])
        await alarm_button(self.u, self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 1)

    async def test_timer_does_not_notify_departed_user(self):
        await checkout(self.u, self.context)
        self.context.job = self.context.job_queue.get_jobs_by_name("stop_101")[0]
        self.context.bot.get_chat_member.return_value = SimpleNamespace(status="left")
        await stop_alarm_job(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 1)
        self.assertFalse(self.context.bot_data["active_alarms"])

    async def test_bad_group_does_not_claim_success(self):
        self.context.bot.send_message.side_effect = BadRequest("Chat not found")
        await alarm_button(self.u, self.context)
        self.assertFalse(self.context.bot_data["active_alarms"])
        self.assertIn("НЕ запущена", self.u.effective_message.reply_text.await_args.args[0])

    async def test_rate_limit_backoff(self):
        await alarm_button(self.u, self.context)
        self.ready_to_send()
        self.context.bot.send_message.side_effect = RetryAfter(12)
        await send_warning(self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])
        self.assertGreater(self.context.bot_data["group_backoff_until"], 0)
        calls = self.context.bot.send_message.await_count
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, calls)

    async def test_pacing_skips_too_early_warning(self):
        await alarm_button(self.u, self.context)
        await send_warning(self.context)
        self.assertEqual(self.context.bot.send_message.await_count, 1)

    async def test_network_error_keeps_alarm(self):
        await alarm_button(self.u, self.context)
        self.ready_to_send()
        self.context.bot.send_message.side_effect = NetworkError("timeout")
        await send_warning(self.context)
        self.assertIn(101, self.context.bot_data["active_alarms"])

    async def test_forbidden_stops_and_notifies(self):
        await alarm_button(self.u, self.context)
        self.ready_to_send()
        self.context.bot.send_message.side_effect = [Forbidden("Denied"), None]
        await send_warning(self.context)
        self.assertFalse(self.context.bot_data["active_alarms"])
        self.assertEqual(self.context.bot.send_message.await_args.args[0], 101)


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.application = SimpleNamespace(
            job_queue=FakeQueue(),
            bot_data={"settings": Settings("123456:example-token", -100123, 3), "admin_ok": False},
            bot=SimpleNamespace(
                id=111,
                get_chat=AsyncMock(return_value=SimpleNamespace(id=-100123, type="supergroup")),
                get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator")),
                set_my_commands=AsyncMock(),
            ),
        )

    async def test_admin_required(self):
        self.application.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        with self.assertRaises(ConfigError):
            await on_startup(self.application)
        self.assertFalse(self.application.bot_data["admin_ok"])
        self.application.bot.set_my_commands.assert_not_awaited()

    async def test_default_command_menu_only_public_commands(self):
        await on_startup(self.application)
        self.assertTrue(self.application.bot_data["admin_ok"])
        commands = self.application.bot.set_my_commands.await_args.args[0]
        self.assertEqual([cmd.command for cmd in commands], ["start", "stop"])


if __name__ == "__main__":
    unittest.main()
