"""Autopay settings endpoints.

PATCH /subscription/autopay
PATCH /subscription/autopay/period
"""

from __future__ import annotations

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.services.autopay_period import resolve_autopay_period_candidate

from ...dependencies import get_cabinet_db, get_current_cabinet_user
from ...schemas.subscription import AutopayPeriodUpdateRequest, AutopayUpdateRequest


logger = structlog.get_logger(__name__)

router = APIRouter()


@router.patch('/autopay')
async def update_autopay(
    request: AutopayUpdateRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
):
    """Update autopay settings."""
    from .helpers import resolve_subscription

    subscription = await resolve_subscription(db, user, subscription_id)

    if not subscription:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='No subscription found',
        )

    if request.enabled:
        from app.services.cispay_recurrent_guard import require_no_cispay

        try:
            await require_no_cispay(db, user_id=user.id, subscription_id=subscription.id)
        except ValueError as error:
            await db.rollback()
            raise HTTPException(status_code=409, detail=str(error)) from None
        # Classic subscriptions cannot use autopay when tariff mode is enabled
        if settings.is_tariffs_mode() and not subscription.tariff_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Autopay is not available for classic subscriptions. Please purchase a tariff.',
            )

        # Триальные подписки — пробник, автопродление не имеет смысла
        # NULL-safe: is_trial can be None in legacy rows — treat as trial
        if subscription.is_trial is not False:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Autopay is not available for trial subscriptions',
            )

        # Суточные подписки имеют свой механизм продления (DailySubscriptionService),
        # глобальный autopay для них запрещён
        await db.refresh(subscription, ['tariff'])
        if subscription.tariff and getattr(subscription.tariff, 'is_daily', False):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Autopay is not available for daily subscriptions',
            )

    subscription.autopay_enabled = request.enabled

    if request.days_before is not None:
        subscription.autopay_days_before = request.days_before

    await db.commit()

    if request.enabled:
        # Обратное взаимоисключение: включение баланс-автоплатежа должно
        # отменить активную СБП-автоподписку Platega у той же подписки —
        # иначе оба движка продления начнут списывать параллельно (двойное
        # списание). Прямое взаимоисключение (СБП -> выключение
        # balance-autopay) уже реализовано в create_platega_sbp_subscription.
        from app.services.cashera_recurring_cancel import cancel_cashera_recurring_for_subscription_safe
        from app.services.payment.lava import cancel_lava_recurring_for_subscription_safe
        from app.services.payment.platega import cancel_platega_recurring_for_subscription_safe

        await cancel_platega_recurring_for_subscription_safe(db, subscription.id)

        await cancel_lava_recurring_for_subscription_safe(db, subscription.id)
        await cancel_cashera_recurring_for_subscription_safe(db, subscription.id)
    return {
        'message': 'Autopay settings updated',
        'autopay_enabled': subscription.autopay_enabled,
        'autopay_days_before': subscription.autopay_days_before,
    }


@router.patch('/autopay/period')
async def update_autopay_period(
    request: AutopayPeriodUpdateRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
    subscription_id: int | None = Query(None, description='Subscription ID for multi-tariff'),
):
    """Update the period used by autopay."""
    from .helpers import resolve_subscription

    subscription = await resolve_subscription(db, user, subscription_id)
    if not subscription:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='No subscription found')

    if getattr(user, 'restriction_subscription', False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Subscription renewal is restricted for this account',
        )

    if subscription.is_trial is not False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Autopay is not available for trial subscriptions',
        )

    if settings.is_tariffs_mode() and not subscription.tariff_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Autopay is not available for classic subscriptions. Please purchase a tariff.',
        )

    await db.refresh(subscription, ['tariff'])
    if subscription.tariff and getattr(subscription.tariff, 'is_daily', False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Autopay is not available for daily subscriptions',
        )

    period = resolve_autopay_period_candidate(request.period_days, subscription.tariff)
    if period is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Period is not available for this subscription',
        )

    subscription.autopay_period_days = period
    subscription.updated_at = datetime.now(UTC)
    await db.commit()
    return {'autopay_period_days': period, 'autopay_enabled': subscription.autopay_enabled}
