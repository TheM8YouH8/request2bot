import argparse
import asyncio
import logging
import os
import re
from contextlib import suppress
from datetime import datetime, time
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    KeyboardButton,
    Message,
    MessageReactionCountUpdated,
    MessageReactionUpdated,
    ReactionTypeEmoji,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

from reports import report_pages, run_schedule, send_report
from storage import Storage


CATEGORY_ROUTING = {
    "Лента (новости, онгоини, офферы etc)": ("#лента", "@annrogozhina"),
    "ИИ-ассистент (кнопка, услуги, каталог жизненных ситуаций)": ("#ии_ассистент", "@serjhzz"),
    "Центр уведомлений": ("#уведомления_и_онгоины", "@serjhzz"),
    "Сплеш скрин и фотогалерея": ("#сплеш_и_фотогалерея", "@annrogozhina"),
    "Платежи": ("#платежи", "@ya_rouse_love"),
    "Профиль и настройки": ("#профиль_и_настройки", "@yonjioo"),
    "Ачивки": ("#ачивки", "@oks_asachenko"),
    "Авторизация (биометрия и аватары)": ("#авторизация", "@oks_asachenko"),
    "Госдоки и госкан": ("#госдоки_и_госкан", "@oks_asachenko"),
    "Семейный доступ": ("#семейный_доступ", "@dim345"),
    "Другое": ("#другое", "@ya_rouse_love"),
}
LEGACY_CATEGORY_TAGS = {
    "Лента (новости, офферы etc)": "#лента",
    "ИИ-ассистент (кнопка, услуги)": "#ии_ассистент",
    "Уведомления и онгоинги": "#уведомления_и_онгоины",
    "Авторизация": "#авторизация",
}
CATEGORIES = tuple(CATEGORY_ROUTING)
NEW = "Новое обращение"
REPORT = "Отчёт за сегодня"
DESCRIPTION_LIMIT = 850
CAPTION_LIMIT = 1024
MAX_STORED_ID = 2**63 - 1
MAX_ATTACHMENTS = 10
CONTENT_PROMPT = (
    "Опишите проблему. При необходимости приложите скриншоты или видео. "
    "В одном сообщении допустимы либо только фото, либо только видео. "
    "При необходимости приложить и то, и другое, дополнительные материалы "
    "можно прикрепить в комментарии к обращению."
)
PHOTO_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv"}
log = logging.getLogger(__name__)


class Form(StatesGroup):
    category = State()
    content = State()
    review = State()


