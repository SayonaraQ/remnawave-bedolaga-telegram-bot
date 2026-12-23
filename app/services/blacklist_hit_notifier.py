"""Сообщает в админ-чат, что общий чёрный список кому-то отказал.

Список ведут посторонние, и попасть в него может как ферма, так и наш клиент.
Бот и кабинет закрываются обоим одинаково, поэтому в сообщении главное —
кем этот человек нам приходится.
"""

import asyncio
import html

import structlog

from app.bot_factory import create_bot
from app.database.crud.user import get_user_by_telegram_id
from app.database.database import AsyncSessionLocal
from app.database.models import User, UserStatus
from app.services.admin_notification_service import AdminNotificationService
from app.utils.cache import cache
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)

REPEAT_AFTER_SECONDS = 24 * 60 * 60
REASON_LIMIT = 200

_tasks: set[asyncio.Task] = set()


def report_blacklist_hit(telegram_id: int, username: str | None, reason: str | None) -> None:
    """Отправляет сообщение в фоне: отказ не должен ждать Telegram и базу."""
    task = asyncio.create_task(_report(telegram_id, username, reason))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _report(telegram_id: int, username: str | None, reason: str | None) -> None:
    key = f'blacklist_hit_reported:{telegram_id}'
    if not await cache.setnx(key, 1, expire=REPEAT_AFTER_SECONDS):
        return

    delivered = False
    try:
        delivered = await _send(_render(telegram_id, username, reason, await _who_is_it(telegram_id)))
    except Exception as error:
        logger.warning('Не удалось сообщить о срабатывании черного списка', telegram_id=telegram_id, error=error)
    if not delivered:
        # Недоставленное сообщение не считается показанным: следующая попытка повторит его.
        await cache.delete(key)


def _render(telegram_id: int, username: str | None, reason: str | None, who: str) -> str:
    name = f'@{html.escape(username.lstrip("@"))}, ' if username else ''
    return '\n'.join(
        [
            '🚫 <b>СРАБОТАЛ ЧЁРНЫЙ СПИСОК</b>',
            '',
            f'👤 <b>Кто:</b> {name}<code>{telegram_id}</code>',
            f'📄 <b>Причина в списке:</b> {html.escape((reason or "не указана")[:REASON_LIMIT])}',
            f'🧾 <b>У нас:</b> {who}',
            '',
            'Бот и кабинет отказывают ему, пока он в списке.',
        ]
    )


def describe_user(user: User | None) -> str:
    """Кем человек приходится нам: платил ли, есть ли сейчас подписка."""
    if user is None:
        return 'в боте не зарегистрирован'

    parts = [f'#{user.id}', 'платил' if user.has_had_paid_subscription else 'без оплат']
    active = [subscription for subscription in user.subscriptions if subscription.is_active]
    if active:
        # Платная важнее пробной, из одинаковых — та, что дольше.
        current = max(active, key=lambda subscription: (not subscription.is_trial, subscription.end_date))
        kind = 'пробный период' if current.is_trial else 'подписка'
        parts.append(f'{kind} до {format_local_datetime(current.end_date, "%d.%m.%Y")}')
    else:
        parts.append('действующей подписки нет')
    if user.status == UserStatus.BLOCKED.value:
        parts.append('уже заблокирован у нас')
    return ', '.join(parts)


async def _who_is_it(telegram_id: int) -> str:
    async with AsyncSessionLocal() as db:
        return describe_user(await get_user_by_telegram_id(db, telegram_id))


async def _send(text: str) -> bool:
    async with create_bot() as bot:
        return await AdminNotificationService(bot).send_admin_notification(text)
