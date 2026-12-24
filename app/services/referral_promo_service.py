"""Временные условия приглашений (форк, 2026-12).

Акцию задаёт дата её последнего дня. Обычные условия лежат в ``settings`` и не меняются:
повышенные процент и бонусы накладываются в момент расчёта или показа. Поэтому после срока
возвращать нечего, а правка настроек во время акции не теряется.

Процент со всех пополнений действует до последнего дня акции. Бонусы за первую оплату и
процент с неё живут ещё ``REFERRAL_PROMO_BONUS_GRACE_DAYS`` дней: друг, который пришёл в
последний день, сначала проходит триал и платит позже.

Акция только повышает условия и не трогает людей с личным процентом.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import structlog

from app.config import settings
from app.utils.timezone import to_local_datetime


logger = structlog.get_logger(__name__)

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


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _last_day() -> date | None:
    raw = (settings.REFERRAL_PROMO_UNTIL or '').strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        logger.error('REFERRAL_PROMO_UNTIL: нужна дата вида 2027-01-10, акция не действует', value=raw)
        return None


def _open(extra_days: int = 0) -> bool:
    if settings.is_referral_levels_scheme():
        return False  # там награды считаются по таблице уровней, акция их не меняет
    until = _last_day()
    return until is not None and to_local_datetime(_utcnow()).date() <= until + timedelta(days=extra_days)


def promo_until() -> date | None:
    """Последний день акции, пока она открыта."""
    return _last_day() if _open() else None


def _raise_percent(usual: int, referrer, is_open: bool) -> int:
    if not is_open or getattr(referrer, 'referral_commission_percent', None) is not None:
        return usual
    return max(usual, min(100, settings.REFERRAL_PROMO_COMMISSION_PERCENT))


def commission_percent(usual: int, referrer=None) -> int:
    """Процент с пополнений с учётом акции."""
    return _raise_percent(usual, referrer, _open())


def first_payment_percent(usual: int, referrer=None) -> int:
    """Процент с первой оплаты: акция держит его ещё несколько дней после срока."""
    return _raise_percent(usual, referrer, _open(settings.REFERRAL_PROMO_BONUS_GRACE_DAYS))


def _raise_bonus(usual: int, paying: bool) -> int:
    if not _open(settings.REFERRAL_PROMO_BONUS_GRACE_DAYS if paying else 0):
        return usual
    return max(usual, settings.REFERRAL_PROMO_BONUS_KOPEKS)


def friend_bonus(*, paying: bool = False) -> int:
    """Бонус другу за первую оплату, в копейках.

    ``paying`` — деньги начисляются сейчас. Обещание новым людям кончается вместе с
    акцией, а выплата обещанного — на несколько дней позже.
    """
    return _raise_bonus(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS, paying)


def inviter_bonus(*, paying: bool = False) -> int:
    """Бонус пригласившему за первую оплату друга, в копейках. ``paying`` — как выше."""
    return _raise_bonus(settings.REFERRAL_INVITER_BONUS_KOPEKS, paying)


def commission_line(texts, referrer, *, key: str = 'REFERRAL_PROMO_COMMISSION_NEXT') -> str | None:
    """Строка о проценте со сроком. None — акция этому человеку процент не повышает."""
    until = promo_until()
    usual = settings.REFERRAL_COMMISSION_PERCENT
    percent = commission_percent(usual, referrer)
    if until is None or percent == usual:
        return None
    day = f'{until.day} {MONTHS_RU[until.month - 1]}' if texts.language == 'ru' else until.strftime('%d.%m')
    return texts.t(key).format(date=day, percent=percent, usual=usual)