def menu(is_admin):
    rows = [[KeyboardButton(text=NEW)]]
    if is_admin:
        rows.append([KeyboardButton(text=REPORT)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def parse_report_admin_ids(raw):
    admin_ids = set()
    invalid_count = 0
    for item in raw.split(","):
        value = item.strip()
        if not value:
            continue
        user_id = int(value) if re.fullmatch(r"[0-9]{1,16}", value) else 0
        if user_id:
            admin_ids.add(user_id)
        else:
            invalid_count += 1
    if invalid_count:
        log.warning(
            "REPORT_ADMIN_IDS: пропущено некорректных значений — %s. "
            "Укажите числовые Telegram ID через запятую. Свой ID можно узнать командой /id.",
            invalid_count,
        )
    return admin_ids


def request_details(category, description, contact, assignee=None):
    text = f"Категория — {category}\nОписание — {description}"
    if contact:
        text += f"\nКонтакт — {contact}"
    if assignee:
        text += f"\nОтветственный — {assignee}"
    return text


def routing_for_category(category):
    return CATEGORY_ROUTING.get(category, (LEGACY_CATEGORY_TAGS.get(category), None))


def request_caption(number, category, description, contact, message_id=None, *, include_assignee=True):
    tag, assignee = routing_for_category(category)
    details = request_details(category, description, contact, assignee if include_assignee else None)
    text = f"Обращение № {number:04d}\n{details}"
    if message_id is not None:
        text += f"\nID сообщения — {message_id}"
    if tag:
        text += f"\n\n{tag}"
    return text


def media_attachment(message):
    if message.photo:
        return "photo", "photo", message.photo[-1].file_id
    if message.video:
        return "video", "video", message.video.file_id
    if message.document:
        suffix = Path(message.document.file_name or "").suffix.lower()
        if suffix in PHOTO_SUFFIXES:
            return "photo", "document", message.document.file_id
        if suffix in VIDEO_SUFFIXES:
            return "video", "document", message.document.file_id
    return None


async def send_content(bot, target, attachments, caption, markup=None):
    if not attachments:
        return await bot.send_message(target, caption, reply_markup=markup)
    if len(attachments) == 1:
        kind, file_id = attachments[0]
        send = {"photo": bot.send_photo, "video": bot.send_video, "document": bot.send_document}[kind]
        return await send(target, file_id, caption=caption, reply_markup=markup)

    types = {"photo": InputMediaPhoto, "video": InputMediaVideo, "document": InputMediaDocument}
    album = [
        types[kind](media=file_id, caption=caption if index == 0 else None)
        for index, (kind, file_id) in enumerate(attachments)
    ]
    posts = await bot.send_media_group(target, album)
    return posts[0]


async def complete_post(bot, storage, request):
    caption_fields = (
        request["id"], request["category"], request["description"], request["contact"], request["message_id"],
    )
    caption = request_caption(*caption_fields)
    try:
        if request["media_kind"] == "text":
            await bot.edit_message_text(
                caption, chat_id=request["channel_id"], message_id=request["message_id"],
            )
        else:
            # Older requests were accepted with fewer fields in the caption.
            if len(caption.encode("utf-16-le")) > 2 * CAPTION_LIMIT:
                caption = request_caption(*caption_fields, include_assignee=False)
                tag, _ = routing_for_category(request["category"])
                if tag and len(caption.encode("utf-16-le")) > 2 * CAPTION_LIMIT:
                    caption = caption.removesuffix(f"\n\n{tag}")
            await bot.edit_message_caption(
                chat_id=request["channel_id"], message_id=request["message_id"], caption=caption,
            )
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message.lower():
            log.warning("Не удалось обновить подпись обращения № %s", request["id"])
            return
    except TelegramAPIError as error:
        log.warning("Не удалось обновить подпись обращения № %s (%s)",
                    request["id"], type(error).__name__)
        return
    storage.finish_caption(request["id"])


def build_router(storage, channel_id, username, admin_ids, zone, album_delay=1.0):
    router = Router()
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")
    album_tasks = {}

    def cancel_album(chat_id):
        if task := album_tasks.pop(chat_id, None):
            task.cancel()

    @router.shutdown()
    async def stop_albums():
        tasks = list(album_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @router.message(CommandStart())
    async def welcome(message: Message):
        await message.answer("Здесь можно сообщить о дефекте.",
                             reply_markup=menu(message.from_user.id in admin_ids))

    @router.message(Command("id"))
    async def own_id(message: Message):
        await message.answer(f"Ваш Telegram ID — {message.from_user.id}")

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        cancel_album(message.chat.id)
        await state.clear()
        await message.answer("Заполнение отменено.",
                             reply_markup=menu(message.from_user.id in admin_ids))

    @router.message(Command("report"))
    @router.message(F.text == REPORT)
    async def today(message: Message, bot: Bot):
        if message.from_user.id not in admin_ids:
            await message.answer("Отчёт доступен администраторам.")
            return
        now = datetime.now(zone)
        await send_report(bot, message.chat.id,
                          report_pages(storage, channel_id, username, now.date(), zone))

    async def ask_category(message, state):
        cancel_album(message.chat.id)
        confirmation = uuid4().hex
        await state.set_state(Form.category)
        await state.set_data({"confirmation": confirmation})
        buttons = [
            [InlineKeyboardButton(text=category, callback_data=f"category:{confirmation}:{index}")]
            for index, category in enumerate(CATEGORIES)
        ]
        await message.answer("Где обнаружили дефект?",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    @router.message(Command("new"))
    @router.message(F.text == NEW)
    async def start_form(message: Message, state: FSMContext):
        await ask_category(message, state)

    @router.callback_query(Form.category, F.data.startswith("category:"))
    async def choose_category(callback: CallbackQuery, state: FSMContext):
        match = re.fullmatch(r"category:([0-9a-f]{32}):([0-9]{1,2})", callback.data)
        draft = await state.get_data()
        if not match or match[1] != draft["confirmation"] or int(match[2]) >= len(CATEGORIES):
            await callback.answer("Эта кнопка устарела.")
            return
        await callback.answer()
        await state.update_data(category=CATEGORIES[int(match[2])])
        await state.set_state(Form.content)
        await callback.message.answer(CONTENT_PROMPT)

    async def preview(message, state, bot):
        draft = await state.get_data()
        parts = sorted(draft.get("media", {}).values(), key=lambda part: part.message_id)
        attachments = [media_attachment(part) for part in parts]
        if (len(parts) > MAX_ATTACHMENTS or any(item is None for item in attachments)
                or len({item[0] for item in attachments}) > 1
                or len({kind == "document" for _, kind, _ in attachments}) > 1):
            await state.update_data(media={}, media_group_id=None)
            await message.answer(
                f"Пришлите описание и до {MAX_ATTACHMENTS} вложений одного типа.\n\n{CONTENT_PROMPT}"
            )
            return
        text = draft.get("description") or "\n\n".join(
            part.caption.strip() for part in parts if part.caption and part.caption.strip()
        )
        if not text:
            await message.answer("Добавьте описание проблемы текстом.")
            return
        user = message.from_user
        contact = f"@{user.username}" if user.username else user.full_name
        limit = DESCRIPTION_LIMIT
        if attachments:
            # Reserve room for the profile, assignee, both identifiers, and the hashtag.
            overhead = request_caption(MAX_STORED_ID, draft["category"], "", contact, MAX_STORED_ID)
            limit = min(limit, CAPTION_LIMIT - len(overhead.encode("utf-16-le")) // 2)
        if len(text.encode("utf-16-le")) > 2 * limit:
            await message.answer(f"Сократите описание до {limit} символов и отправьте его текстом.")
            return
        attachments = [(kind, file_id) for _, kind, file_id in attachments]
        confirmation = draft["confirmation"]
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Отправить", callback_data=f"send:{confirmation}"),
            InlineKeyboardButton(text="Исправить", callback_data=f"edit:{confirmation}"),
            InlineKeyboardButton(text="Отменить", callback_data=f"cancel:{confirmation}"),
        ]])
        await state.update_data(description=text, contact=contact, attachments=attachments)
        await state.set_state(Form.review)
        _, assignee = CATEGORY_ROUTING[draft["category"]]
        try:
            await send_content(
                bot, message.chat.id, attachments,
                request_details(draft["category"], text, contact, assignee) + "\n\nДанные будут опубликованы.",
                buttons if len(attachments) <= 1 else None,
            )
            if len(attachments) > 1:
                await message.answer("Опубликовать обращение?", reply_markup=buttons)
        except TelegramAPIError as error:
            log.warning("Не удалось показать предпросмотр (%s)", type(error).__name__)
            if (await state.get_data()).get("confirmation") == confirmation:
                await state.update_data(confirmation=uuid4().hex, media={}, media_group_id=None, description=None)
                await state.set_state(Form.content)
                await message.answer("Не удалось показать предпросмотр. Пришлите описание и вложения заново.")

    async def finish_album(message, state, bot):
        try:
            await asyncio.sleep(album_delay)
            if album_tasks.get(message.chat.id) is not asyncio.current_task():
                return
            album_tasks.pop(message.chat.id)
            if await state.get_state() == Form.content.state:
                await preview(message, state, bot)
        except TelegramAPIError as error:
            log.warning("Не удалось обработать альбом (%s)", type(error).__name__)
        finally:
            if album_tasks.get(message.chat.id) is asyncio.current_task():
                album_tasks.pop(message.chat.id)

    @router.message(Form.content)
    async def receive_content(message: Message, state: FSMContext, bot: Bot):
        if message.text:
            await state.update_data(description=message.text.strip())
            if message.chat.id not in album_tasks:
                await preview(message, state, bot)
            return

        group_id = message.media_group_id
        if group_id is None and media_attachment(message) is None:
            await message.answer(CONTENT_PROMPT)
            return
        cancel_album(message.chat.id)
        draft = await state.get_data()
        same_album = group_id is not None and group_id == draft.get("media_group_id")
        media = draft.get("media", {}) if same_album else {}
        await state.update_data(
            media={**media, message.message_id: message}, media_group_id=group_id,
            description=draft.get("description") if same_album else None,
        )
        if group_id is None:
            await preview(message, state, bot)
        else:
            album_tasks[message.chat.id] = asyncio.create_task(finish_album(message, state, bot))

    @router.callback_query(Form.review, F.data.regexp(r"^(edit|cancel):[0-9a-f]{32}$"))
    async def revise(callback: CallbackQuery, state: FSMContext):
        action, confirmation = callback.data.split(":")
        if confirmation != (await state.get_data()).get("confirmation"):
            await callback.answer("Эта кнопка устарела.")
            return
        await callback.answer()
        if action == "edit":
            await ask_category(callback.message, state)
        else:
            await state.clear()
            await callback.message.answer("Заполнение отменено.")

    async def acknowledge(message, request):
        await message.answer(
            f"Обращение № {request['id']:04d} опубликовано.\n"
            f"https://t.me/{username}/{request['message_id']}"
        )

    @router.callback_query(F.data.regexp(r"^send:[0-9a-f]{32}$"))
    async def publish(callback: CallbackQuery, state: FSMContext, bot: Bot):
        confirmation = callback.data.split(":")[1]
        # Bind the persisted confirmation to its originating private chat.
        key = f"{channel_id}:{callback.from_user.id}:{confirmation}"
        request = storage.find_request(key)
        if request and request["posting"] == "published":
            await callback.answer()
            await acknowledge(callback.message, request)
            return
        if request and request["posting"] == "pending":
            await callback.answer("Публикация ожидает сверки.", show_alert=True)
            return
        draft = await state.get_data()
        if await state.get_state() != Form.review.state or draft.get("confirmation") != confirmation:
            await callback.answer("Эта кнопка устарела. Начните новое обращение.", show_alert=True)
            return
        await callback.answer()
        request, should_send = storage.reserve_request(
            key, channel_id, draft["category"], draft["description"], draft["attachments"],
            contact=draft["contact"],
        )
        if not should_send:
            return
        try:
            post = await send_content(
                bot, channel_id, storage.attachments_for_request(request),
                request_caption(request["id"], request["category"], request["description"], request["contact"]),
            )
        except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, TelegramUnauthorizedError) as error:
            storage.fail_request(request["id"])
            log.warning("Канал отклонил обращение № %s (%s)", request["id"], type(error).__name__)
            await callback.message.answer("Telegram отклонил публикацию. Попробуйте отправить ещё раз.")
            return
        except TelegramAPIError as error:
            log.error("Обращение № %s требует сверки (%s)", request["id"], type(error).__name__)
            await callback.message.answer(
                f"Telegram не подтвердил публикацию обращения № {request['id']:04d}. "
                "Сообщите этот номер администратору для сверки."
            )
            return
        storage.record_publication(request["id"], post.message_id, int(post.date.timestamp()))
        request = storage.find_request(key)
        await state.clear()
        await complete_post(bot, storage, request)
        await acknowledge(callback.message, request)

    @router.channel_post(F.chat.id == channel_id)
    async def reconcile_post(post: Message):
        body = post.caption or post.text or ""
        match = re.match(r"^Обращение № (\d{4,})\n", body)
        if match is None:
            return
        request = storage.find_pending_publication(channel_id, int(match[1]))
        if request is None:
            return
        fields = (request["id"], request["category"], request["description"], request["contact"])
        expected = request_caption(*fields)
        legacy = request_caption(*fields, include_assignee=False)
        tag, _ = routing_for_category(request["category"])
        # Pending posts from earlier versions may omit the assignee or hashtag.
        if body in (expected, legacy) or (tag and body == legacy.removesuffix(f"\n\n{tag}")):
            storage.record_publication(request["id"], post.message_id, int(post.date.timestamp()))

    @router.message_reaction(F.chat.id == channel_id)
    async def reaction(event: MessageReactionUpdated):
        if event.user is None and event.actor_chat is None:
            return
        actor = f"user:{event.user.id}" if event.user else f"chat:{event.actor_chat.id}"
        emoji = {item.emoji for item in event.new_reaction if isinstance(item, ReactionTypeEmoji)}
        record_status(event.message_id, actor, emoji)

    @router.message_reaction_count(F.chat.id == channel_id)
    async def reaction_count(event: MessageReactionCountUpdated):
        emoji = {
            item.type.emoji for item in event.reactions
            if item.total_count and isinstance(item.type, ReactionTypeEmoji)
        }
        record_status(event.message_id, "total", emoji)

    def record_status(message_id, actor, emoji):
        storage.record_reactions(
            channel_id, message_id, actor,
            eyes="👀" in emoji,
            handshake="🤝" in emoji,
            planned="✍️" in emoji or "✍" in emoji,
        )

    @router.callback_query()
    async def expired(callback: CallbackQuery):
        await callback.answer("Эта кнопка устарела.")

    @router.message()
    async def fallback(message: Message, state: FSMContext):
        hints = {
            Form.category.state: "Выберите категорию кнопкой выше.",
            Form.review.state: "Подтвердите отправку кнопкой под предпросмотром.",
        }
        await message.answer(hints.get(await state.get_state(), f"Нажмите «{NEW}»."),
                             reply_markup=menu(message.from_user.id in admin_ids))

    return router


async def main(check_only):
    load_dotenv()
    token = os.environ.get("BOT_TOKEN")
    channel = os.getenv("CHANNEL", "@epguleavrequest")
    if not token:
        raise SystemExit("Укажите BOT_TOKEN в окружении или в .env.")
    admin_ids = parse_report_admin_ids(os.getenv("REPORT_ADMIN_IDS", ""))
    async with Bot(token) as bot:
        identity = await bot.get_me()
        chat = await bot.get_chat(channel)
        member = await bot.get_chat_member(chat.id, identity.id)
        if chat.type != "channel" or not chat.username:
            raise SystemExit("CHANNEL должен указывать на публичный Telegram-канал.")
        if member.status != "administrator" or not getattr(member, "can_post_messages", False):
            raise SystemExit("Боту нужны права администратора канала и разрешение публиковать сообщения.")
        webhook = await bot.get_webhook_info()
        if check_only:
            reactions = chat.available_reactions
            available = ("все стандартные" if reactions is None else
                         ", ".join(item.emoji for item in reactions if isinstance(item, ReactionTypeEmoji)))
            print(f"Бот @{identity.username}, канал @{chat.username}, публикация разрешена.")
            print(f"Группа обсуждений: {chat.linked_chat_id or 'не подключена'}. Реакции: {available or 'нет'}.")
            print(f"Активный webhook: {'да' if webhook.url else 'нет'}.")
            return
        if webhook.url:
            raise SystemExit("У бота активен webhook. Для запуска в режиме polling его нужно отключить.")
        if not chat.linked_chat_id:
            log.warning("У канала нет группы обсуждений. У постов не будет кнопки «Комментировать».")
        if chat.available_reactions is not None:
            emoji = {item.emoji for item in chat.available_reactions if isinstance(item, ReactionTypeEmoji)}
            if "✍" in emoji:
                emoji.add("✍️")
            missing = {"👀", "✍️", "🤝"} - emoji
            if missing:
                log.warning("В канале недоступны реакции для статусов: %s", " ".join(sorted(missing)))
        zone = ZoneInfo(os.getenv("REPORT_TIME_ZONE", "Europe/Moscow"))
        report_time = time.fromisoformat(os.getenv("REPORT_TIME", "00:05"))
        storage = Storage(Path(os.getenv("DATABASE_PATH", "data/bot.sqlite3")))
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(storage, chat.id, chat.username, admin_ids, zone))
        await bot.set_my_commands([
            BotCommand(command="start", description="Открыть меню"),
            BotCommand(command="new", description="Новое обращение"),
            BotCommand(command="id", description="Мой Telegram ID"),
            BotCommand(command="cancel", description="Отменить заполнение"),
        ])

        async def repair_captions():
            for request in storage.unfinished_captions(chat.id):
                await complete_post(bot, storage, request)

        schedule = asyncio.create_task(
            run_schedule(bot, storage, chat.id, chat.username, report_time, zone, repair_captions)
        )
        try:
            await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False,
                                           allowed_updates=dispatcher.resolve_used_update_types())
        finally:
            schedule.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await schedule
            finally:
                storage.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Проверить настройки через Telegram без публикаций")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main(parser.parse_args().check))
    except TelegramAPIError as error:
        raise SystemExit(f"Не удалось подключиться к Telegram ({type(error).__name__}).") from None
