"""Валидация периода автопродления — общая для balance-autopay и СБП-рекуррентов.

Живёт отдельно от monitoring_service: платёжные модули (Platega, Cashera) зовут её при
оформлении, и импорт мониторинга оттуда замыкал кольцо
crud.subscription → payment.* → monitoring_service (CodeQL py/cyclic-import).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from app.config import settings


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.database.models import Subscription, Tariff, User

logger = structlog.get_logger(__name__)


def resolve_autopay_period_candidate(candidate, tariff) -> int | None:
    """Return ``candidate`` only if it is a valid renewal period for ``tariff``.

    Validation is **fail-closed**: we never let an unvalidated period drive
    autopay extension. Resolution order for the allowlist:

    1. ``tariff.get_available_periods()`` if the tariff exists and has any
       priced periods.
    2. ``settings.get_available_renewal_periods()`` as the global allowlist
       (for tariff-less / classic-mode subscriptions, or tariffs with empty
       ``period_prices``).

    Returns ``None`` for ``candidate`` that is falsy, non-positive, or not in
    either allowlist — letting the caller fall through to the next tier
    (typically ``tariff.get_shortest_period()`` and finally the hard 30-day
    floor).
    """
    if not candidate or candidate <= 0:
        return None

    available_periods: list[int] = []
    if tariff is not None:
        try:
            available_periods = list(tariff.get_available_periods() or [])
        except Exception:
            available_periods = []

    if not available_periods:
        try:
            available_periods = list(settings.get_available_renewal_periods() or [])
        except Exception:
            available_periods = []

    if not available_periods or candidate not in available_periods:
        return None
    return candidate


@dataclass(frozen=True)
class AutopayFallback:
    period_days: int | None
    price_kopeks: int | None
    minimum_kopeks: int


async def pick_affordable_autopay_period(
    db: AsyncSession,
    subscription: Subscription,
    user: User,
    tariff: Tariff,
    chosen_period: int,
    chosen_price_kopeks: int,
    balance_kopeks: int,
) -> AutopayFallback:
    """Find the longest affordable shorter period and the lowest renewal price."""
    from app.services.pricing_engine import pricing_engine

    period_days = None
    price_kopeks = None
    minimum_kopeks = chosen_price_kopeks
    for candidate in tariff.get_available_periods():
        if candidate >= chosen_period or not tariff.has_configured_price_for_period(candidate):
            continue

        try:
            pricing = await pricing_engine.calculate_renewal_price(db, subscription, candidate, user=user)
            candidate_price = pricing.final_total
        except Exception as error:
            logger.warning(
                'Не удалось рассчитать стоимость автопродления на более короткий срок',
                subscription_id=subscription.id,
                period_days=candidate,
                error=str(error),
            )
            continue

        minimum_kopeks = min(minimum_kopeks, candidate_price)
        if candidate_price <= balance_kopeks and (period_days is None or candidate > period_days):
            period_days = candidate
            price_kopeks = candidate_price

    return AutopayFallback(period_days, price_kopeks, minimum_kopeks)
