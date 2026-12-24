"""Цепочка триала на настоящем PostgreSQL: выдача 3 дней и проход целиком."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramForbiddenError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.database.models import DiscountOffer, Subscription, SubscriptionEvent, Tariff, User
from app.services import trial_followup_service as tf
from app.services.notification_settings_service import NotificationSettingsService
from app.utils.timezone import get_local_timezone
from tests.fixtures.postgres_db import postgres_engine


pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]

NOW = datetime.now(UTC).replace(hour=9, minute=0, second=0, microsecond=0)  # 12:00 МСК
TABLES = [
    User.__table__,
    Subscription.__table__,
    SubscriptionEvent.__table__,
    DiscountOffer.__table__,
    Tariff.__table__,
]


@pytest_asyncio.fixture
async def maker(postgres_database, monkeypatch, moscow_time):
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', True)
    monkeypatch.setattr(
        NotificationSettingsService, 'are_notifications_globally_enabled', classmethod(lambda cls: True)
    )
    async with postgres_engine(postgres_database, TABLES) as engine:
        yield async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest.fixture
def moscow_time(monkeypatch):
    monkeypatch.setattr(settings, 'TIMEZONE', 'Europe/Moscow')
    get_local_timezone.cache_clear()
    yield
    get_local_timezone.cache_clear()


@pytest.fixture
def panel(monkeypatch):
    update = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(tf.SubscriptionService, 'update_remnawave_user', update)
    return update


async def _person(maker, *, ended=timedelta(hours=1), events=(), user=None, sub=None):
    async with maker() as db:
        person = User(**{'telegram_id': 555, 'remnawave_id': 77, 'status': 'active', 'language': 'ru', **(user or {})})
        db.add(person)
        await db.flush()
        end = NOW - ended
        db.add(
            Subscription(
                **{
                    'user_id': person.id,
                    'status': 'expired' if ended > timedelta() else 'active',
                    'is_trial': True,
                    'start_date': end - timedelta(days=3),
                    'end_date': end,
                    'traffic_limit_gb': 10,
                    'device_limit': 2,
                    **(sub or {}),
                }
            )
        )
        for event_type, when, extra in events:
            db.add(SubscriptionEvent(user_id=person.id, event_type=event_type, occurred_at=when, extra=extra))
        await db.commit()
        return person.id


async def _events(maker):
    async with maker() as db:
        return sorted((await db.execute(select(SubscriptionEvent.event_type))).scalars().all())


async def _subscription(maker):
    async with maker() as db:
        return (await db.execute(select(Subscription))).scalars().one()


def _service(maker, usage, send=None):
    service = tf.TrialFollowupService(send or AsyncMock(), session_factory=maker)
    service._read_usage = AsyncMock(return_value=usage)
    return service


OFFERED = [(tf.BONUS_OFFERED, NOW - timedelta(minutes=30), None)]


async def test_two_presses_at_once_give_three_days_once(maker, panel):
    user_id = await _person(maker, events=OFFERED)

    async def press():
        async with maker() as db:
            return (await tf.grant_trial_bonus(db, user_id))[0]

    before = datetime.now(UTC)
    assert sorted(await asyncio.gather(press(), press())) == [tf.GRANT_OK, tf.GRANT_USED]

    subscription = await _subscription(maker)
    assert subscription.is_trial and subscription.status == 'active'
    assert timedelta(days=3) <= subscription.end_date - before < timedelta(days=3, minutes=1)
    assert (await _events(maker)).count(tf.BONUS_ACTIVATED) == 1
    assert panel.await_count == 1


@pytest.mark.parametrize(
    'case',
    [
        {'events': []},
        {'events': OFFERED, 'user': {'has_had_paid_subscription': True}},
        {'events': OFFERED, 'user': {'status': 'blocked'}},
        {'events': OFFERED, 'user': {'restriction_subscription': True}},
        {'events': OFFERED, 'sub': {'status': 'disabled'}},
        {'events': OFFERED, 'sub': {'is_trial': False, 'status': 'active'}},
    ],
    ids=['not_offered', 'paid', 'blocked', 'restricted', 'disabled', 'bought_meanwhile'],
)
async def test_bonus_is_refused(maker, panel, case):
    user_id = await _person(maker, **case)
    before = (await _subscription(maker)).end_date
    async with maker() as db:
        assert (await tf.grant_trial_bonus(db, user_id))[0] == tf.GRANT_UNAVAILABLE
    assert (await _subscription(maker)).end_date == before
    panel.assert_not_awaited()


async def test_panel_failure_goes_to_the_retry_queue(maker, panel, monkeypatch):
    from app.services import remnawave_retry_queue as queue

    enqueue = AsyncMock()
    monkeypatch.setattr(queue.remnawave_retry_queue, 'enqueue', lambda **kwargs: enqueue.call_args_list.append(kwargs))
    panel.return_value = None
    user_id = await _person(maker, events=OFFERED)
    async with maker() as db:
        assert (await tf.grant_trial_bonus(db, user_id))[0] == tf.GRANT_OK
    assert enqueue.call_args_list[0]['reset_traffic'] is True


async def test_not_tried_gets_the_bonus_offer_once(maker):
    await _person(maker)
    send = AsyncMock()
    service = _service(maker, tf.TrialUsage(True, 3), send)
    assert await service.run(NOW) == {tf.BONUS: 1}
    assert await service.run(NOW + timedelta(hours=1)) == {}

    user, text, keyboard = send.await_args.args
    assert user.telegram_id == 555 and 'Дарим ещё 3 дня' in text
    assert keyboard.inline_keyboard[0][0].callback_data == tf.BONUS_CALLBACK
    assert await _events(maker) == [tf.BONUS_OFFERED, 'trial_msg_bonus']


async def test_active_user_gets_end_then_discount(maker):
    await _person(maker)
    send = AsyncMock()
    service = _service(maker, tf.TrialUsage(True, 4000), send)
    assert await service.run(NOW) == {tf.END: 1}
    assert await service.run(NOW + timedelta(days=2)) == {tf.DISCOUNT: 1}

    _, text, keyboard = send.await_args.args
    assert 'Скидка 20 %' in text
    async with maker() as db:
        offer = (await db.execute(select(DiscountOffer))).scalars().one()
    assert offer.discount_percent == 20
    assert keyboard.inline_keyboard[0][0].callback_data == f'claim_discount_{offer.id}'


async def test_discount_shows_real_prices(maker):
    await _person(maker, events=[('trial_msg_end', NOW - timedelta(days=2), {'tried': True})], ended=timedelta(days=2))
    async with maker() as db:
        for name, devices, price in (('A', 1, 20000), ('B', 3, 30000), ('C', 3, 60000)):
            db.add(Tariff(name=name, device_limit=devices, traffic_limit_gb=70, period_prices={'30': price}))
        await db.commit()
    send = AsyncMock()
    assert await _service(maker, None, send).run(NOW) == {tf.DISCOUNT: 1}
    assert 'Месяц на одно устройство — 160 ₽ вместо 200, на три — 240 ₽ вместо 300.' in send.await_args.args[1]


@pytest.mark.parametrize(
    'person',
    [
        {'user': {'has_had_paid_subscription': True}},
        {'user': {'status': 'blocked'}},
        {'sub': {'status': 'disabled'}},
        {'sub': {'is_trial': False}},
        {'user': {'telegram_id': None, 'email': 'a@example.com', 'email_verified': False}},
        {'sub': {'start_date': NOW - timedelta(days=90)}},
    ],
    ids=['paid', 'blocked', 'disabled', 'bought', 'unverified_email', 'gifted_for_months'],
)
async def test_nobody_else_is_written_to(maker, person):
    await _person(maker, **person)
    send = AsyncMock()
    assert await _service(maker, tf.TrialUsage(False, 0), send).run(NOW) == {}
    send.assert_not_awaited()


async def test_old_trial_user_comes_back_for_three_days(maker, panel):
    """Триал полгода назад, 3 дня предложены рассылкой: включил, дни прошли, получил финал."""
    user_id = await _person(maker, ended=timedelta(days=160), events=OFFERED)
    async with maker() as db:
        code, subscription = await tf.grant_trial_bonus(db, user_id)
    assert code == tf.GRANT_OK
    assert subscription.end_date - subscription.start_date == pytest.approx(
        timedelta(days=3), abs=timedelta(seconds=30)
    )

    async with maker() as db:  # три дня прошли час назад
        row = await db.get(Subscription, subscription.id)
        row.status, row.start_date, row.end_date = 'expired', NOW - timedelta(days=3, hours=1), NOW - timedelta(hours=1)
        await db.commit()
    assert await _service(maker, tf.TrialUsage(True, 700)).run(NOW) == {tf.END: 1}


async def test_silent_panel_means_no_message_and_no_mark(maker):
    await _person(maker)
    send = AsyncMock()
    assert await _service(maker, None, send).run(NOW) == {}
    send.assert_not_awaited()
    assert await _events(maker) == []


async def test_night_and_disabled_flag_send_nothing(maker, monkeypatch):
    await _person(maker)
    service = _service(maker, tf.TrialUsage(False, 0))
    assert await service.run(NOW.replace(hour=20)) == {}
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', False)
    assert await service.run(NOW) == {}


async def test_blocked_bot_is_not_retried_but_network_error_is(maker):
    await _person(maker)
    blocked = AsyncMock(side_effect=TelegramForbiddenError(method=SimpleNamespace(), message='blocked'))
    broken = AsyncMock(side_effect=TimeoutError())

    assert await _service(maker, tf.TrialUsage(True, 900), broken).run(NOW) == {}
    assert await _events(maker) == []
    assert await _service(maker, tf.TrialUsage(True, 900), blocked).run(NOW) == {}
    assert await _events(maker) == ['trial_msg_end']


async def test_email_account_gets_days_together_with_the_letter(maker, panel, monkeypatch):
    letter = AsyncMock(return_value=True)
    monkeypatch.setattr(tf, 'send_followup_email', letter)
    await _person(maker, user={'telegram_id': None, 'email': 'a@example.com', 'email_verified': True})
    send = AsyncMock()

    assert await _service(maker, tf.TrialUsage(False, 0), send).run(NOW) == {tf.BONUS: 1}
    send.assert_not_awaited()
    assert 'Мы продлили его до' in letter.await_args.args[1]
    assert (await _subscription(maker)).status == 'active'
    assert tf.BONUS_ACTIVATED in await _events(maker)
