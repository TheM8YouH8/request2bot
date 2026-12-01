import asyncio
from datetime import datetime, time, timedelta

from aiogram.types import LinkPreviewOptions

from categories import routing_for_category
from channels import post_link
from incidents import REPORT_DELIVERY, REPORT_FORMATION, retry_operation
from storage import STATUS_DONE, STATUS_NEW, STATUS_PLANNED, STATUS_VIEWED


GROUPS = (
    (STATUS_NEW, "⚪"),
    (STATUS_VIEWED, "👀"),
    (STATUS_PLANNED, "✍️"),
    (STATUS_DONE, "🤝"),
)


def report_pages(storage, channel_id, username, day, zone, *, missing_assignees=None):
    start = datetime.combine(day, time.min, zone).timestamp()
    end = datetime.combine(day + timedelta(days=1), time.min, zone).timestamp()
    requests = storage.requests_for_period(channel_id, start, end, include_backlog=True)
    title = f"Отчёт за {day:%d.%m.%Y}"
    totals = " · ".join(
        f"{icon} {sum(row['status'] == status for row in requests)}"
        for status, icon in GROUPS
    )
    header = f"{title}\nВсего: {len(requests)} · {totals}"
    day_total = sum(start <= row["published_at"] < end for row in requests)
    if day_total != len(requests):
        header += f"\nЗа день: {day_total}"
    if not requests:
        return [header + "\n\nЗа этот день обращений пока нет."]

    pages = [header]
    for status, icon in GROUPS:
        rows = [row for row in requests if row["status"] == status]
        if not rows:
            continue
        heading = f"{icon} {status}"
        footer = ""
        if status == STATUS_NEW:
            heading += " (за всё время)"
            assignees = {}
            for row in rows:
                _, assignee = routing_for_category(row["category"])
                if assignee:
                    assignees[assignee] = None
                elif missing_assignees is not None:
                    missing_assignees.setdefault(row["category"], row)
            if assignees:
                footer = "\n\nОтветственные — " + ", ".join(assignees)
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


async def run_schedule(bot, storage, channel_id, username, report_time, zone, repair_captions, alerts):
    while True:
        await repair_captions()
        now = datetime.now(zone)
        # Run after the day closes so late-night requests are included.
        day = now.date() - timedelta(days=1)
        day_key = day.isoformat()
        if now.time() >= report_time:
            scope = f"{channel_id}:{channel_id}:{day_key}"

            try:
                if await alerts.run(bot, REPORT_FORMATION, scope,
                                    lambda: storage.reserve_report(channel_id, day_key), repeat_safe=True):
                    await deliver_report(bot, channel_id, storage, channel_id, username, day, zone, alerts)
                    await alerts.run(bot, REPORT_DELIVERY, scope,
                                     lambda: storage.finish_report(channel_id, day_key), repeat_safe=True)
            except Exception:
                # The incident is logged and a reserved report is never resent as a whole.
                pass
        await asyncio.sleep(30)
