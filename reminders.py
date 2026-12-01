import asyncio
import os
import sqlite3
from datetime import datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, MessageOriginChannel, ReplyParameters

from categories import routing_for_category
from channels import post_link
from incidents import REMINDER
from storage import STATUS_VIEWED


UNREACTED = "unreacted"
VIEWED = "viewed"
INTERVALS = {UNREACTED: 3 * 60 * 60, VIEWED: 24 * 60 * 60}


def build_discussion_router(storage, channel_id, discussion_id):
    router = Router()

    @router.message(F.chat.id == discussion_id, F.is_automatic_forward)
    async def record_forward(message: Message):
        source = message.forward_origin
        if isinstance(source, MessageOriginChannel) and source.chat.id == channel_id:
            storage.record_discussion_post(channel_id, source.message_id, discussion_id, message.message_id)

    return router


def can_remind(kind, now):
    return now.weekday() < 5 and (kind != UNREACTED or 9 <= now.hour < 19)


def is_due(row, kind, cutoff, *, claimed_at=None):
    if kind == UNREACTED:
        eligible = not row["reacted"] and row["published_at"] <= cutoff
    else:
        eligible = row["status"] == STATUS_VIEWED and row["eyes_since"] is not None and row["eyes_since"] <= cutoff
    if not eligible or (row["sent_at"] or 0) > cutoff:
        return False
    if claimed_at is not None:
        return row["attempted_at"] == claimed_at
    return (row["attempted_at"] or 0) <= cutoff


async def send_due_reminders(bot, storage, channel_id, username, discussion_id, alerts, clock, default_assignee=""):
    for kind, interval in INTERVALS.items():
        now = clock()
        if not can_remind(kind, now):
            continue
        for row in storage.reply_targets(channel_id, discussion_id, kind):
            now = clock()
            if not can_remind(kind, now):
                break
            attempt = int(now.timestamp())
            cutoff = attempt - interval
            if not is_due(row, kind, cutoff):
                continue
            request_id = row["id"]
            if not storage.claim_reminder(request_id, kind, attempt, cutoff):
                continue

            link = post_link(channel_id, username, row["message_id"])
            scope = f"{channel_id}:{request_id}:{kind}"
            _, assignee = routing_for_category(row["category"])
            assignee = assignee or default_assignee
            if not assignee:
                await alerts.missing_assignee(bot, channel_id, row["category"], request_id, link)
                continue

            if kind == UNREACTED:
                text = (f"⚠️ На обращении № {request_id:04d} нет реакций более 3 часов.\n"
                        f"{assignee}, пожалуйста, посмотрите обращение и поставьте реакцию.")
            else:
                text = (f"⚠️ Обращение № {request_id:04d} находится в статусе 👀 более 24 часов.\n"
                        f"{assignee}, пожалуйста, рассмотрите обращение и обновите его статус реакцией.")

            async def send():
                # Recheck before the first send and after every safe retry delay.
                current = clock()
                if not can_remind(kind, current):
                    return False
                latest = storage.reply_targets(channel_id, discussion_id, kind, request_id)
                if not latest or not is_due(latest[0], kind, int(current.timestamp()) - interval, claimed_at=attempt):
                    return False
                await bot.send_message(
                    discussion_id, text,
                    reply_parameters=ReplyParameters(
                        message_id=latest[0]["discussion_message_id"], allow_sending_without_reply=False,
                    ),
                )
                return True

            try:
                sent = await alerts.run(bot, REMINDER, scope, send, request_id=request_id, link=link)
            except (TelegramAPIError, sqlite3.Error):
                # A timeout may mean Telegram accepted the message. Keep the claim for this interval.
                continue
            storage.finish_reminder(request_id, kind, attempt, int(clock().timestamp()) if sent else None)
            if sent:
                alerts.clear(REMINDER, scope)


async def run_reminders(bot, storage, channel_id, username, discussion_id, zone, alerts):
    default_assignee = os.getenv("DEFAULT_ASSIGNEE", "").strip()
    while True:
        try:
            await send_due_reminders(
                bot, storage, channel_id, username, discussion_id, alerts,
                lambda: datetime.now(zone), default_assignee,
            )
        except sqlite3.Error as error:
            await alerts.report(bot, REMINDER, f"{channel_id}:schedule", error)
        await asyncio.sleep(30)
