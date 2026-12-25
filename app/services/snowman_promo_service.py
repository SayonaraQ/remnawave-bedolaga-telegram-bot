"""Промокод из снеговика (форк, зима 2026/27).

Снеговика на карточке кабинета можно разбить снежками. Броски видит только браузер, и
проверить их нельзя, поэтому всё, что стоит денег, решает бот: пускает к розыгрышу раз в
``SNOWMAN_PROMO_COOLDOWN_HOURS`` часов, сам бросает жребий и выдаёт аккаунту один
промокод на скидку за сезон.

Таймер лежит в Redis. Выигрыш — обычный промокод ``SNOW27-<id>-XXXXXX``: по номеру
аккаунта в коде видно, кто уже выиграл и чей он, отдельная таблица не нужна.
"""

from __future__ import annotations

import math
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.promocode import create_promocode
from app.database.models import PromoCode, PromoCodeType, User
from app.utils.cache import cache, cache_key
from app.utils.promo_offer import get_user_active_promo_discount_percent
from app.utils.timezone import get_local_timezone, to_local_datetime


logger = structlog.get_logger(__name__)

_CODE = re.compile(r'^SNOW\d{2}-(\d+)-[0-9A-F]{6}$')


@dataclass(frozen=True)
class SnowmanPrize:
    code: str
    discount_percent: int
    last_day: date


@dataclass(frozen=True)
class SnowmanState:
    """``active`` — за снеговика сейчас можно получить промокод, ``next_at`` — когда он соберётся."""

    active: bool = False
    next_at: datetime | None = None
    prize: SnowmanPrize | None = None
    won: bool = False


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _last_day() -> date | None:
    raw = (settings.SNOWMAN_PROMO_UNTIL or '').strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        logger.error('SNOWMAN_PROMO_UNTIL: нужна дата вида 2027-01-10, промокоды не выпадают', value=raw)
        return None


def _day_end(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=get_local_timezone()).astimezone(UTC)


def code_owner(code: str) -> int | None:
    """Чей это промокод из снеговика. None — промокод не отсюда."""
    match = _CODE.match(code.upper())
    return int(match.group(1)) if match else None


def last_day_of(promocode: PromoCode) -> date:
    """Последний день скидки: срок в базе — полночь следующего дня."""
    return to_local_datetime(promocode.valid_until - timedelta(seconds=1)).date()


async def _won_code(db: AsyncSession, user_id: int, season: date) -> PromoCode | None:
    result = await db.execute(
        select(PromoCode).where(PromoCode.code.startswith(f'SNOW{season:%y}-{user_id}-', autoescape=True)).limit(1)
    )
    return result.scalar_one_or_none()


def _prize(promocode: PromoCode) -> SnowmanPrize | None:
    if not promocode.is_valid:
        return None  # уже активирован, выключен или просрочен
    return SnowmanPrize(promocode.code, promocode.balance_bonus_kopeks, last_day_of(promocode))


def _timer_key(user_id: int) -> str:
    return cache_key('snowman_promo', user_id)


async def _next_at(user_id: int) -> datetime | None:
    raw = await cache.get(_timer_key(user_id))
    return datetime.fromisoformat(raw) if raw else None


async def get_state(db: AsyncSession, user: User) -> SnowmanState:
    last_day = _last_day()
    if last_day is None or _utcnow() >= _day_end(last_day):
        return SnowmanState()
    won = await _won_code(db, user.id, last_day)
    if won:
        return SnowmanState(prize=_prize(won))
    if get_user_active_promo_discount_percent(user) > 0:
        return SnowmanState()  # вторую скидку поверх действующей активировать нельзя
    return SnowmanState(active=True, next_at=await _next_at(user.id))


async def smash(db: AsyncSession, user: User) -> SnowmanState:
    """Снеговик разбит: один розыгрыш, следующий — когда он соберётся."""
    state = await get_state(db, user)
    if not state.active or state.next_at:
        return state

    hours = max(1, settings.SNOWMAN_PROMO_COOLDOWN_HOURS)
    next_at = _utcnow() + timedelta(hours=hours)
    # Пропускает к розыгрышу один запрос из скольких угодно одновременных. Без Redis не пускает никого.
    if not await cache.setnx(_timer_key(user.id), next_at.isoformat(), expire=timedelta(hours=hours)):
        next_at = await _next_at(user.id)
        return SnowmanState(active=next_at is not None, next_at=next_at)

    if secrets.randbelow(100) >= settings.SNOWMAN_PROMO_CHANCE_PERCENT:
        return SnowmanState(active=True, next_at=next_at)

    last_day = _last_day()
    # Таймер в Redis можно потерять, а выигрыш на аккаунт один: решает строка пользователя в базе.
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    if last_day is None or await _won_code(db, user.id, last_day):
        return await get_state(db, user)

    ends = _day_end(last_day)
    promocode = await create_promocode(
        db,
        code=f'SNOW{last_day:%y}-{user.id}-{secrets.token_hex(3)}',
        type=PromoCodeType.DISCOUNT,
        balance_bonus_kopeks=max(1, min(100, settings.SNOWMAN_PROMO_DISCOUNT_PERCENT)),
        # У скидки это срок в часах. Точный конец ставит активация: valid_until промокода.
        subscription_days=math.ceil((ends - _utcnow()).total_seconds() / 3600),
        valid_until=ends,
    )
    logger.info('Из снеговика выпал промокод', user_id=user.id, code=promocode.code)
    return SnowmanState(prize=_prize(promocode), won=True)
