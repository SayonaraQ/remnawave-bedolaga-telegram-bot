"""Промокод из снеговика: GET /cabinet/snowman, POST /cabinet/snowman/smash и активация."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes import snowman
from app.config import settings
from app.database.models import PromoCode, PromoCodeType, PromoCodeUse, PromoGroup, Tariff, User
from app.services import snowman_promo_service as service
from app.services.promocode_service import PromoCodeService
from app.utils import timezone
from tests.fixtures.sqlite_memory import memory_session


URL = '/cabinet/snowman'
TABLES = tuple(model.__table__ for model in (User, PromoCode, PromoCodeUse, PromoGroup, Tariff))
NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
# Полночь по Москве после 10 января.
ENDS = datetime(2027, 1, 10, 21, tzinfo=UTC)


class FakeCache:
    """SET NX с истечением по часам теста. ``up=False`` — Redis недоступен."""

    def __init__(self, clock: list[datetime]):
        self.clock, self.values, self.up = clock, {}, True

    async def get(self, key):
        value, dies = self.values.get(key, (None, self.clock[0]))
        return value if self.up and dies > self.clock[0] else None

    async def setnx(self, key, value, expire=None):
        if not self.up or await self.get(key) is not None:
            return False
        self.values[key] = (value, self.clock[0] + expire)
        return True


class World:
    def __init__(self, db: AsyncSession, client: AsyncClient, user: User, clock: list[datetime], cache: FakeCache):
        self.db, self.client, self.user, self.clock, self.cache = db, client, user, clock, cache
        self.roll = 99  # меньше шанса в настройках — выигрыш

    async def state(self) -> dict:
        response = await self.client.get(URL)
        assert response.status_code == 200, response.text
        return response.json()

    async def smash(self) -> dict:
        response = await self.client.post(f'{URL}/smash')
        assert response.status_code == 200, response.text
        return response.json()

    async def codes(self) -> int:
        return (await self.db.execute(select(func.count(PromoCode.id)))).scalar_one()


@contextlib.asynccontextmanager
async def _world(monkeypatch, *, until: str = '2027-01-10') -> AsyncIterator[World]:
    clock = [NOW]
    cache = FakeCache(clock)
    monkeypatch.setattr(service, '_utcnow', lambda: clock[0])
    monkeypatch.setattr(service, 'cache', cache)
    monkeypatch.setattr(settings, 'SNOWMAN_PROMO_UNTIL', until)
    for module in (service, timezone):
        monkeypatch.setattr(module, 'get_local_timezone', lambda: ZoneInfo('Europe/Moscow'))
    async with memory_session(monkeypatch, TABLES) as db:
        user = User(id=7, telegram_id=700, referral_code='snow')
        db.add(user)
        await db.commit()
        app = FastAPI()
        app.include_router(snowman.router, prefix='/cabinet')

        async def _db() -> AsyncIterator[AsyncSession]:
            yield db

        app.dependency_overrides[get_cabinet_db] = _db
        app.dependency_overrides[get_current_cabinet_user] = lambda: user
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://cabinet') as client:
            world = World(db, client, user, clock, cache)
            monkeypatch.setattr(service.secrets, 'randbelow', lambda _: world.roll)
            yield world


async def test_empty_snowman_comes_back_after_the_cooldown(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        assert await world.state() == {'active': True, 'next_at': None, 'prize': None, 'won': False}

        result = await world.smash()
        assert result['active'] is True
        assert result['won'] is False
        assert datetime.fromisoformat(result['next_at']) == NOW + timedelta(hours=6)

        # Пока он не собрался, жребий не бросаем, сколько ни присылай.
        world.roll = 0
        world.clock[0] += timedelta(hours=5, minutes=59)
        assert (await world.smash())['won'] is False
        assert (await world.state())['next_at'] == result['next_at']
        assert await world.codes() == 0

        world.clock[0] += timedelta(minutes=1)
        assert (await world.state())['next_at'] is None
        assert (await world.smash())['won'] is True


async def test_one_win_per_account(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        world.roll = 0
        result = await world.smash()
        assert result['won'] is True
        prize = result['prize']
        assert prize['code'].startswith('SNOW27-7-')
        assert (prize['discount_percent'], prize['last_day']) == (20, '2027-01-10')

        code = (await world.db.execute(select(PromoCode))).scalar_one()
        assert (code.type, code.max_uses) == (PromoCodeType.DISCOUNT.value, 1)
        assert service._CODE.match(code.code)
        assert code.valid_until.replace(tzinfo=UTC) == ENDS

        # Ни время, ни потерянный таймер второй попытки не дают; приз виден, пока не активирован.
        world.clock[0] += timedelta(days=2)
        world.cache.values.clear()
        assert await world.smash() == {'active': False, 'next_at': None, 'prize': prize, 'won': False}
        code.current_uses = 1
        await world.db.commit()
        assert (await world.state())['prize'] is None
        assert (await world.smash())['won'] is False
        assert await world.codes() == 1


async def test_win_is_decided_by_the_chance_setting(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'SNOWMAN_PROMO_CHANCE_PERCENT', 5)
    async with _world(monkeypatch) as world:
        world.roll = 5
        assert (await world.smash())['won'] is False
        world.clock[0] += timedelta(hours=6)
        world.roll = 4
        assert (await world.smash())['won'] is True


@pytest.mark.parametrize('until', ['', '10.01.2027', '2026-12-26'])
async def test_no_prizes_without_a_date_or_after_it(monkeypatch, until) -> None:
    async with _world(monkeypatch, until=until) as world:
        world.roll = 0
        nothing = {'active': False, 'next_at': None, 'prize': None, 'won': False}
        assert await world.state() == nothing
        assert await world.smash() == nothing
        assert await world.codes() == 0


async def test_last_day_is_included(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        world.clock[0] = ENDS - timedelta(minutes=1)
        assert (await world.state())['active'] is True
        world.clock[0] = ENDS
        assert (await world.state())['active'] is False


async def test_active_discount_closes_the_draw_until_it_ends(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        world.user.promo_offer_discount_percent = 10
        world.roll = 0
        assert (await world.smash())['won'] is False
        assert await world.codes() == 0
        world.user.promo_offer_discount_percent = 0
        assert (await world.smash())['won'] is True


async def test_no_draw_without_redis(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        world.cache.up = False
        world.roll = 0
        assert await world.smash() == {'active': False, 'next_at': None, 'prize': None, 'won': False}
        assert await world.codes() == 0


async def test_discount_ends_with_the_promo_however_late_it_is_activated(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        world.roll = 0
        await world.smash()
        code = (await world.db.execute(select(PromoCode))).scalar_one()

        text = await PromoCodeService()._apply_promocode_effects(world.db, world.user, code)

        assert world.user.promo_offer_discount_percent == 20
        assert world.user.promo_offer_discount_expires_at.replace(tzinfo=UTC) == ENDS
        assert '20%' in text
        assert '10.01' in text


async def test_code_does_not_fit_another_account(monkeypatch) -> None:
    async def user_by_id(_db, user_id):
        return User(id=user_id)

    monkeypatch.setattr('app.services.promocode_service.get_user_by_id', user_by_id)
    async with _world(monkeypatch) as world:
        world.roll = 0
        code = (await world.smash())['prize']['code']
        result = await PromoCodeService().activate_promocode(world.db, 8, code)
        assert result == {'success': False, 'error': 'not_found'}


async def test_login_is_required(monkeypatch) -> None:
    async with _world(monkeypatch) as world:
        app = world.client._transport.app
        del app.dependency_overrides[get_current_cabinet_user]
        assert (await world.client.get(URL)).status_code in {401, 403}
        assert (await world.client.post(f'{URL}/smash')).status_code in {401, 403}
