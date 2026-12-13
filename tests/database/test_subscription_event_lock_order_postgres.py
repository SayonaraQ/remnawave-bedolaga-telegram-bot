"""Renewal event vs. panel webhook: lock order and failure containment (13.12.2026).

Prod incident (also 19.11, 02.12, 09.12): a renewal committed the money and the
new end date, pushed the date to the panel, and the panel answered with
``user.modified`` at once. The webhook's accounting lease locks ``users`` and
then ``subscriptions`` (``lock_accounting_subscription``). At the same moment
the admin notification inserted into ``subscription_events``, whose FK triggers
fire by name: the ``subscription_id`` check (KEY SHARE on the subscription)
runs before the ``user_id`` check (KEY SHARE on the user). Opposite order, so
PostgreSQL killed the insert. The rollback then expired every ORM object of
the payment session, and the YooKassa webhook failed with ``MissingGreenlet``.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, inspect, select, text

from app.database.crud.subscription_event import create_subscription_event
from app.database.models import Base, Subscription, SubscriptionEvent, Transaction, User
from app.services import admin_notification_service as notifications
from tests.fixtures.postgres_db import postgres_session, postgres_sessions, wait_for_lock_waiter


pytestmark = pytest.mark.postgres
TABLES = list(Base.metadata.sorted_tables)
OLD_END = datetime(2026, 12, 15, 21, 27, tzinfo=UTC)
NEW_END = OLD_END + timedelta(days=60)


async def _seed(db):
    db.add(User(id=1, telegram_id=1, status='active', language='ru', balance_kopeks=0))
    await db.flush()
    db.add(
        Subscription(
            id=1,
            user_id=1,
            status='active',
            is_trial=False,
            device_limit=3,
            start_date=OLD_END - timedelta(days=30),
            end_date=NEW_END,
        )
    )
    db.add_all(
        [
            Transaction(
                id=1,
                user_id=1,
                type='deposit',
                amount_kopeks=130000,
                payment_method='yookassa',
                is_completed=True,
            ),
            Transaction(
                id=2,
                user_id=1,
                type='subscription_payment',
                amount_kopeks=-148000,
                payment_method='balance',
                is_completed=True,
            ),
        ]
    )
    await db.commit()


def _fail_event_insert(monkeypatch):
    """A real PostgreSQL error inside the event write (NOT NULL on event_type)."""
    create_event = notifications.create_subscription_event

    async def invalid_event(db, **kwargs):
        return await create_event(db, **{**kwargs, 'event_type': None})

    monkeypatch.setattr(notifications, 'create_subscription_event', invalid_event)
    errors = []

    def capture_error(message, **kwargs):
        errors.append((message, type(sys.exception()).__name__, kwargs))

    logger = MagicMock()
    logger.error.side_effect = capture_error
    monkeypatch.setattr(notifications, 'logger', logger)
    return errors


def _expired(*objects):
    """Objects whose column values would need IO (MissingGreenlet in sync access)."""
    return [
        type(obj).__name__
        for obj in objects
        if inspect(obj).expired_attributes & set(inspect(obj).mapper.column_attrs.keys())
    ]


FK_CHECK_ORDER = text(
    'SELECT c.conname FROM pg_trigger t JOIN pg_constraint c ON c.oid = t.tgconstraint '
    "WHERE t.tgrelid = 'subscription_events'::regclass AND t.tgname LIKE 'RI_ConstraintTrigger_c_%' "
    'ORDER BY t.tgname'
)


async def _use_prod_fk_check_order(db):
    """Make the user_id FK check fire last, as on the migrated prod schema.

    PostgreSQL fires the FK check triggers of one row in trigger-name order,
    i.e. constraint creation order. ``create_all`` creates the user_id FK first,
    the prod migrations created it last (subscription_id, transaction_id,
    user_id), and only that order takes the subscription lock first.
    Re-creating the same constraint gives it the newest name.
    """
    await db.execute(
        text(
            'ALTER TABLE subscription_events DROP CONSTRAINT subscription_events_user_id_fkey, '
            'ADD CONSTRAINT subscription_events_user_id_fkey '
            'FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE'
        )
    )
    await db.commit()
    order = list(dict.fromkeys((await db.execute(FK_CHECK_ORDER)).scalars()))
    assert order.index('subscription_events_subscription_id_fkey') < order.index('subscription_events_user_id_fkey')
    await db.commit()


async def test_event_insert_takes_user_lock_before_subscription(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=3) as (webhook, renewal, observer):
        await _use_prod_fk_check_order(webhook)
        await _seed(webhook)

        # Webhook side, same order as lock_accounting_subscription: User first.
        await webhook.execute(select(User.id).where(User.id == 1).with_for_update())
        insert = asyncio.create_task(
            create_subscription_event(
                renewal,
                user_id=1,
                event_type='renewal',
                subscription_id=1,
                transaction_id=2,
                amount_kopeks=148000,
            )
        )
        await wait_for_lock_waiter(observer)

        # Before the fix the insert already held KEY SHARE on the subscription
        # here, and this lock closed the cycle: deadlock detected.
        await asyncio.wait_for(
            webhook.execute(select(Subscription.id).where(Subscription.id == 1).with_for_update()),
            timeout=10,
        )
        await webhook.commit()

        event = await asyncio.wait_for(insert, timeout=10)
        assert event.id is not None
        assert await observer.scalar(select(func.count(SubscriptionEvent.id))) == 1


async def test_failed_renewal_event_keeps_caller_objects_and_sends_notice(postgres_database, monkeypatch):
    async with postgres_session(postgres_database, TABLES) as db:
        await _seed(db)
        user = await db.get(User, 1)
        subscription = await db.get(Subscription, 1)
        deposit = await db.get(Transaction, 1)  # stands for the caller's payment object
        renewal = await db.get(Transaction, 2)
        errors = _fail_event_insert(monkeypatch)
        service = notifications.AdminNotificationService(MagicMock())
        service._send_message = AsyncMock(return_value=True)
        monkeypatch.setattr(service, '_is_enabled', lambda: True)

        sent = await service.send_subscription_extension_notification(
            db,
            user,
            subscription,
            renewal,
            60,
            OLD_END,
            new_end_date=NEW_END,
            balance_after=0,
        )

        assert [kind for _, kind, _ in errors] == ['IntegrityError']
        assert errors[0][2]['user_id'] == 1
        assert sent is True
        service._send_message.assert_awaited_once()
        assert _expired(user, subscription, deposit, renewal) == []
        assert db.is_active
        assert await db.scalar(select(func.count(SubscriptionEvent.id))) == 0
        assert await db.scalar(select(func.count(Transaction.id))) == 2


async def test_event_failure_still_commits_callers_pending_state(postgres_database, monkeypatch):
    """The event is optional: losing it must not lose what the caller staged."""
    async with postgres_sessions(postgres_database, TABLES, count=2) as (db, reader):
        await _seed(db)
        user = await db.get(User, 1)
        _fail_event_insert(monkeypatch)
        user.balance_kopeks = 111
        service = notifications.AdminNotificationService(MagicMock())

        recorded = await service._record_subscription_event(
            db, event_type='renewal', user=user, subscription=None, transaction=None
        )

        assert recorded is False
        assert user.balance_kopeks == 111
        assert await reader.scalar(select(User.balance_kopeks).where(User.id == 1)) == 111
        assert await reader.scalar(select(func.count(SubscriptionEvent.id))) == 0


async def test_successful_event_commits_event_with_callers_state(postgres_database):
    async with postgres_sessions(postgres_database, TABLES, count=2) as (db, reader):
        await _seed(db)
        user = await db.get(User, 1)
        subscription = await db.get(Subscription, 1)
        renewal = await db.get(Transaction, 2)
        user.balance_kopeks = 222
        service = notifications.AdminNotificationService(MagicMock())

        recorded = await service._record_subscription_event(
            db,
            event_type='renewal',
            user=user,
            subscription=subscription,
            transaction=renewal,
            amount_kopeks=148000,
            message='Subscription renewed',
            extra={'extended_days': 60},
        )

        assert recorded is True
        assert _expired(subscription, renewal) == []
        # Only the server-side onupdate column of the updated row, as after any commit.
        assert inspect(user).expired_attributes & set(inspect(user).mapper.column_attrs.keys()) <= {'updated_at'}
        assert await reader.scalar(select(User.balance_kopeks).where(User.id == 1)) == 222
        event = await reader.scalar(select(SubscriptionEvent))
        assert (event.event_type, event.user_id, event.subscription_id, event.transaction_id) == ('renewal', 1, 1, 2)
        assert event.amount_kopeks == 148000
        assert event.extra == {'extended_days': 60}


async def test_broken_caller_transaction_rolls_back_and_reloads_objects(postgres_database, monkeypatch):
    """A failure outside the SAVEPOINT still rolls back; passed objects come back loaded."""
    async with postgres_session(postgres_database, TABLES) as db:
        await _seed(db)
        user = await db.get(User, 1)
        renewal = await db.get(Transaction, 2)
        errors = _fail_event_insert(monkeypatch)
        monkeypatch.setattr(notifications, 'create_subscription_event', create_subscription_event)
        db.add(Transaction(user_id=1, type=None, amount_kopeks=1))  # caller's broken pending row
        service = notifications.AdminNotificationService(MagicMock())

        recorded = await service._record_subscription_event(
            db, event_type='renewal', user=user, subscription=None, transaction=renewal
        )

        assert recorded is False
        assert errors and all(details['user_id'] == 1 for _, _, details in errors)
        assert db.is_active
        assert _expired(user, renewal) == []
        assert renewal.payment_method == 'balance'
        assert await db.scalar(select(func.count(Transaction.id))) == 2
        assert await db.scalar(select(func.count(SubscriptionEvent.id))) == 0
