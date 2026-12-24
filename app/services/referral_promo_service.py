"""Временные условия приглашений (форк, 2026-12).

Акцию задаёт дата её последнего дня. Пока акция открыта, повышенный процент и бонусы
стоят прямо в ``settings``: оттуда их читают начисления, бот и кабинет, поэтому все
показывают и платят одно и то же. После срока туда возвращаются обычные значения,
перезапуск не нужен.

Процент со всех пополнений действует до последнего дня акции. Бонусы за первую оплату и
процент с неё живут ещё ``REFERRAL_PROMO_BONUS_GRACE_DAYS`` дней: друг, который пришёл в
последний день, сначала проходит триал и платит позже.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import structlog

from app.config import settings
from app.localization.texts import Texts
from app.utils.timezone import to_local_datetime


logger = structlog.get_logger(__name__)

CHECK_SECONDS = 60
PERCENT = 'REFERRAL_COMMISSION_PERCENT'
FIRST_PERCENT = 'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT'
BONUSES = ('REFERRAL_FIRST_TOPUP_BONUS_KOPEKS', 'REFERRAL_INVITER_BONUS_KOPEKS')
MONTHS_RU = [
    'января',
    'февраля',
    'марта',
    'апреля',
    'мая',
    'июня',
    'июля',
    'августа',
    'сентября',
    'октября',
    'ноября',
    'декабря',
]

# Обычные условия, какими они были при старте процесса.
_usual: dict[str, int | None] = {}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def last_day() -> date | None:
    """Последний день акции или None, если акции нет."""
    raw = (settings.REFERRAL_PROMO_UNTIL or '').strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        logger.error('REFERRAL_PROMO_UNTIL: нужна дата вида 2027-01-10, акция не включена', value=raw)
        return None


def _open(moment: datetime, extra_days: int = 0) -> bool:
    until = last_day()
    return until is not None and to_local_datetime(moment).date() <= until + timedelta(days=extra_days)


def apply(moment: datetime | None = None) -> None:
    """Ставит условия, которые положены на этот момент."""
    moment = moment or _utcnow()
    if not _usual:
        _usual.update({name: getattr(settings, name) for name in (PERCENT, FIRST_PERCENT, *BONUSES)})

    wanted = dict(_usual)
    percent = settings.REFERRAL_PROMO_COMMISSION_PERCENT
    if percent and _open(moment):
        wanted[PERCENT] = percent
    if _open(moment, settings.REFERRAL_PROMO_BONUS_GRACE_DAYS):
        if percent:
            wanted[FIRST_PERCENT] = percent
        if settings.REFERRAL_PROMO_BONUS_KOPEKS:
            wanted.update(dict.fromkeys(BONUSES, settings.REFERRAL_PROMO_BONUS_KOPEKS))

    for name, value in wanted.items():
        if getattr(settings, name) != value:
            setattr(settings, name, value)
            logger.info('Условия приглашений изменены по дате акции', setting=name, value=value)


def promo_until(moment: datetime | None = None) -> date | None:
    """Последний день акции, пока она открыта."""
    return last_day() if _open(moment or _utcnow()) else None


def commission_line(
    texts: Texts, referrer, moment: datetime | None = None, *, key: str = 'REFERRAL_PROMO_COMMISSION_NEXT'
) -> str | None:
    """Строка о проценте со сроком. None — акции нет или у человека личный процент."""
    until = promo_until(moment)
    usual = _usual.get(PERCENT)
    if (
        until is None
        or usual is None
        or usual == settings.REFERRAL_COMMISSION_PERCENT
        or getattr(referrer, 'referral_commission_percent', None) is not None
    ):
        return None
    day = f'{until.day} {MONTHS_RU[until.month - 1]}' if texts.language == 'ru' else until.strftime('%d.%m')
    return texts.t(key).format(date=day, percent=settings.REFERRAL_COMMISSION_PERCENT, usual=usual)


async def run_referral_promo() -> None:
    """Следит за датами акции, пока работает бот. Без акции сразу завершается."""
    if last_day() is None:
        return
    while True:
        try:
            apply()
        except Exception as error:
            logger.error('Не удалось применить условия приглашений', error=error)
        await asyncio.sleep(CHECK_SECONDS)
