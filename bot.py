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


CATEGORIES = (
    "Лента (новости, офферы etc)",
    "ИИ-ассистент (кнопка, услуги)",
    "Уведомления и онгоинги",
    "Сплеш скрин и фотогалерея",
    "Платежи",
    "Профиль и настройки",
    "Ачивки",
    "Авторизация",
    "Госдоки и госкан",
    "Семейный доступ",
    "Другое",
)
NEW = "Новое обращение"
REPORT = "Отчёт за сегодня"
DESCRIPTION_LIMIT = 850
CONTACT_LIMIT = 80
CAPTION_LIMIT = 1024
MAX_STORED_ID = 2**63 - 1
MAX_ATTACHMENTS = 10
EXTRA_ATTACHMENTS_HINT = (
    "Если нужно добавить больше фото или видео, после публикации прикрепите их "
    "в комментариях к посту в группе обсуждений."
)
FILE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov", ".webm", ".mkv"}
log = logging.getLogger(__name__)


class Form(StatesGroup):
    category = State()
    attachment = State()
    contact = State()
    description = State()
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


def request_details(category, description, contact):
    text = f"Категория — {category}\nОписание — {description}"
    if contact:
        text += f"\nКонтакт — {contact}"
    return text


def request_caption(number, category, description, contact, message_id=None):
    text = f"Обращение № {number:04d}\n{request_details(category, description, contact)}"
    if message_id is not None:
        text += f"\nID сообщения — {message_id}"
    return text


def parse_contact(text):
    value = " ".join((text or "").split())
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{0,31}|[A-Za-z][A-Za-z0-9_]{4,31}", value):
        return "@" + value.removeprefix("@")
    words = value.split()
    if (len(value) <= CONTACT_LIMIT and len(words) >= 2
            and all(any(char.isalpha() for char in word) for word in words)
            and all(char.isalpha() or char in " -‐‑'’." for char in value)):
        return value
    return None


async def send_attachments(bot, target, attachments, caption, markup=None):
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


async def complete_caption(bot, storage, request):
    caption = request_caption(
        request["id"], request["category"], request["description"], request["contact"], request["message_id"],
    )
    try:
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


