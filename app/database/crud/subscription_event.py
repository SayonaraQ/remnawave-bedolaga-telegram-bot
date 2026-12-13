from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database.models import SubscriptionEvent, User


async def create_subscription_event(
    db: AsyncSession,
    *,
    user_id: int,
    event_type: str,
    subscription_id: int | None = None,
    transaction_id: int | None = None,
    amount_kopeks: int | None = None,
    currency: str | None = None,
    message: str | None = None,
    occurred_at: datetime | None = None,
    extra: dict[str, Any] | None = None,
    commit: bool = True,
) -> SubscriptionEvent:
    # The INSERT's FK checks fire in constraint creation order: on the migrated
    # schema the subscription row is locked (KEY SHARE) before the user row.
    # The accounting lease of the panel webhook locks User, then Subscription
    # (lock_accounting_subscription), so a renewal event racing the panel's
    # user.modified echo deadlocked. Lock the user row first, in the same order.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(read=True, key_share=True))
    event = SubscriptionEvent(
        user_id=user_id,
        event_type=event_type,
        subscription_id=subscription_id,
        transaction_id=transaction_id,
        amount_kopeks=amount_kopeks,
        currency=currency,
        message=message,
        occurred_at=occurred_at or datetime.now(UTC),
        extra=extra or None,
    )
    db.add(event)
    if not commit:
        await db.flush()
        return event
    await db.commit()
    await db.refresh(event)
    return event


async def list_subscription_events(
    db: AsyncSession,
    *,
    limit: int,
    offset: int,
    event_types: Iterable[str] | None = None,
    user_id: int | None = None,
) -> tuple[list[SubscriptionEvent], int]:
    base_query = select(SubscriptionEvent)
    filters = []

    if event_types:
        filters.append(SubscriptionEvent.event_type.in_(set(event_types)))
    if user_id:
        filters.append(SubscriptionEvent.user_id == user_id)

    if filters:
        base_query = base_query.where(and_(*filters))

    # По колонке, а не func.count(): иначе без фильтров FROM теряется и total = 1.
    # См. tests/webapi/test_list_total_counts_rows.py.
    total_query = base_query.with_only_columns(func.count(SubscriptionEvent.id)).order_by(None)
    total = await db.scalar(total_query) or 0

    result = await db.execute(
        base_query.options(selectinload(SubscriptionEvent.user))
        .order_by(SubscriptionEvent.occurred_at.desc())
        .offset(offset)
        .limit(limit)
    )

    return result.scalars().all(), int(total)
