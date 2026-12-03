import asyncio
from datetime import datetime, time, timedelta

from aiogram.types import LinkPreviewOptions

from categories import routing_for_category
from channels import post_link
from incidents import REPORT_DELIVERY, REPORT_FORMATION, retry_operation


def report_pages(storage, channel_id, username, day, zone, *, missing_assignees=None):
    start = datetime.combine(day, time.min, zone).timestamp()
    end = datetime.combine(day + timedelta(days=1), time.min, zone).timestamp()
    requests = storage.requests_for_report(channel_id, end)
    title = f"Отчёт за {day:%d.%m.%Y}"
    today, previous, viewed = [], [], []
    for row in requests:
        if row["has_eyes"]:
            viewed.append(row)
        elif row["published_at"] >= start:
            today.append(row)
        else:
            previous.append(row)
    sections = (
        ("⚪ Не обработано за сегодня", today),
        ("⚪ Не обработано за прошлые периоды", previous),
        ("👀 Просмотрено, но не зафиксировано решение", viewed),
    )
    header = (f"{title}\nВсего: {len(requests)}"
              f" · ⚪ Сегодня: {len(today)} · ⚪ Прошлые периоды: {len(previous)} · 👀 {len(viewed)}")
    if not requests:
        return [header + "\n\nОбращений для отчёта пока нет."]

    pages = [header]
    for heading, rows in sections:
        if not rows:
            continue
        assignees = {}
        for row in rows:
            _, assignee = routing_for_category(row["category"])
            if assignee:
                assignees[assignee] = None
            elif missing_assignees is not None:
                missing_assignees.setdefault(row["category"], row)
        footer = "\n\nОтветственные — " + ", ".join(assignees) if assignees else ""
        section = f"\n\n{heading}"
        for index, row in enumerate(rows):
            summary = " ".join(row["description"].split())
            if len(summary) > 100:
                summary = summary[:97] + "…"
            line = (f"\n№ {row['id']:04d} · {row['category']} — {summary}"
                    f"\n{post_link(channel_id, username, row['message_id'])}")
            if index == len(rows) - 1:
                line += footer
            # Leave room for a section heading and keep well below Telegram's limit.
            if len((pages[-1] + section + line).encode("utf-16-le")) > 7200:
                pages.append(f"{title} (продолжение)\n\n{heading}")
            else:
                pages[-1] += section
            pages[-1] += line
            section = ""
    return pages


async def send_report(bot, target, pages):
    for page in pages:
        await retry_operation(
            lambda: bot.send_message(target, page, link_preview_options=LinkPreviewOptions(is_disabled=True))
        )


async def deliver_report(bot, target, storage, channel_id, username, day, zone, alerts):
    scope = f"{channel_id}:{target}:{day.isoformat()}"
    missing_assignees = {}

    pages = await alerts.run(
        bot, REPORT_FORMATION, scope,
        lambda: report_pages(storage, channel_id, username, day, zone, missing_assignees=missing_assignees),
        repeat_safe=True,
    )
    alerts.clear(REPORT_FORMATION, scope)
    for category, row in missing_assignees.items():
        await alerts.missing_assignee(
            bot, channel_id, category, row["id"], post_link(channel_id, username, row["message_id"]),
        )
    try:
        await send_report(bot, target, pages)
    except Exception as error:
        await alerts.report(bot, REPORT_DELIVERY, scope, error)
        raise
    alerts.clear(REPORT_DELIVERY, scope)


async def deliver_daily_report(bot, storage, channel_id, username, day, zone, alerts):
    day_key = day.isoformat()
    scope = f"{channel_id}:{channel_id}:{day_key}"
    if await alerts.run(bot, REPORT_FORMATION, scope,
                        lambda: storage.report_reserved(channel_id, day_key), repeat_safe=True):
        return
    # On a restart, the polling loop may not have processed Telegram's queue yet.
    webhook = await alerts.run(bot, REPORT_FORMATION, scope, bot.get_webhook_info, repeat_safe=True)
    if webhook.pending_update_count:
        return
    if await alerts.run(bot, REPORT_FORMATION, scope,
                        lambda: storage.reserve_report(channel_id, day_key), repeat_safe=True):
        await deliver_report(bot, channel_id, storage, channel_id, username, day, zone, alerts)
        await alerts.run(bot, REPORT_DELIVERY, scope,
                         lambda: storage.finish_report(channel_id, day_key), repeat_safe=True)


async def run_schedule(bot, storage, channel_id, username, report_time, zone, repair_captions, alerts):
    while True:
        await repair_captions()
        now = datetime.now(zone)
        # Run after the day closes so late-night requests are included.
        day = now.date() - timedelta(days=1)
        if now.time() >= report_time:
            try:
                await deliver_daily_report(bot, storage, channel_id, username, day, zone, alerts)
            except Exception:
                # The incident is logged and a reserved report is never resent as a whole.
                pass
        await asyncio.sleep(30)
