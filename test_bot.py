import asyncio
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import Chat, Message, Update

from bot import CONTENT_PROMPT, build_router, main, parse_report_admin_ids, request_caption
from categories import CATEGORIES
from incidents import CriticalAlerts
from reports import report_pages
from storage import STATUS_DONE, STATUS_NEW, STATUS_PLANNED, STATUS_VIEWED, Storage


CHANNEL = -1001234567890
USER = 123
PRIVATE = {"id": USER, "type": "private"}
ACCOUNT = {"id": USER, "is_bot": False, "first_name": "Tester"}
ZONE = ZoneInfo("Europe/Moscow")
NOW = int(datetime.now(ZONE).timestamp())


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.fail_publication = False
        self.member_status = "member"

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("No file downloads expected")

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = method.__api_method__
        if self.fail_publication and name == "sendPhoto" and method.chat_id == CHANNEL:
            raise TelegramNetworkError(method, "Response timed out")
        if name == "getChatMember":
            return SimpleNamespace(status=self.member_status)
        if name in {"answerCallbackQuery", "editMessageCaption", "editMessageText"}:
            return True
        if name == "sendMediaGroup":
            return [
                Message(
                    message_id=len(self.calls) * 10 + index, date=NOW, media_group_id="outgoing-album",
                    chat=Chat(id=method.chat_id, type="private" if method.chat_id == USER else "channel"),
                )
                for index in range(len(method.media))
            ]
        if name in {"sendMessage", "sendPhoto", "sendVideo", "sendDocument"}:
            return Message(
                message_id=len(self.calls), date=NOW,
                chat=Chat(id=method.chat_id, type="private" if method.chat_id == USER else "channel"),
            )
        raise AssertionError(name)


