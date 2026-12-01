import asyncio
import logging
import re
import sqlite3
from datetime import datetime
from inspect import isawaitable

from aiohttp import ClientConnectorError
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)


log = logging.getLogger(__name__)
PUBLICATION = "Публикация обращения"
REPORT_FORMATION = "Формирование отчёта"
REPORT_DELIVERY = "Отправка отчёта"
REMINDER = "Публикация напоминания в комментариях"
ASSIGNEE = "Определение ответственного"
CHANNEL_PERMISSIONS = "Проверка прав в канале"
DISCUSSION_PERMISSIONS = "Проверка прав в группе обсуждений"


async def retry_operation(operation, *, repeat_safe=False):
    for attempt in range(4):
        try:
            result = operation()
            return await result if isawaitable(result) else result
        except TelegramRetryAfter as error:
            delay = error.retry_after
            if attempt == 3:
                raise
        except TelegramNetworkError as error:
            if attempt == 3 or not (repeat_safe or definitely_not_sent(error)):
                raise
            delay = 2 ** attempt
        except (TelegramServerError, sqlite3.OperationalError) as error:
            busy = (getattr(error, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if attempt == 3 or not repeat_safe or not (isinstance(error, TelegramServerError) or busy):
                raise
            delay = 2 ** attempt
        log.warning("Временная техническая ошибка. Повтор %s из 3 через %s с.", attempt + 1, delay)
        await asyncio.sleep(delay)


def definitely_not_sent(error):
    return isinstance(error, (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
                              TelegramUnauthorizedError)) or (
        isinstance(error, TelegramNetworkError)
        and isinstance(error.__cause__ or error.__context__, ClientConnectorError)
    )


def describe_error(error):
    reason = error.message if isinstance(error, TelegramAPIError) else str(error)
    reason = re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", "[токен скрыт]", reason)
    return f"{type(error).__name__} — {' '.join(reason.split())[:600]}"


class CriticalAlerts:
    def __init__(self, storage, recipients, zone):
        self.storage = storage
        self.recipients = recipients
        self.zone = zone
        self._fallback_claims = set()

    def clear(self, operation, scope):
        scope = str(scope)
        try:
            self.storage.clear_critical_alert(operation, scope)
        except sqlite3.Error as error:
            log.error("Не удалось закрыть уведомление [%s]: %s", scope, describe_error(error))
        for recipient in self.recipients:
            self._fallback_claims.discard((operation, scope, recipient))

    async def report(self, bot, operation, scope, error, *, request_id=None, link=None):
        reason = describe_error(error)
        log.error("%s [%s]: %s%s%s", operation, scope, reason,
                  f" · обращение № {request_id:04d}" if request_id is not None else "",
                  f" · {link}" if link else "")
        when = datetime.now(self.zone).strftime("%d.%m.%Y %H:%M:%S %Z (UTC%z)")
        lines = ["Критическая ошибка бота", f"Операция — {operation}", f"Время — {when}",
                 f"Причина — {reason}"]
        if request_id is not None:
            lines.append(f"Обращение № {request_id:04d}")
        if link:
            lines.append(link)
        text = "\n".join(lines)
        for recipient in sorted(self.recipients):
            key = (operation, str(scope), recipient)
            if key in self._fallback_claims:
                continue
            try:
                if not self.storage.claim_critical_alert(*key):
                    continue
            except sqlite3.Error as storage_error:
                log.error("Не удалось сохранить уведомление [%s]: %s", scope, describe_error(storage_error))
                # The storage may be the source of the incident. Deduplicate in memory in that case.
                self._fallback_claims.add(key)
            try:
                await retry_operation(lambda: bot.send_message(recipient, text))
            except TelegramAPIError as notification_error:
                log.error("Не удалось уведомить технического администратора %s [%s]: %s",
                          recipient, scope, describe_error(notification_error))

    async def missing_assignee(self, bot, channel_id, category, request_id, link=None):
        await self.report(
            bot, ASSIGNEE, f"{channel_id}:{category}",
            ValueError(f"В категории «{category}» отсутствует ответственный."),
            request_id=request_id, link=link,
        )

    async def run(self, bot, operation, scope, action, *, repeat_safe=False, request_id=None, link=None):
        try:
            return await retry_operation(action, repeat_safe=repeat_safe)
        except Exception as error:
            await self.report(bot, operation, scope, error, request_id=request_id, link=link)
            raise
