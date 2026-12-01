from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from sqlalchemy import select

from app.config import settings
from app.database.models import Base, Subscription, SubscriptionStatus, Tariff, Transaction, User
from app.services import subscription_renewal_service
from app.services.autopay_period import AutopayFallback, pick_affordable_autopay_period
from app.services.monitoring_service import MonitoringService
from app.services.pricing_engine import pricing_engine
from tests.fixtures.sqlite_memory import memory_session


TABLES = list(Base.metadata.sorted_tables)


class _FakePanelSync:
    async def update_remnawave_user(self, db, subscription, **kwargs):
        return SimpleNamespace(id=9001, used_traffic_bytes=0)


def _rows(chosen_period: int | None, balance_kopeks: int) -> list:
    now = datetime.now(UTC)
    return [
        User(
            id=1,
            telegram_id=1001,
            first_name='U',
            language='ru',
            status='active',
            balance_kopeks=balance_kopeks,
            remnawave_id=9001,
        ),
        Tariff(
            id=1,
            name='Тариф',
            description='',
            is_active=True,
            is_daily=False,
            period_prices={'30': 30000, '60': 58000, '90': 85000},
            traffic_limit_gb=100,
            device_limit=1,
            allowed_squads=['squad-1'],
            display_order=1,
        ),
        Subscription(
            id=10,
            remnawave_short_id='fallback1',
            remnawave_id=9001,
            user_id=1,
            status=SubscriptionStatus.ACTIVE.value,
            is_trial=False,
            start_date=now - timedelta(days=29),
            end_date=now + timedelta(hours=6),
            traffic_limit_gb=100,
            traffic_used_gb=0.0,
            device_limit=1,
            tariff_id=1,
            connected_squads=['squad-1'],
            autopay_enabled=True,
            autopay_days_before=3,
            autopay_period_days=chosen_period,
        ),
    ]


@pytest.mark.parametrize(
    ('chosen_period', 'balance', 'renewed_days', 'balance_after', 'required'),
    [
        pytest.param(90, 85000, 90, 0, None, id='chosen-affordable'),
        pytest.param(90, 60000, 60, 2000, None, id='longest-affordable'),
        pytest.param(90, 30000, 30, 0, None, id='shortest-affordable'),
        pytest.param(90, 10000, 0, 10000, 30000, id='insufficient-for-any-period'),
        pytest.param(30, 85000, 30, 55000, None, id='never-longer-than-chosen'),
        pytest.param(None, 20000, 0, 20000, 30000, id='default-shortest-unaffordable'),
    ],
)
async def test_autopay_renews_for_affordable_period(
    monkeypatch, chosen_period, balance, renewed_days, balance_after, required
):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'MULTI_TARIFF_ENABLED', True)
    monkeypatch.setattr(settings, 'DEFAULT_AUTOPAY_PERIOD_DAYS', 0)
    monkeypatch.setattr(subscription_renewal_service, 'with_admin_notification_service', AsyncMock())
    notify_failure = AsyncMock()
    monkeypatch.setattr(MonitoringService, '_maybe_notify_autopay_failure', notify_failure)

    service = MonitoringService.__new__(MonitoringService)
    service.bot = None
    service._notified_users = set()
    service._autopay_fail_state = {}
    service.subscription_service = _FakePanelSync()

    async with memory_session(monkeypatch, TABLES) as db:
        db.add_all(_rows(chosen_period, balance))
        await db.commit()
        before = (await db.get(Subscription, 10)).end_date

        await service._process_autopayments(db)

        subscription = await db.get(Subscription, 10)
        await db.refresh(subscription)
        user = await db.get(User, 1)
        transaction = (await db.execute(select(Transaction))).scalar_one_or_none()

        assert subscription.end_date - before == timedelta(days=renewed_days)
        assert subscription.autopay_period_days == chosen_period
        assert user.balance_kopeks == balance_after
        if required is None:
            notify_failure.assert_not_awaited()
            assert transaction.amount_kopeks == balance_after - balance
            assert f'на {renewed_days} дней' in transaction.description
        else:
            notify_failure.assert_awaited_once()
            assert notify_failure.await_args.args[1] == required
            assert transaction is None


async def test_fallback_skips_a_candidate_whose_pricing_raises(monkeypatch):
    db = object()
    subscription = Subscription(id=10)
    user = User(id=1)
    tariff = Tariff(period_prices={'15': 10000, '30': 30000, '60': 58000, '90': 85000, '120': 100000})
    calculate_price = AsyncMock(
        side_effect=[SimpleNamespace(final_total=8000), SimpleNamespace(final_total=25000), ValueError('bad price')]
    )
    monkeypatch.setattr(pricing_engine, 'calculate_renewal_price', calculate_price)

    result = await pick_affordable_autopay_period(db, subscription, user, tariff, 90, 85000, 60000)

    assert result == AutopayFallback(period_days=30, price_kopeks=25000, minimum_kopeks=8000)
    assert calculate_price.await_args_list == [call(db, subscription, period, user=user) for period in (15, 30, 60)]


async def test_fallback_skips_unpriced_period_and_keeps_free_period(monkeypatch):
    db = object()
    subscription = Subscription(id=10)
    user = User(id=1)
    tariff = Tariff(period_prices={'30': 0, '60': None, '90': 85000})
    calculate_price = AsyncMock(return_value=SimpleNamespace(final_total=0))
    monkeypatch.setattr(pricing_engine, 'calculate_renewal_price', calculate_price)

    result = await pick_affordable_autopay_period(db, subscription, user, tariff, 90, 85000, 0)

    assert result == AutopayFallback(period_days=30, price_kopeks=0, minimum_kopeks=0)
    calculate_price.assert_awaited_once_with(db, subscription, 30, user=user)


async def test_fallback_minimum_includes_the_chosen_period(monkeypatch):
    tariff = Tariff(period_prices={'30': 30000, '60': 20000})
    calculate_price = AsyncMock(return_value=SimpleNamespace(final_total=30000))
    monkeypatch.setattr(pricing_engine, 'calculate_renewal_price', calculate_price)

    result = await pick_affordable_autopay_period(object(), Subscription(id=10), User(id=1), tariff, 60, 20000, 10000)

    assert result == AutopayFallback(period_days=None, price_kopeks=None, minimum_kopeks=20000)