def build_router(storage, channel_id, username, admin_ids, zone):
    router = Router()
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    @router.message(CommandStart())
    async def welcome(message: Message):
        await message.answer("Здесь можно сообщить о дефекте.",
                             reply_markup=menu(message.from_user.id in admin_ids))

    @router.message(Command("id"))
    async def own_id(message: Message):
        await message.answer(f"Ваш Telegram ID — {message.from_user.id}")

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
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

    async def ask_attachments(message, state, confirmation):
        await state.update_data(attachments={}, limit_reported=False)
        await state.set_state(Form.attachment)
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Готово", callback_data=f"attachments_done:{confirmation}"),
            InlineKeyboardButton(text="Очистить вложения", callback_data=f"attachments_clear:{confirmation}"),
        ]])
        await message.answer(
            f"Пришлите до {MAX_ATTACHMENTS} фото или видео, по одному или альбомом. "
            f"Когда закончите, нажмите «Готово».\n\n{EXTRA_ATTACHMENTS_HINT}",
            reply_markup=buttons,
        )

    @router.callback_query(Form.category, F.data.startswith("category:"))
    async def choose_category(callback: CallbackQuery, state: FSMContext):
        match = re.fullmatch(r"category:([0-9a-f]{32}):([0-9]{1,2})", callback.data)
        draft = await state.get_data()
        if not match or match[1] != draft["confirmation"] or int(match[2]) >= len(CATEGORIES):
            await callback.answer("Эта кнопка устарела.")
            return
        await callback.answer()
        await state.update_data(category=CATEGORIES[int(match[2])])
        await ask_attachments(callback.message, state, draft["confirmation"])

    @router.message(Form.attachment)
    async def attachment(message: Message, state: FSMContext):
        if message.photo:
            kind, media = "photo", message.photo[-1]
        elif message.video:
            kind, media = "video", message.video
        elif message.document and Path(message.document.file_name or "").suffix.lower() in FILE_SUFFIXES:
            kind, media = "document", message.document
        else:
            await message.answer("Пришлите фото или видео. Когда закончите, нажмите «Готово».")
            return

        draft = await state.get_data()
        attachments = draft["attachments"]
        if message.message_id in attachments:
            return
        if len(attachments) >= MAX_ATTACHMENTS:
            if not draft["limit_reported"]:
                await state.update_data(limit_reported=True)
                await message.answer(
                    f"Добавлено {MAX_ATTACHMENTS} вложений. Нажмите «Готово».\n\n{EXTRA_ATTACHMENTS_HINT}"
                )
            return
        if attachments:
            first_kind, _ = next(iter(attachments.values()))
            if (kind == "document") != (first_kind == "document"):
                await message.answer(
                    "Telegram объединяет файлы в отдельный альбом. Отправьте все вложения "
                    "как фото и видео или все как файлы. Чтобы заменить уже добавленные, "
                    "нажмите «Очистить вложения»."
                )
                return
        await state.update_data(attachments={**attachments, message.message_id: (kind, media.file_id)})

    @router.callback_query(Form.attachment, F.data.regexp(r"^attachments_(done|clear):[0-9a-f]{32}$"))
    async def finish_attachments(callback: CallbackQuery, state: FSMContext):
        action, confirmation = callback.data.split(":")
        draft = await state.get_data()
        if confirmation != draft.get("confirmation"):
            await callback.answer("Эта кнопка устарела.")
            return
        if action == "attachments_clear":
            await state.update_data(attachments={}, limit_reported=False)
            await callback.answer("Вложения очищены. Пришлите новые фото или видео.")
            return
        count = len(draft["attachments"])
        if not count:
            await callback.answer("Сначала прикрепите хотя бы одно фото или видео.", show_alert=True)
            return
        await callback.answer()
        await state.set_state(Form.contact)
        await callback.message.answer(
            f"Вложений добавлено: {count}. Укажите Telegram-username "
            "(например, @username) или напишите фамилию и имя. "
            "Контакт будет виден в публичном посте после подтверждения."
        )

    @router.message(Form.contact)
    async def contact(message: Message, state: FSMContext):
        value = parse_contact(message.text)
        if value is None:
            await message.answer(
                f"Введите Telegram-username или фамилию и имя одним сообщением, до {CONTACT_LIMIT} символов."
            )
            return
        await state.update_data(contact=value)
        await state.set_state(Form.description)
        await message.answer("Опишите дефект. Что сделали, что произошло и чего ожидали?")

    @router.message(Form.description)
    async def description(message: Message, state: FSMContext, bot: Bot):
        text = (message.text or "").strip()
        draft = await state.get_data()
        # Reserve room for both identifiers in the final public caption.
        caption_without_description = request_caption(
            MAX_STORED_ID, draft["category"], "", draft["contact"], MAX_STORED_ID,
        )
        limit = min(DESCRIPTION_LIMIT, CAPTION_LIMIT - len(caption_without_description.encode("utf-16-le")) // 2)
        if not text or len(text.encode("utf-16-le")) > 2 * limit:
            await message.answer(f"Пришлите описание текстом. Максимум — {limit} символов.")
            return
        attachments = list(draft["attachments"].values())
        confirmation = draft["confirmation"]
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Отправить", callback_data=f"send:{confirmation}"),
            InlineKeyboardButton(text="Исправить", callback_data=f"edit:{confirmation}"),
            InlineKeyboardButton(text="Отменить", callback_data=f"cancel:{confirmation}"),
        ]])
        try:
            await send_attachments(
                bot, message.chat.id, attachments,
                request_details(draft["category"], text, draft["contact"])
                + "\n\nТекст, контакт и вложения будут опубликованы.",
                buttons if len(attachments) == 1 else None,
            )
        except TelegramBadRequest:
            await message.answer("Telegram не принял вложения. Пришлите фото или видео заново.")
            await ask_attachments(message, state, confirmation)
            return
        if len(attachments) > 1:
            await message.answer("Опубликовать обращение?", reply_markup=buttons)
        await state.update_data(description=text)
        await state.set_state(Form.review)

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
            key, channel_id, draft["category"], draft["description"], list(draft["attachments"].values()),
            contact=draft["contact"],
        )
        if not should_send:
            return
        try:
            post = await send_attachments(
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
        await complete_caption(bot, storage, request)
        await acknowledge(callback.message, request)

    @router.channel_post(F.chat.id == channel_id)
    async def reconcile_post(post: Message):
        match = re.match(r"^Обращение № (\d{4,})\n", post.caption or "")
        if match is None:
            return
        request = storage.find_pending_publication(channel_id, int(match[1]))
        if request is None:
            return
        expected = request_caption(request["id"], request["category"], request["description"], request["contact"])
        if post.caption == expected:
            storage.record_publication(request["id"], post.message_id, int(post.date.timestamp()))

    @router.message_reaction(F.chat.id == channel_id)
    async def reaction(event: MessageReactionUpdated):
        if event.user is None and event.actor_chat is None:
            return
        actor = f"user:{event.user.id}" if event.user else f"chat:{event.actor_chat.id}"
        emoji = {item.emoji for item in event.new_reaction if isinstance(item, ReactionTypeEmoji)}
        storage.record_reactions(channel_id, event.message_id, actor, "👀" in emoji, "🤝" in emoji)

    @router.message_reaction_count(F.chat.id == channel_id)
    async def reaction_count(event: MessageReactionCountUpdated):
        emoji = {
            item.type.emoji for item in event.reactions
            if item.total_count and isinstance(item.type, ReactionTypeEmoji)
        }
        storage.record_reactions(channel_id, event.message_id, "total", "👀" in emoji, "🤝" in emoji)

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
            missing = {"👀", "🤝"} - emoji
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
                await complete_caption(bot, storage, request)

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
