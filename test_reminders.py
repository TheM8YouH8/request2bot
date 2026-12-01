import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Update

from bot import build_router
from incidents import CriticalAlerts
from reminders import UNREACTED, VIEWED, build_discussion_router, send_due_reminders
from storage import Storage


ZONE = ZoneInfo("Europe/Moscow")
CHANNEL = -1001234567890
DISCUSSION = -1001234567891


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "bot.db"
        self.storage = Storage(self.path)
        self.addCleanup(lambda: self.storage.db.close())
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.clock = datetime(2026, 12, 4, 17, tzinfo=ZONE)  # Friday

    def publish(self, message_id=22, *, mapped=True):
        row, _ = self.storage.reserve_request(str(message_id), CHANNEL, "Платежи", "Описание", [])
        self.storage.record_publication(row["id"], message_id, int(self.clock.timestamp()))
        if mapped:
            self.storage.record_discussion_post(CHANNEL, message_id, DISCUSSION, message_id + 100)
        return row["id"]

    async def tick(self):
        await send_due_reminders(
            self.bot, self.storage, CHANNEL, None, DISCUSSION, CriticalAlerts(self.storage, {}, ZONE),
            lambda: self.clock,
        )

    async def test_unreacted_waits_three_hours_then_repeats_until_any_reaction(self):
        self.clock = self.clock.replace(hour=9)
        self.publish()
        self.clock = self.clock.replace(hour=11, minute=59)
        await self.tick()
        self.bot.send_message.assert_not_awaited()
        self.clock = self.clock.replace(hour=12, minute=0)
        await self.tick()
        self.bot.send_message.assert_awaited_once()
        first = self.bot.send_message.await_args
        self.assertEqual(first.args[0], DISCUSSION)
        self.assertIn("@ya_rouse_love", first.args[1])
        self.assertEqual(first.kwargs["reply_parameters"].message_id, 122)
        self.assertFalse(first.kwargs["reply_parameters"].allow_sending_without_reply)

        self.clock = self.clock.replace(hour=15)
        await self.tick()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.storage.record_reactions(CHANNEL, 22, "total", False, False, False, has_reaction=True)
        self.clock = self.clock.replace(hour=18)
        await self.tick()
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_overdue_reminders_cross_weekend_once_and_survive_restart(self):
        request_id = self.publish()
        self.clock = self.clock.replace(hour=20)
        await self.tick()
        self.clock = self.clock.replace(day=5, hour=12)
        await self.tick()
        self.clock = self.clock.replace(day=7, hour=8, minute=59)
        await self.tick()
        self.bot.send_message.assert_not_awaited()
        self.clock = self.clock.replace(hour=9, minute=0)
        await self.tick()
        self.bot.send_message.assert_awaited_once()
        self.storage.db.close()
        self.storage = Storage(self.path)
        await self.tick()
        self.bot.send_message.assert_awaited_once()
        self.clock = self.clock.replace(hour=12)
        await self.tick()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.storage.reply_targets(CHANNEL, DISCUSSION, UNREACTED, request_id)[0]["sent_at"],
                         int(self.clock.timestamp()))

    async def test_discussion_mapping_and_custom_reaction_from_telegram_updates(self):
        self.clock = self.clock.replace(hour=9)
        self.publish(mapped=False)
        date = int(self.clock.timestamp())
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(self.storage, CHANNEL, None, set(), ZONE))
        dispatcher.include_router(build_discussion_router(self.storage, CHANNEL, DISCUSSION))
        async with Bot("123456:fake") as bot:
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": 1,
                "message": {
                    "message_id": 122, "date": date, "chat": {"id": DISCUSSION, "type": "supergroup"},
                    "is_automatic_forward": True, "text": "Пересланный пост",
                    "forward_origin": {
                        "type": "channel", "chat": {"id": CHANNEL, "type": "channel"},
                        "message_id": 22, "date": date,
                    },
                },
            }))
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": 2,
                "message_reaction_count": {
                    "chat": {"id": CHANNEL, "type": "channel"}, "message_id": 22, "date": date,
                    "reactions": [{"type": {"type": "custom_emoji", "custom_emoji_id": "42"}, "total_count": 1}],
                },
            }))
        self.clock = self.clock.replace(hour=12)
        row, = self.storage.reply_targets(CHANNEL, DISCUSSION, UNREACTED)
        self.assertTrue(row["reacted"])
        self.assertEqual(row["discussion_message_id"], 122)
        await self.tick()
        self.bot.send_message.assert_not_awaited()

    async def test_viewed_uses_original_reaction_time_and_stops_on_terminal_reaction(self):
        self.clock = self.clock.replace(hour=17)
        request_id = self.publish()
        observed = int(self.clock.timestamp())
        self.storage.record_reactions(CHANNEL, 22, "user:1", True, False, False, changed_at=observed)
        self.storage.record_reactions(CHANNEL, 22, "user:2", True, False, False, changed_at=observed + 3600)
        self.clock = self.clock.replace(day=7, hour=20)
        self.storage.record_reactions(CHANNEL, 22, "user:3", False, False, True)
        await self.tick()
        self.bot.send_message.assert_not_awaited()
        self.storage.record_reactions(CHANNEL, 22, "user:3", False, False, False)
        row, = self.storage.reply_targets(CHANNEL, DISCUSSION, VIEWED, request_id)
        self.assertEqual(row["eyes_since"], observed)
        await self.tick()
        self.assertIn("👀 более 24 часов", self.bot.send_message.await_args.args[1])

    async def test_safe_retry_rechecks_working_window(self):
        self.clock = self.clock.replace(hour=15)
        self.publish()
        method = SendMessage(chat_id=DISCUSSION, text="Напоминание")
        self.bot.send_message.side_effect = [TelegramRetryAfter(method, "Rate limited", retry_after=60), None]
        self.clock = self.clock.replace(hour=18, minute=59)

        async def cross_boundary(delay):
            self.clock = self.clock.replace(hour=19, minute=0)

        with patch("incidents.asyncio.sleep", side_effect=cross_boundary):
            await self.tick()
        self.bot.send_message.assert_awaited_once()
        self.clock = self.clock.replace(day=7, hour=9)
        await self.tick()
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_ambiguous_send_is_not_repeated_in_the_same_interval(self):
        self.clock = self.clock.replace(hour=9)
        self.publish()
        method = SendMessage(chat_id=DISCUSSION, text="Напоминание")
        self.bot.send_message.side_effect = TelegramNetworkError(method, "Response timed out")
        self.clock = self.clock.replace(hour=12)
        with self.assertLogs("incidents", level="ERROR"):
            await self.tick()
        self.storage.db.close()
        self.storage = Storage(self.path)
        await self.tick()
        self.bot.send_message.assert_awaited_once()
