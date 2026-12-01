from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes.subscription_modules import autopay as route, helpers
from app.cabinet.schemas.subscription import AutopayPeriodUpdateRequest
from app.config import settings
from app.database.models import Subscription, Tariff, User


@pytest.fixture
def autopay_context(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    subscription = Subscription(
        id=42,
        tariff_id=5,
        tariff=Tariff(id=5, is_daily=False, period_prices={'30': 30000, '60': 58000, '90': 85000}),
        is_trial=False,
        autopay_enabled=False,
        autopay_days_before=3,
        autopay_period_days=90,
        updated_at=datetime.now(UTC) - timedelta(days=1),
    )
    user = User(id=1, restriction_subscription=False)
    db = AsyncMock()
    resolve_subscription = AsyncMock(return_value=subscription)
    monkeypatch.setattr(helpers, 'resolve_subscription', resolve_subscription)
    return subscription, user, db, resolve_subscription


@pytest.mark.parametrize('enabled', [True, False])
async def test_update_autopay_period_preserves_autopay_enabled(autopay_context, enabled):
    subscription, user, db, resolve_subscription = autopay_context
    subscription.autopay_enabled = enabled
    old_updated_at = subscription.updated_at

    result = await route.update_autopay_period(
        AutopayPeriodUpdateRequest(period_days=60), user=user, db=db, subscription_id=subscription.id
    )

    assert result == {'autopay_period_days': 60, 'autopay_enabled': enabled}
    assert subscription.autopay_period_days == 60
    assert subscription.autopay_enabled is enabled
    assert subscription.autopay_days_before == 3
    assert subscription.updated_at > old_updated_at
    assert subscription.updated_at.tzinfo is UTC
    resolve_subscription.assert_awaited_once_with(db, user, subscription.id)
    db.refresh.assert_awaited_once_with(subscription, ['tariff'])
    db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ('case', 'status_code', 'detail'),
    [
        ('unavailable', 400, 'Period is not available for this subscription'),
        ('trial', 400, 'Autopay is not available for trial subscriptions'),
        ('legacy_trial', 400, 'Autopay is not available for trial subscriptions'),
        ('daily', 400, 'Autopay is not available for daily subscriptions'),
        ('classic', 400, 'Autopay is not available for classic subscriptions. Please purchase a tariff.'),
        ('restricted', 403, 'Subscription renewal is restricted for this account'),
        ('missing', 404, 'No subscription found'),
    ],
)
async def test_update_autopay_period_rejects_invalid_requests(autopay_context, case, status_code, detail):
    subscription, user, db, resolve_subscription = autopay_context
    old_updated_at = subscription.updated_at
    if case == 'trial':
        subscription.is_trial = True
    elif case == 'legacy_trial':
        subscription.is_trial = None
    elif case == 'daily':
        subscription.tariff.is_daily = True
    elif case == 'classic':
        subscription.tariff_id = None
        subscription.tariff = None
    elif case == 'restricted':
        user.restriction_subscription = True
    elif case == 'missing':
        resolve_subscription.return_value = None

    with pytest.raises(HTTPException) as exc:
        await route.update_autopay_period(
            AutopayPeriodUpdateRequest(period_days=45 if case == 'unavailable' else 60),
            user=user,
            db=db,
            subscription_id=None,
        )

    assert exc.value.status_code == status_code
    assert exc.value.detail == detail
    assert subscription.autopay_period_days == 90
    assert subscription.updated_at == old_updated_at
    db.commit.assert_not_awaited()
