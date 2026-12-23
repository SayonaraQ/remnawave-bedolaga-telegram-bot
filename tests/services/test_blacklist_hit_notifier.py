"""Срабатывание общего чёрного списка видно в админ-чате.

Список ведут посторонние: в нём может оказаться и ферма, и наш платящий клиент.
Бот и кабинет отказывают обоим одинаково, поэтому сообщение обязано говорить,
кто это, и не теряться молча.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Message

from app.config import settings
from app.middlewares import blacklist as middleware_module
from app.services import blacklist_hit_notifier as module
from app.services.blacklist_service import BlacklistService
from app.utils.timezone import format_local_datetime
from tests.services.user_reminders.test_import_cycle import _graph, _path


class _Cache:
    """Redis в памяти: только то, чем пользуется модуль."""

    def __init__(self):
        self.keys: dict[str, int] = {}

    async def setnx(self, key, value, expire=None):
        if key in self.keys:
            return False
        self.keys[key] = expire
        return True

    async def delete(self, key):
        return self.keys.pop(key, None) is not None


@pytest.fixture
def chat(monkeypatch):
    """Админ-чат: sent — что дошло, up — доступен ли Telegram, user — кого нашли в базе."""
    state = SimpleNamespace(sent=[], up=True, user=None, cache=_Cache())

    async def send(text):
        if state.up:
            state.sent.append(text)
        return state.up

    async def find(_telegram_id):
        if isinstance(state.user, Exception):
            raise state.user
        return module.describe_user(state.user)

    monkeypatch.setattr(module, 'cache', state.cache)
    monkeypatch.setattr(module, '_send', send)
    monkeypatch.setattr(module, '_who_is_it', find)
    return state


@pytest.fixture
def blacklist(monkeypatch):
    monkeypatch.setattr(settings, 'BLACKLIST_CHECK_ENABLED', True)
    monkeypatch.setattr(settings, 'BLACKLIST_IGNORE_ADMINS', True)
    monkeypatch.setattr(settings, 'ADMIN_IDS', '900')
    service = BlacklistService()
    service.blacklist_data = [(111, '', 'Шаринг'), (222, '@resold', 'Перепродажа'), (900, '', 'Скам')]
    service.last_update = datetime.now(UTC)
    service.on_hit = module.report_blacklist_hit
    return service


async def _check(service, telegram_id, username=None):
    service._check_cache.clear()  # кэш проверки живёт 5 минут, здесь важен повтор после него
    result = await service.is_user_blacklisted(telegram_id, username)
    await asyncio.gather(*module._tasks)
    return result


def _subscription(*, days, trial=False):
    end = datetime.now(UTC) + timedelta(days=days)
    return SimpleNamespace(is_active=days > 0, is_trial=trial, end_date=end)


def _user(*, paid, subscriptions=(), status='active'):
    return SimpleNamespace(id=7, status=status, has_had_paid_subscription=paid, subscriptions=list(subscriptions))


@pytest.mark.asyncio
async def test_refused_person_is_reported_with_id_name_and_reason(chat, blacklist):
    assert await _check(blacklist, 111, 'someone') == (True, 'Шаринг')

    assert len(chat.sent) == 1
    for part in ('<code>111</code>', '@someone', 'Шаринг'):
        assert part in chat.sent[0]


@pytest.mark.asyncio
async def test_same_person_is_reported_once_a_day(chat, blacklist):
    await _check(blacklist, 111)
    await _check(blacklist, 111)

    assert len(chat.sent) == 1
    assert list(chat.cache.keys.values()) == [24 * 60 * 60]


@pytest.mark.asyncio
async def test_match_by_username_is_reported_too(chat, blacklist):
    assert await _check(blacklist, 333, 'Resold') == (True, 'Перепродажа')

    assert '<code>333</code>' in chat.sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('telegram_id', [444, 900], ids=['not listed', 'admin is ignored'])
async def test_nobody_refused_means_no_message(chat, blacklist, telegram_id):
    assert await _check(blacklist, telegram_id) == (False, None)

    assert chat.sent == []


@pytest.mark.asyncio
async def test_undelivered_message_is_sent_on_the_next_hit(chat, blacklist):
    chat.up = False
    await _check(blacklist, 111)
    chat.up = True
    await _check(blacklist, 111)

    assert len(chat.sent) == 1


@pytest.mark.asyncio
async def test_database_failure_keeps_the_refusal_and_the_next_attempt(chat, blacklist):
    chat.user = RuntimeError('database is down')
    assert await _check(blacklist, 111) == (True, 'Шаринг')
    chat.user = None
    await _check(blacklist, 111)

    assert len(chat.sent) == 1


@pytest.mark.asyncio
async def test_text_from_the_outside_list_cannot_add_markup(chat, blacklist):
    blacklist.blacklist_data = [(111, '', '<a href="https://example.com">' + 'x' * 5000)]
    await _check(blacklist, 111)

    assert '<a href' not in chat.sent[0]
    assert '&lt;a href' in chat.sent[0]
    assert len(chat.sent[0]) < 1000


@pytest.mark.parametrize(
    ('user', 'expected'),
    [
        (None, ['в боте не зарегистрирован']),
        (_user(paid=True, subscriptions=[_subscription(days=20)]), ['#7', 'платил', 'подписка до']),
        (_user(paid=True, subscriptions=[_subscription(days=-3)]), ['платил', 'действующей подписки нет']),
        (_user(paid=False, subscriptions=[_subscription(days=2, trial=True)]), ['без оплат', 'пробный период до']),
        (_user(paid=False), ['без оплат', 'действующей подписки нет']),
        (_user(paid=False, status='blocked'), ['уже заблокирован у нас']),
    ],
    ids=['stranger', 'paying client', 'former client', 'trial', 'never paid', 'blocked by us'],
)
def test_description_tells_who_the_person_is_to_us(user, expected):
    text = module.describe_user(user)

    for part in expected:
        assert part in text


def test_paid_subscription_is_shown_before_a_trial():
    paid = _subscription(days=5)
    text = module.describe_user(_user(paid=True, subscriptions=[_subscription(days=30, trial=True), paid]))

    assert f'подписка до {format_local_datetime(paid.end_date, "%d.%m.%Y")}' in text
    assert 'пробный' not in text


@pytest.mark.asyncio
async def test_message_refused_by_the_bot_reaches_the_admin_chat(chat, blacklist, monkeypatch):
    monkeypatch.setattr(middleware_module, 'blacklist_service', blacklist)
    blacklist.on_hit = None  # подключает сам бот, когда ставит свою проверку
    message = MagicMock(spec=Message, answer=AsyncMock())
    message.from_user = SimpleNamespace(id=111, username='someone', is_bot=False)
    handler = AsyncMock()

    await middleware_module.BlacklistMiddleware()(handler, message, {})
    await asyncio.gather(*module._tasks)

    handler.assert_not_awaited()
    assert len(chat.sent) == 1
    assert '<code>111</code>' in chat.sent[0]


@pytest.mark.parametrize('name', ['app.services.blacklist_service', 'app.services.blacklist_hit_notifier'])
def test_blacklist_modules_stay_off_import_cycles(name):
    """Проверку списка импортирует кабинет: кольцо через неё роняло бы бота на старте."""
    graph = _graph()
    for neighbour in sorted(graph[name]):
        chain = _path(graph, neighbour, name)
        assert chain is None, f'{name} -> ' + ' -> '.join(chain)
