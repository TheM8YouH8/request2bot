import argparse
import asyncio
import logging
import os
import re
import sqlite3
from contextlib import AsyncExitStack
from datetime import datetime, time
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChatMemberUpdated,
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

from categories import CATEGORIES, routing_for_category
from channels import post_link
from incidents import (
    CHANNEL_PERMISSIONS,
    DISCUSSION_PERMISSIONS,
    PUBLICATION,
    CriticalAlerts,
    definitely_not_sent,
    retry_operation,
)
from reports import deliver_report, run_schedule
from reminders import build_discussion_router, run_reminders
from storage import Storage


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


def parse_report_admin_ids(raw, setting="REPORT_ADMIN_IDS"):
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
            "%s: пропущено некорректных значений — %s. "
            "Укажите числовые Telegram ID через запятую. Свой ID можно узнать командой /id.",
            setting, invalid_count,
        )
    return admin_ids


def request_details(category, description, contact, assignee=None):
    text = f"Категория — {category}\nОписание — {description}"
    if contact:
        text += f"\nКонтакт — {contact}"
    if assignee:
        text += f"\nОтветственный — {assignee}"
    return text


def request_caption(number, category, description, contact, message_id=None, *, include_assignee=True,
                    assignee_override=None):
    tag, assignee = routing_for_category(category)
    if assignee_override is not None:
        assignee = assignee_override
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


async def complete_post(bot, storage, request, username, alerts):
    caption_fields = (
        request["id"], request["category"], request["description"], request["contact"], request["message_id"],
    )
    caption = request_caption(*caption_fields)
    try:
        if request["media_kind"] == "text":
            await retry_operation(
                lambda: bot.edit_message_text(
                    caption, chat_id=request["channel_id"], message_id=request["message_id"],
                ), repeat_safe=True,
            )
        else:
            # Older requests were accepted with fewer fields in the caption.
            if len(caption.encode("utf-16-le")) > 2 * CAPTION_LIMIT:
                caption = request_caption(*caption_fields, include_assignee=False)
                tag, _ = routing_for_category(request["category"])
                if tag and len(caption.encode("utf-16-le")) > 2 * CAPTION_LIMIT:
                    caption = caption.removesuffix(f"\n\n{tag}")
            await retry_operation(
                lambda: bot.edit_message_caption(
                    chat_id=request["channel_id"], message_id=request["message_id"], caption=caption,
                ), repeat_safe=True,
            )
    except TelegramAPIError as error:
        if not (isinstance(error, TelegramBadRequest) and "message is not modified" in error.message.lower()):
            await alerts.report(
                bot, PUBLICATION, f"{request['channel_id']}:{request['id']}:caption", error,
                request_id=request["id"], link=post_link(request["channel_id"], username, request["message_id"]),
            )
            return
    try:
        await retry_operation(lambda: storage.finish_caption(request["id"]), repeat_safe=True)
    except sqlite3.Error as error:
        await alerts.report(
            bot, PUBLICATION, f"{request['channel_id']}:{request['id']}:caption", error,
            request_id=request["id"], link=post_link(request["channel_id"], username, request["message_id"]),
        )


