import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from bot import check_channel_permissions, check_discussion_permissions
from incidents import CHANNEL_PERMISSIONS, DISCUSSION_PERMISSIONS, REMINDER, CriticalAlerts, retry_operation
from reports import deliver_daily_report, deliver_report
from storage import Storage


ZONE = ZoneInfo("Europe/Moscow")


class IncidentTest(unittest.IsolatedAsyncioTestCase):
    async def test_daily_report_waits_for_pending_updates_before_reserving(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        bot = SimpleNamespace(
            get_webhook_info=AsyncMock(side_effect=[
                SimpleNamespace(pending_update_count=2),
                SimpleNamespace(pending_update_count=0),
            ]),
            send_message=AsyncMock(),
        )
        alerts = CriticalAlerts(storage, set(), ZONE)
        day = date(2026, 12, 2)

        await deliver_daily_report(bot, storage, -10, "example", day, ZONE, alerts)
        self.assertFalse(storage.report_reserved(-10, day.isoformat()))
        bot.send_message.assert_not_awaited()

        await deliver_daily_report(bot, storage, -10, "example", day, ZONE, alerts)
        await deliver_daily_report(bot, storage, -10, "example", day, ZONE, alerts)
        self.assertTrue(storage.report_reserved(-10, day.isoformat()))
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.get_webhook_info.await_count, 2)

    async def test_only_safe_retries_and_three_retry_limit(self):
        method = SendMessage(chat_id=30, text="Пост")
        limited = TelegramRetryAfter(method, "Too Many Requests", retry_after=6)
        network = TelegramNetworkError(method, "Connection reset while reading response")
        create = AsyncMock(side_effect=limited)
        safe = AsyncMock(side_effect=network)
        ambiguous = AsyncMock(side_effect=network)
        with patch("incidents.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(TelegramRetryAfter):
                await retry_operation(create)
            self.assertEqual(create.await_count, 4)
            self.assertEqual([call.args[0] for call in sleep.await_args_list], [6, 6, 6])
            with self.assertRaises(TelegramNetworkError):
                await retry_operation(safe, repeat_safe=True)
            self.assertEqual(safe.await_count, 4)
            with self.assertRaises(TelegramNetworkError):
                await retry_operation(ambiguous)
            self.assertEqual(ambiguous.await_count, 1)

    async def test_alert_deduplicates_across_restart_and_includes_context(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot.db"
            for attempt in range(2):
                storage = Storage(path)
                try:
                    alerts = CriticalAlerts(storage, {101, 102}, ZONE)
                    action = AsyncMock(side_effect=TelegramNetworkError(
                        SendMessage(chat_id=-500, text="Напоминание"), "Response timed out",
                    ))
                    with self.assertLogs("incidents", level="ERROR"):
                        with self.assertRaises(TelegramNetworkError):
                            await alerts.run(
                                bot, REMINDER, "request:9", action,
                                request_id=9, link="https://t.me/example/22",
                            )
                    self.assertEqual(action.await_count, 1)
                finally:
                    storage.db.close()
            self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [101, 102])
            text = bot.send_message.await_args.args[1]
            for part in (REMINDER, "Время —", "Response timed out", "№ 0009", "https://t.me/example/22"):
                self.assertIn(part, text)

    async def test_reports_alert_on_formation_and_never_repeat_an_already_sent_page(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        alerts = CriticalAlerts(storage, {101}, ZONE)
        day = date(2026, 12, 1)
        bot = SimpleNamespace(send_message=AsyncMock())

        with patch("reports.report_pages", side_effect=sqlite3.OperationalError("invalid view")):
            with self.assertLogs("incidents", level="ERROR"):
                with self.assertRaises(sqlite3.OperationalError):
                    await deliver_report(bot, 100, storage, -10, "example", day, ZONE, alerts)
        self.assertIn("Формирование отчёта", bot.send_message.await_args.args[1])

        attempts = []

        async def send(target, text, **kwargs):
            if target == 100:
                attempts.append(text)
                if text == "страница 2":
                    raise TelegramBadRequest(SendMessage(chat_id=target, text=text), "Сообщение отклонено")

        bot.send_message = AsyncMock(side_effect=send)
        with patch("reports.report_pages", return_value=["страница 1", "страница 2"]):
            with self.assertLogs("incidents", level="ERROR"):
                with self.assertRaises(TelegramBadRequest):
                    await deliver_report(bot, 100, storage, -10, "example", day, ZONE, alerts)
        self.assertEqual(attempts, ["страница 1", "страница 2"])
        self.assertIn("Отправка отчёта", bot.send_message.await_args.args[1])

    async def test_permissions_are_reported_again_only_after_recovery(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="left")),
            get_chat=AsyncMock(return_value=SimpleNamespace(
                permissions=SimpleNamespace(can_send_messages=True),
            )),
        )
        alerts = CriticalAlerts(storage, {101}, ZONE)
        unavailable = SimpleNamespace(status="administrator", can_post_messages=False)
        recovered = SimpleNamespace(status="administrator", can_post_messages=True)
        with self.assertLogs("incidents", level="ERROR"):
            for _ in range(2):
                self.assertFalse(await check_channel_permissions(bot, alerts, -10, unavailable))
                await check_discussion_permissions(bot, alerts, -10, -20, 1)
            self.assertTrue(await check_channel_permissions(bot, alerts, -10, recovered))
            await check_discussion_permissions(bot, alerts, -10, -20, 1, SimpleNamespace(status="member"))
            self.assertFalse(await check_channel_permissions(bot, alerts, -10, unavailable))
            await check_discussion_permissions(bot, alerts, -10, -20, 1)
        messages = [call.args[1] for call in bot.send_message.await_args_list]
        self.assertEqual(len(messages), 4)
        self.assertEqual(sum(CHANNEL_PERMISSIONS in message for message in messages), 2)
        self.assertEqual(sum(DISCUSSION_PERMISSIONS in message for message in messages), 2)

    async def test_unassigned_category_alert_contains_request_link(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        bot = SimpleNamespace(send_message=AsyncMock())
        alerts = CriticalAlerts(storage, {101}, ZONE)
        request, _ = storage.reserve_request("old", -10, "Категория без ответственного", "Описание", [])
        storage.record_publication(request["id"], 22, 1796126400)
        with self.assertLogs("incidents", level="ERROR"):
            for _ in range(2):
                await deliver_report(bot, 100, storage, -10, "example", date(2026, 12, 1), ZONE, alerts)
        notifications = [call.args[1] for call in bot.send_message.await_args_list if call.args[0] == 101]
        self.assertEqual(len(notifications), 1)
        self.assertIn("Определение ответственного", notifications[0])
        self.assertIn("№ 0001", notifications[0])
        self.assertIn("https://t.me/example/22", notifications[0])