class BotFlowTest(unittest.IsolatedAsyncioTestCase):
    def test_each_category_routes_to_its_assignee(self):
        expected = {
            "Лента (новости, онгоини, офферы etc)": "@annrogozhina",
            "ИИ-ассистент (кнопка, услуги, каталог жизненных ситуаций)": "@serjhzz",
            "Центр уведомлений": "@serjhzz",
            "Сплеш скрин и фотогалерея": "@annrogozhina",
            "Платежи": "@dim345",
            "Профиль и настройки": "@yonjioo",
            "Ачивки": "@oks_asachenko",
            "Авторизация (биометрия и аватары)": "@oks_asachenko",
            "Госдоки и госкан": "@oks_asachenko",
            "Семейный доступ": "@dim345",
            "Другое": "@ya_rouse_love",
        }
        self.assertEqual(CATEGORIES, tuple(expected))
        for category, assignee in expected.items():
            with self.subTest(category=category):
                caption = request_caption(1, category, "Описание", "@user", 42)
                self.assertIn(f"\nОтветственный — {assignee}\n", caption)
                self.assertTrue(caption.splitlines()[-1].startswith("#"))

    def test_invalid_admin_ids_do_not_prevent_startup(self):
        self.assertEqual(parse_report_admin_ids(""), set())
        with self.assertLogs("bot", level="WARNING") as logs:
            self.assertEqual(parse_report_admin_ids("@admin, 123 , 456, 123, 0"), {123, 456})
        self.assertIn("REPORT_ADMIN_IDS", logs.output[0])
        self.assertNotIn("@admin", logs.output[0])

    async def test_publish_reaction_and_admin_report(self):
        await self.check_publication("photo")

    async def test_reject_mixed_album_and_publish_photo_album(self):
        await self.check_publication("album")

    async def test_publish_text_without_media(self):
        await self.check_publication("text")

    async def test_pending_payment_post_with_previous_assignee_can_be_reconciled(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        request, _ = storage.reserve_request("old-payment", CHANNEL, "Платежи", "Описание", [])
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(storage, CHANNEL, "test_channel", set(), ZONE))
        post = Update.model_validate({
            "update_id": 1,
            "channel_post": {
                "message_id": 42, "date": NOW, "chat": {"id": CHANNEL, "type": "channel"},
                "text": request_caption(
                    request["id"], "Платежи", "Описание", None, assignee_override="@ya_rouse_love",
                ),
            },
        })
        async with Bot("123456:fake", session=RecordingSession()) as bot:
            await dispatcher.feed_update(bot, post)
        self.assertEqual(storage.find_request("old-payment")["message_id"], 42)

    async def test_publish_video_with_separate_description(self):
        await self.check_publication("video")

    async def test_private_channel_requires_membership_and_uses_private_links(self):
        await self.check_publication("photo", private_channel=True)

    async def test_dry_startup_accepts_private_channel_numeric_id(self):
        bot = AsyncMock()
        bot.__aenter__.return_value = bot
        bot.get_me.return_value = SimpleNamespace(id=1, username="test_bot")
        bot.get_chat.return_value = SimpleNamespace(
            id=CHANNEL, type="channel", username=None, available_reactions=None, linked_chat_id=None,
        )
        bot.get_chat_member.return_value = SimpleNamespace(status="administrator", can_post_messages=True)
        bot.get_webhook_info.return_value = SimpleNamespace(url="")
        output = StringIO()
        with patch.dict(os.environ, {"BOT_TOKEN": "123456:fake", "CHANNEL": str(CHANNEL)}, clear=True):
            with patch("bot.Bot", return_value=bot), redirect_stdout(output):
                await main(check_only=True)
        bot.get_chat.assert_awaited_once_with(CHANNEL)
        self.assertIn("приватный канал", output.getvalue())
        bot.send_message.assert_not_awaited()

    async def test_ambiguous_publication_alerts_admin_without_resending(self):
        await self.check_publication("photo", fail_publication=True)

    async def check_publication(self, mode, fail_publication=False, private_channel=False):
        with ExitStack() as resources:
            directory = resources.enter_context(tempfile.TemporaryDirectory())
            storage = Storage(Path(directory) / "bot.db")
            resources.callback(storage.db.close)
            session = RecordingSession()
            session.fail_publication = fail_publication
            username = None if private_channel else "test_channel"
            invite = "https://t.me/+example_invite" if private_channel else None
            link_base = "https://t.me/c/1234567890" if private_channel else "https://t.me/test_channel"
            async with Bot("123456:fake", session=session) as bot:
                dispatcher = Dispatcher()
                dispatcher.include_router(build_router(
                    storage, CHANNEL, username, {USER}, ZONE, album_delay=0.1, invite_link=invite,
                    alerts=CriticalAlerts(storage, {900} if fail_publication else {}, ZONE),
                ))
                update_id = 0
                account = (dict(ACCOUNT, first_name="Иван", last_name="Иванов") if mode == "album"
                           else dict(ACCOUNT, username="test_user"))

                async def update(**fields):
                    nonlocal update_id
                    update_id += 1
                    await dispatcher.feed_update(bot, Update.model_validate({"update_id": update_id, **fields}))

                async def message(**fields):
                    await update(message=dict(fields, message_id=update_id + 1, date=NOW,
                                              chat=PRIVATE, **{"from": account}))

                async def click(data):
                    await update(callback_query={
                        "id": str(update_id + 1), "from": account, "chat_instance": "test",
                        "data": data, "message": {"message_id": 99, "date": NOW, "chat": PRIVATE},
                    })

                await message(text="/start")
                await message(text="/id")
                self.assertEqual(session.calls[-1].text, f"Ваш Telegram ID — {USER}")
                if private_channel:
                    session.member_status = "left"
                await message(text="Новое обращение")
                if private_channel:
                    blocked = session.calls[-1]
                    self.assertIn("необходимо вступить", blocked.text)
                    [[recheck_button]] = blocked.reply_markup.inline_keyboard
                    self.assertIsNone(recheck_button.url)
                    self.assertEqual(recheck_button.text, "Проверить подписку")
                    session.member_status = "member"
                    await click(recheck_button.callback_data)
                buttons = session.calls[-1].reply_markup.inline_keyboard
                self.assertEqual([row[0].text for row in buttons], list(CATEGORIES))
                self.assertEqual(len(buttons), 11)
                await click(buttons[2][0].callback_data)
                self.assertEqual(session.calls[-1].text, CONTENT_PROMPT)
                self.assertIsNone(session.calls[-1].reply_markup)
                photo = [{
                    "file_id": "test-photo", "file_unique_id": "unique", "width": 100, "height": 100,
                }]
                video = {
                    "file_id": "test-video", "file_unique_id": "unique-video",
                    "width": 100, "height": 100, "duration": 1,
                }
                description = "Не открывается экран входа"
                if mode == "album":
                    await message(photo=photo, media_group_id="mixed-album", caption=description)
                    await message(media_group_id="mixed-album", video=video)
                    await asyncio.sleep(0.15)
                    self.assertIn("вложений одного типа", session.calls[-1].text)
                    self.assertIsNone(session.calls[-1].reply_markup)
                    await message(photo=photo, media_group_id="photo-album")
                    await message(photo=[dict(photo[0], file_id="second-photo")],
                                  media_group_id="photo-album", caption=description)
                    await asyncio.sleep(0.15)
                elif mode == "photo":
                    await message(photo=photo, caption=description)
                else:
                    if mode == "video":
                        await message(video=video)
                        self.assertIn("Добавьте описание", session.calls[-1].text)
                        self.assertIsNone(session.calls[-1].reply_markup)
                    await message(text=description)
                contact = "Иван Иванов" if mode == "album" else "@test_user"
                send_button = session.calls[-1].reply_markup.inline_keyboard[0][0]
                self.assertEqual(send_button.text, "Отправить")
                if private_channel:
                    session.member_status = "left"
                    await click(send_button.callback_data)
                    self.assertIn("необходимо вступить", session.calls[-1].text)
                    self.assertIsNone(storage.db.execute("SELECT id FROM requests").fetchone())
                    session.member_status = "member"
                    await click(session.calls[-1].reply_markup.inline_keyboard[-1][0].callback_data)
                    self.assertIn("Подписка подтверждена", session.calls[-1].text)
                if fail_publication:
                    with self.assertLogs("incidents", level="ERROR"):
                        await click(send_button.callback_data)
                        await click(send_button.callback_data)
                    sends = [call for call in session.calls if call.__api_method__ == "sendPhoto"
                             and call.chat_id == CHANNEL]
                    self.assertEqual(len(sends), 1)
                    notices = [call for call in session.calls if call.__api_method__ == "sendMessage"
                               and call.chat_id == 900]
                    self.assertEqual(len(notices), 1)
                    self.assertIn("Публикация обращения", notices[0].text)
                    self.assertIn("№ 0001", notices[0].text)
                    self.assertEqual(storage.db.execute("SELECT posting FROM requests").fetchone()[0], "pending")
                    return
                await click(send_button.callback_data)
                await click(send_button.callback_data)
                expected_method = {
                    "album": "sendMediaGroup", "photo": "sendPhoto",
                    "text": "sendMessage", "video": "sendVideo",
                }[mode]
                sends = [call for call in session.calls if call.__api_method__ == expected_method
                         and call.chat_id == CHANNEL]
                self.assertEqual(len(sends), 1)
                edit_method = "editMessageText" if mode == "text" else "editMessageCaption"
                edits = [call for call in session.calls if call.__api_method__ == edit_method]
                body = edits[0].text if mode == "text" else edits[0].caption
                self.assertIn(f"ID сообщения — {edits[0].message_id}", body)
                self.assertIn(f"{link_base}/{edits[0].message_id}", session.calls[-1].text)
                self.assertIn(f"Контакт — {contact}", body)
                self.assertIn("Категория — Центр уведомлений", body)
                self.assertIn("Ответственный — @serjhzz", body)
                self.assertTrue(body.endswith("\n\n#уведомления_и_онгоины"))
                request = storage.requests_for_period(CHANNEL, NOW - 1, NOW + 1)[0]
                self.assertEqual(request["contact"], contact)
                if mode == "album":
                    public_album = sends[0]
                    private_album = next(call for call in session.calls
                                         if call.__api_method__ == expected_method and call.chat_id == USER)
                    for call in (private_album, public_album):
                        self.assertEqual(
                            [(item.type, item.media) for item in call.media],
                            [("photo", "test-photo"), ("photo", "second-photo")],
                        )
                        self.assertIn("Не открывается экран входа", call.media[0].caption)
                        self.assertIn(f"Контакт — {contact}", call.media[0].caption)
                        self.assertIn("Ответственный — @serjhzz", call.media[0].caption)
                        self.assertTrue(all(item.caption is None for item in call.media[1:]))
                    self.assertEqual(edits[0].message_id, (session.calls.index(public_album) + 1) * 10)

                async def react(*emoji):
                    await update(message_reaction_count={
                        "chat": {"id": CHANNEL, "type": "channel"},
                        "message_id": edits[0].message_id, "date": NOW,
                        "reactions": [{"type": {"type": "emoji", "emoji": item}, "total_count": 1}
                                      for item in emoji],
                    })

                for emoji, status in [
                    (("👀",), STATUS_VIEWED),
                    (("👀", "✍️", "🤝"), STATUS_DONE),
                    (("👀", "✍️"), STATUS_PLANNED),
                    (("👀",), STATUS_VIEWED),
                    ((), STATUS_NEW),
                ]:
                    await react(*emoji)
                    request = storage.requests_for_period(CHANNEL, NOW - 1, NOW + 1)[0]
                    self.assertEqual(request["status"], status)
                await react("🤝")
                await message(text="/report")
                self.assertIn("Всего: 0", session.calls[-1].text)
                self.assertNotIn(f"{link_base}/{edits[0].message_id}", session.calls[-1].text)
                await react("✍")
                self.assertEqual(storage.requests_for_period(CHANNEL, NOW - 1, NOW + 1)[0]["status"], STATUS_PLANNED)
                await message(text="/report")
                self.assertIn("Всего: 0", session.calls[-1].text)
                await react("👀")
                await message(text="/report")
                self.assertIn("👀 Просмотрено, но не зафиксировано решение", session.calls[-1].text)
                self.assertIn(f"{link_base}/{edits[0].message_id}", session.calls[-1].text)

    def test_existing_database_migrates_viewed_status(self):
        with ExitStack() as resources:
            directory = resources.enter_context(tempfile.TemporaryDirectory())
            path = Path(directory) / "bot.db"
            old_storage = Storage(path)
            try:
                request, _ = old_storage.reserve_request("old", CHANNEL, "Другое", "Описание", [])
                old_storage.record_publication(request["id"], 10, NOW)
                old_storage.record_reactions(CHANNEL, 10, "user:1", eyes=True, handshake=False, planned=False)
                old_storage.db.execute("ALTER TABLE reactions DROP COLUMN planned")
                with old_storage.db:
                    old_storage.db.execute("UPDATE requests SET status = 'В работе'")
            finally:
                old_storage.db.close()

            storage = Storage(path)
            resources.callback(storage.db.close)
            self.assertEqual(storage.find_request("old")["status"], STATUS_VIEWED)
            storage.record_reactions(CHANNEL, 10, "user:2", eyes=False, handshake=False, planned=True)
            self.assertEqual(storage.find_request("old")["status"], STATUS_PLANNED)
            storage.record_reactions(CHANNEL, 10, "user:2", eyes=False, handshake=False, planned=False)
            self.assertEqual(storage.find_request("old")["status"], STATUS_VIEWED)

    def test_existing_database_preserves_requests_without_contacts(self):
        with ExitStack() as resources:
            directory = resources.enter_context(tempfile.TemporaryDirectory())
            path = Path(directory) / "bot.db"
            old_storage = Storage(path)
            try:
                old_storage.reserve_request("old", CHANNEL, "Главный экран", "Описание", [("photo", "file")])
                old_storage.db.execute("ALTER TABLE requests DROP COLUMN contact")
            finally:
                old_storage.db.close()

            storage = Storage(path)
            resources.callback(storage.db.close)
            request = storage.find_request("old")
            self.assertEqual(request["category"], "Главный экран")
            self.assertIsNone(request["contact"])
            self.assertEqual(
                request_caption(request["id"], request["category"], request["description"], request["contact"]),
                "Обращение № 0001\nКатегория — Главный экран\nОписание — Описание",
            )

    def test_report_splits_unprocessed_and_viewed_with_unique_assignees_per_section(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        day = datetime(2026, 11, 30, 12, tzinfo=ZONE)
        previous_day = day - timedelta(days=1)
        next_day = day + timedelta(days=1)

        cases = (
            (10, "Авторизация", previous_day, (False, False, False), CHANNEL),
            (11, "Платежи", day, (False, False, False), CHANNEL),
            (12, "Платежи", previous_day, (False, False, False), CHANNEL),
            (13, "Семейный доступ", day, (True, False, False), CHANNEL),
            (14, "Профиль и настройки", previous_day, (True, False, False), CHANNEL),
            (15, "Центр уведомлений", day, (False, False, False), CHANNEL - 1),
            (16, "Семейный доступ", day, (False, False, False), CHANNEL),
            (17, "Госдоки и госкан", previous_day, (False, False, False), CHANNEL),
            (18, "Платежи", previous_day, (True, False, False), CHANNEL),
            (19, "Профиль и настройки", day, (True, True, False), CHANNEL),
            (20, "Сплеш скрин и фотогалерея", day, (True, False, True), CHANNEL),
            (21, "Другое", next_day, (False, False, False), CHANNEL),
        )
        for message_id, category, published_at, reactions, channel_id in cases:
            request, _ = storage.reserve_request(str(message_id), channel_id, category, "Описание", [])
            storage.record_publication(request["id"], message_id, int(published_at.timestamp()))
            storage.record_reactions(channel_id, message_id, "total", *reactions)
        storage.reserve_request("pending", CHANNEL, "Другое", "Не опубликовано", [])

        report = "\n".join(report_pages(storage, CHANNEL, "test_channel", day.date(), ZONE))
        self.assertIn("Всего: 8 · ⚪ Сегодня: 2 · ⚪ Прошлые периоды: 3 · 👀 3", report)
        pending, viewed = report.split("👀 Просмотрено, но не зафиксировано решение", 1)
        today, backlog = pending.split("⚪ Не обработано за прошлые периоды", 1)
        self.assertIn("⚪ Не обработано за сегодня", today)
        for section, message_ids, assignees in (
            (today, (11, 16), "@dim345"),
            (backlog, (10, 12, 17), "@oks_asachenko, @dim345"),
            (viewed, (13, 14, 18), "@dim345, @yonjioo"),
        ):
            for message_id in message_ids:
                link = f"https://t.me/test_channel/{message_id}"
                self.assertIn(link, section)
                self.assertEqual(report.count(link), 1)
            self.assertTrue(section.rstrip().endswith(f"Ответственные — {assignees}"))
        for message_id in (15, 19, 20, 21):
            self.assertNotIn(f"https://t.me/test_channel/{message_id}", report)
        self.assertNotIn("Не опубликовано", report)
        self.assertNotIn("@ya_rouse_love", report)

        later = next_day.date() + timedelta(days=1)
        backlog_only = "\n".join(report_pages(storage, CHANNEL, "test_channel", later, ZONE))
        self.assertIn("Всего: 9 · ⚪ Сегодня: 0 · ⚪ Прошлые периоды: 6 · 👀 3", backlog_only)

    def test_report_checks_reactions_even_if_saved_status_is_stale(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        day = datetime(2026, 12, 3, 10, tzinfo=ZONE)
        for message_id in range(31, 37):
            request, _ = storage.reserve_request(str(message_id), CHANNEL, "Другое", "Описание", [])
            storage.record_publication(request["id"], message_id, int(day.timestamp()))
        storage.record_reactions(CHANNEL, 31, "total", False, True, False)
        storage.record_reactions(CHANNEL, 32, "total", True, False, True)
        storage.record_reactions(CHANNEL, 33, "total", False, False, False, has_reaction=True)
        storage.record_reactions(CHANNEL, 34, "total", True, False, False, other_reaction=True)
        storage.record_reactions(CHANNEL, 35, "total", True, False, False)
        with storage.db:
            storage.db.execute("UPDATE requests SET status = ? WHERE message_id = 31", (STATUS_NEW,))
            storage.db.execute("UPDATE requests SET status = ? WHERE message_id = 32", (STATUS_VIEWED,))

        report = "\n".join(report_pages(storage, CHANNEL, "test_channel", day.date(), ZONE))
        self.assertIn("Всего: 2 · ⚪ Сегодня: 1 · ⚪ Прошлые периоды: 0 · 👀 1", report)
        for message_id in range(31, 35):
            self.assertNotIn(f"https://t.me/test_channel/{message_id}", report)
        today, viewed = report.split("👀 Просмотрено, но не зафиксировано решение", 1)
        self.assertIn("https://t.me/test_channel/36", today)
        self.assertIn("https://t.me/test_channel/35", viewed)

    def test_individual_update_and_delayed_snapshot_preserve_latest_reactions(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        request, _ = storage.reserve_request("test", CHANNEL, "Платежи", "Описание", [])
        storage.record_publication(request["id"], 42, NOW)
        storage.record_reactions(CHANNEL, 42, "total", True, False, True, changed_at=NOW + 20)
        storage.record_reactions(CHANNEL, 42, "user:10", True, False, False, changed_at=NOW + 21)
        storage.record_reactions(CHANNEL, 42, "total", False, False, False, changed_at=NOW + 19)
        self.assertEqual(storage.find_request("test")["status"], STATUS_PLANNED)
        self.assertEqual(storage.requests_for_report(CHANNEL, NOW + 100), [])

        storage.record_reactions(CHANNEL, 42, "total", True, False, False, changed_at=NOW + 22)
        self.assertEqual(storage.find_request("test")["status"], STATUS_VIEWED)
        self.assertEqual(storage.requests_for_report(CHANNEL, NOW + 100)[0]["has_eyes"], 1)
        storage.record_reactions(CHANNEL, 42, "user:10", False, True, False, changed_at=NOW + 21)
        self.assertEqual(storage.find_request("test")["status"], STATUS_VIEWED)

    def test_report_keeps_late_requests_and_splits_long_lists(self):
        storage = Storage(Path(":memory:"))
        self.addCleanup(storage.db.close)
        late = datetime(2026, 11, 27, 23, 59, 58, tzinfo=ZONE)
        for number in range(80):
            request, _ = storage.reserve_request(
                str(number), CHANNEL, "Лента", "Текст " * 30, [("photo", "file")],
            )
            storage.record_publication(request["id"], number + 1, int(late.timestamp()))
        pages = report_pages(storage, CHANNEL, "test_channel", late.date(), ZONE)
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page.encode("utf-16-le")) <= 8192 for page in pages))
        self.assertIn("Всего: 80", pages[0])
        self.assertIn("https://t.me/test_channel/80", pages[-1])
        self.assertTrue(pages[-1].endswith("Ответственные — @annrogozhina"))
        self.assertEqual("\n".join(pages).count("Ответственные —"), 1)
        self.assertTrue(storage.reserve_report(CHANNEL, late.date().isoformat()))
        self.assertFalse(storage.reserve_report(CHANNEL, late.date().isoformat()))