def build_router(storage, channel_id, username, admin_ids, zone, album_delay=1.0, *,
                 alerts=None, discussion_id=None, invite_link=None):
    router = Router()
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")
    album_tasks = {}
    alerts = alerts if alerts is not None else CriticalAlerts(storage, (), zone)

    @router.my_chat_member(F.chat.id.in_({channel_id, discussion_id} - {None}))
    async def permissions_changed(event: ChatMemberUpdated, bot: Bot):
        if event.chat.id == channel_id:
            await check_channel_permissions(bot, alerts, channel_id, event.new_chat_member)
        else:
            await check_discussion_permissions(
                bot, alerts, channel_id, discussion_id, event.new_chat_member.user.id, event.new_chat_member,
            )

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
        try:
            await deliver_report(
                bot, message.chat.id, storage, channel_id, username, datetime.now(zone).date(), zone, alerts,
            )
        except Exception:
            await message.answer("Не удалось сформировать или отправить отчёт. Попробуйте позже.")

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

    async def has_channel_access(bot, message, user_id):
        if username:
            return True
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Проверить подписку", callback_data="check_subscription"),
        ]])
        try:
            member = await retry_operation(lambda: bot.get_chat_member(channel_id, user_id), repeat_safe=True)
        except TelegramAPIError as error:
            log.warning("Не удалось проверить подписку на канал %s (%s)", channel_id, type(error).__name__)
            await message.answer(
                "Проверка подписки временно недоступна. Повторите попытку позже.", reply_markup=markup,
            )
            return False
        if member.status in {"member", "administrator", "creator"} or (
            member.status == "restricted" and member.is_member
        ):
            return True
        text = "Для регистрации обращения необходимо вступить в канал обращений. После вступления повторите попытку."
        if not invite_link:
            text += "\nПригласительную ссылку можно получить у администратора."
        await message.answer(text, reply_markup=markup)
        return False

    @router.message(Command("new"))
    @router.message(F.text == NEW)
    async def start_form(message: Message, state: FSMContext, bot: Bot):
        if await has_channel_access(bot, message, message.from_user.id):
            await ask_category(message, state)

    @router.callback_query(F.data == "check_subscription")
    async def recheck_subscription(callback: CallbackQuery, state: FSMContext, bot: Bot):
        await callback.answer()
        if await has_channel_access(bot, callback.message, callback.from_user.id):
            if await state.get_state() == Form.review.state:
                await callback.message.answer("Подписка подтверждена. Нажмите «Отправить» под предпросмотром.")
            else:
                await ask_category(callback.message, state)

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
        _, assignee = routing_for_category(draft["category"])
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
            f"{post_link(channel_id, username, request['message_id'])}"
        )

    @router.callback_query(F.data.regexp(r"^send:[0-9a-f]{32}$"))
    async def publish(callback: CallbackQuery, state: FSMContext, bot: Bot):
        confirmation = callback.data.split(":")[1]
        # Bind the persisted confirmation to its originating private chat.
        key = f"{channel_id}:{callback.from_user.id}:{confirmation}"
        scope = f"{channel_id}:{confirmation}"
        try:
            request = await retry_operation(lambda: storage.find_request(key), repeat_safe=True)
        except sqlite3.Error as error:
            await alerts.report(bot, PUBLICATION, scope, error)
            await callback.answer("База временно недоступна. Попробуйте позже.", show_alert=True)
            return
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
        if not await has_channel_access(bot, callback.message, callback.from_user.id):
            return
        try:
            request, should_send = await retry_operation(
                lambda: storage.reserve_request(
                    key, channel_id, draft["category"], draft["description"], draft["attachments"],
                    contact=draft["contact"],
                ), repeat_safe=True,
            )
        except sqlite3.Error as error:
            await alerts.report(bot, PUBLICATION, scope, error)
            await callback.message.answer("Не удалось сохранить обращение. Попробуйте позже.")
            return
        if not should_send:
            return
        category = request["category"]
        missing_assignee = not routing_for_category(category)[1]
        try:
            attachments = await retry_operation(lambda: storage.attachments_for_request(request), repeat_safe=True)
        except sqlite3.Error as error:
            await alerts.report(bot, PUBLICATION, scope, error, request_id=request["id"])
            await callback.message.answer("Не удалось прочитать вложения. Обращение ожидает сверки.")
            return
        try:
            post = await retry_operation(
                lambda: send_content(
                    bot, channel_id, attachments,
                    request_caption(request["id"], category, request["description"], request["contact"]),
                )
            )
        except TelegramAPIError as error:
            await alerts.report(bot, PUBLICATION, scope, error, request_id=request["id"])
            if missing_assignee:
                await alerts.missing_assignee(bot, channel_id, category, request["id"])
            if definitely_not_sent(error):
                try:
                    await retry_operation(lambda: storage.fail_request(request["id"]), repeat_safe=True)
                except sqlite3.Error as state_error:
                    await alerts.report(bot, PUBLICATION, scope, state_error, request_id=request["id"])
                else:
                    await callback.message.answer("Telegram отклонил публикацию. Попробуйте отправить ещё раз.")
                    return
            await callback.message.answer(
                f"Telegram не подтвердил публикацию обращения № {request['id']:04d}. "
                "Сообщите этот номер администратору для сверки."
            )
            return
        link = post_link(channel_id, username, post.message_id)
        try:
            await retry_operation(
                lambda: storage.record_publication(request["id"], post.message_id, int(post.date.timestamp())),
                repeat_safe=True,
            )
            request = await retry_operation(lambda: storage.find_request(key), repeat_safe=True)
        except sqlite3.Error as error:
            await alerts.report(bot, PUBLICATION, scope, error, request_id=request["id"], link=link)
            await callback.message.answer("Обращение опубликовано и ожидает сверки.\n" + link)
            return
        if missing_assignee:
            await alerts.missing_assignee(bot, channel_id, category, request["id"], link)
        await state.clear()
        await complete_post(bot, storage, request, username, alerts)
        await acknowledge(callback.message, request)

    @router.channel_post(F.chat.id == channel_id)
    async def reconcile_post(post: Message, bot: Bot):
        body = post.caption or post.text or ""
        match = re.match(r"^Обращение № (\d{4,})\n", body)
        if match is None:
            return
        request_id = int(match[1])
        link = post_link(channel_id, username, post.message_id)
        scope = f"{channel_id}:{request_id}:reconciliation"
        try:
            request = await retry_operation(
                lambda: storage.find_pending_publication(channel_id, request_id), repeat_safe=True,
            )
        except sqlite3.Error as error:
            await alerts.report(bot, PUBLICATION, scope, error, request_id=request_id, link=link)
            return
        if request is None:
            return
        fields = (request["id"], request["category"], request["description"], request["contact"])
        expected = request_caption(*fields)
        legacy = request_caption(*fields, include_assignee=False)
        tag, _ = routing_for_category(request["category"])
        # Pending posts from earlier versions may omit the assignee or hashtag.
        acceptable = {expected, legacy}
        if tag:
            acceptable.add(legacy.removesuffix(f"\n\n{tag}"))
        if request["category"] == "Платежи":
            acceptable.add(request_caption(*fields, assignee_override="@ya_rouse_love"))
        if body in acceptable:
            try:
                await retry_operation(
                    lambda: storage.record_publication(request_id, post.message_id, int(post.date.timestamp())),
                    repeat_safe=True,
                )
            except sqlite3.Error as error:
                await alerts.report(bot, PUBLICATION, scope, error, request_id=request_id, link=link)

    @router.message_reaction(F.chat.id == channel_id)
    async def reaction(event: MessageReactionUpdated):
        if event.user is None and event.actor_chat is None:
            return
        actor = f"user:{event.user.id}" if event.user else f"chat:{event.actor_chat.id}"
        record_status(event.message_id, actor, event.new_reaction, event.date)

    @router.message_reaction_count(F.chat.id == channel_id)
    async def reaction_count(event: MessageReactionCountUpdated):
        active = [item.type for item in event.reactions if item.total_count > 0]
        record_status(event.message_id, "total", active, event.date)

    def record_status(message_id, actor, reactions, changed_at):
        emoji = {item.emoji for item in reactions if isinstance(item, ReactionTypeEmoji)}
        other_reaction = bool(emoji - {"👀", "🤝", "✍️", "✍"}) or any(
            not isinstance(item, ReactionTypeEmoji) for item in reactions
        )
        storage.record_reactions(
            channel_id, message_id, actor,
            eyes="👀" in emoji,
            handshake="🤝" in emoji,
            planned="✍️" in emoji or "✍" in emoji,
            has_reaction=bool(reactions),
            other_reaction=other_reaction,
            changed_at=int(changed_at.timestamp()),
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


async def check_channel_permissions(bot, alerts, channel_id, member):
    allowed = member.status == "administrator" and getattr(member, "can_post_messages", False)
    if allowed:
        alerts.clear(CHANNEL_PERMISSIONS, channel_id)
    else:
        await alerts.report(
            bot, CHANNEL_PERMISSIONS, channel_id,
            PermissionError("Боту нужны права администратора канала и разрешение публиковать сообщения."),
        )
    return allowed


async def check_discussion_permissions(bot, alerts, channel_id, discussion_id, bot_id, member=None):
    scope = f"{channel_id}:{discussion_id}"
    if discussion_id is None:
        await alerts.report(
            bot, DISCUSSION_PERMISSIONS, scope,
            PermissionError("Канал не связан с группой обсуждений."),
        )
        return

    async def verify():
        current = member if member is not None else await bot.get_chat_member(discussion_id, bot_id)
        if current.status in {"administrator", "creator"}:
            return
        if current.status == "member":
            group = await bot.get_chat(discussion_id)
            if group.permissions is None or group.permissions.can_send_messages is True:
                return
        if current.status == "restricted" and current.is_member and current.can_send_messages:
            return
        raise PermissionError("Бот должен участвовать в группе обсуждений и иметь право отправлять сообщения.")

    try:
        await alerts.run(bot, DISCUSSION_PERMISSIONS, scope, verify, repeat_safe=True)
    except (TelegramAPIError, PermissionError):
        return
    alerts.clear(DISCUSSION_PERMISSIONS, scope)


async def main(check_only):
    load_dotenv()
    token = os.environ.get("BOT_TOKEN")
    channel_config = os.getenv("CHANNEL", "@epguleavrequest").strip()
    channel = int(channel_config) if re.fullmatch(r"-[0-9]{1,16}", channel_config) else channel_config
    invite_link = os.getenv("CHANNEL_INVITE_LINK", "").strip()
    if not token:
        raise SystemExit("Укажите BOT_TOKEN в окружении или в .env.")
    admin_ids = parse_report_admin_ids(os.getenv("REPORT_ADMIN_IDS", ""))
    zone = ZoneInfo(os.getenv("REPORT_TIME_ZONE", "Europe/Moscow"))
    tech_ids = parse_report_admin_ids(os.getenv("TECH_ADMIN_IDS", ""), "TECH_ADMIN_IDS")
    async with AsyncExitStack() as resources:
        bot = await resources.enter_async_context(Bot(token))

        async def channel_access():
            identity = await bot.get_me()
            chat = await bot.get_chat(channel)
            member = await bot.get_chat_member(chat.id, identity.id)
            return identity, chat, member

        if check_only:
            identity, chat, member = await retry_operation(channel_access, repeat_safe=True)
        else:
            storage = Storage(Path(os.getenv("DATABASE_PATH", "data/bot.sqlite3")))
            resources.callback(storage.db.close)
            alerts = CriticalAlerts(storage, tech_ids, zone)
            identity, chat, member = await alerts.run(
                bot, CHANNEL_PERMISSIONS, f"config:{channel}", channel_access, repeat_safe=True,
            )
            alerts.clear(CHANNEL_PERMISSIONS, f"config:{channel}")
        if chat.type != "channel":
            if not check_only:
                await alerts.report(
                    bot, CHANNEL_PERMISSIONS, chat.id,
                    ValueError("CHANNEL должен указывать на Telegram-канал."),
                )
            raise SystemExit("CHANNEL должен указывать на Telegram-канал.")
        allowed = (member.status == "administrator" and getattr(member, "can_post_messages", False)
                   if check_only else await check_channel_permissions(bot, alerts, chat.id, member))
        if not allowed:
            raise SystemExit("Боту нужны права администратора канала и разрешение публиковать сообщения.")
        webhook = await retry_operation(bot.get_webhook_info, repeat_safe=True)
        if check_only:
            reactions = chat.available_reactions
            available = ("все стандартные" if reactions is None else
                         ", ".join(item.emoji for item in reactions if isinstance(item, ReactionTypeEmoji)))
            name = f"@{chat.username}" if chat.username else "приватный канал"
            print(f"Бот @{identity.username}, {name} ({chat.id}), публикация разрешена.")
            if not chat.username:
                print("Пригласительная ссылка: " + ("настроена" if invite_link else "не настроена"))
            print(f"Группа обсуждений: {chat.linked_chat_id or 'не подключена'}. Реакции: {available or 'нет'}.")
            print(f"Активный webhook: {'да' if webhook.url else 'нет'}.")
            return
        if webhook.url:
            raise SystemExit("У бота активен webhook. Для запуска в режиме polling его нужно отключить.")
        if not chat.username and not invite_link:
            log.warning("CHANNEL_INVITE_LINK не задан.")
        await check_discussion_permissions(bot, alerts, chat.id, chat.linked_chat_id, identity.id)
        if chat.available_reactions is not None:
            emoji = {item.emoji for item in chat.available_reactions if isinstance(item, ReactionTypeEmoji)}
            if "✍" in emoji:
                emoji.add("✍️")
            missing = {"👀", "✍️", "🤝"} - emoji
            if missing:
                log.warning("В канале недоступны реакции для статусов: %s", " ".join(sorted(missing)))
        report_time = time.fromisoformat(os.getenv("REPORT_TIME", "00:05"))
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(
            storage, chat.id, chat.username, admin_ids, zone, alerts=alerts, discussion_id=chat.linked_chat_id,
            invite_link=invite_link,
        ))
        if chat.linked_chat_id:
            dispatcher.include_router(build_discussion_router(storage, chat.id, chat.linked_chat_id))
        commands = [
            BotCommand(command="start", description="Открыть меню"),
            BotCommand(command="new", description="Новое обращение"),
            BotCommand(command="id", description="Мой Telegram ID"),
            BotCommand(command="cancel", description="Отменить заполнение"),
        ]
        await retry_operation(lambda: bot.set_my_commands(commands), repeat_safe=True)

        async def repair_captions():
            try:
                requests = await retry_operation(lambda: storage.unfinished_captions(chat.id), repeat_safe=True)
            except sqlite3.Error as error:
                await alerts.report(bot, PUBLICATION, f"{chat.id}:caption-repair", error)
                return
            for request in requests:
                await complete_post(bot, storage, request, chat.username, alerts)

        schedules = [asyncio.create_task(
            run_schedule(bot, storage, chat.id, chat.username, report_time, zone, repair_captions, alerts)
        )]
        if chat.linked_chat_id:
            schedules.append(asyncio.create_task(
                run_reminders(bot, storage, chat.id, chat.username, chat.linked_chat_id, zone, alerts),
            ))
        try:
            await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False,
                                           allowed_updates=dispatcher.resolve_used_update_types())
        finally:
            for schedule in schedules:
                schedule.cancel()
            await asyncio.gather(*schedules, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Проверить настройки через Telegram без публикаций")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main(parser.parse_args().check))
    except TelegramAPIError as error:
        raise SystemExit(f"Не удалось подключиться к Telegram ({type(error).__name__}).") from None
