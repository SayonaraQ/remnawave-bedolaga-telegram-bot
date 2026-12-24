"""Кнопки сообщений триала: «Включить 3 дня» и ответ о причине ухода."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.handlers.subscription import trial_followup as handlers
from app.services import trial_followup_service as tf
from app.utils.timezone import get_local_timezone


USER = SimpleNamespace(id=42, language='ru')


@pytest.fixture(autouse=True)
def moscow_time(monkeypatch):
    monkeypatch.setattr(settings, 'TIMEZONE', 'Europe/Moscow')
    get_local_timezone.cache_clear()
    yield
    get_local_timezone.cache_clear()


def _callback(data):
    message = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock())
    return SimpleNamespace(data=data, answer=AsyncMock(), message=message)


async def test_bonus_button_confirms_with_the_new_date(monkeypatch):
    subscription = SimpleNamespace(end_date=datetime(2026, 12, 27, 11, 30, tzinfo=UTC))
    monkeypatch.setattr(handlers, 'grant_trial_bonus', AsyncMock(return_value=(tf.GRANT_OK, subscription)))
    callback = _callback(tf.BONUS_CALLBACK)
    await handlers.activate_trial_bonus(callback, USER, SimpleNamespace())
    assert '27 декабря, 14:30' in callback.message.answer.await_args.args[0]
    callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


@pytest.mark.parametrize(
    ('code', 'expected'), [(tf.GRANT_USED, 'уже были включены'), (tf.GRANT_UNAVAILABLE, 'Напишите в поддержку')]
)
async def test_bonus_button_explains_a_refusal(monkeypatch, code, expected):
    monkeypatch.setattr(handlers, 'grant_trial_bonus', AsyncMock(return_value=(code, None)))
    callback = _callback(tf.BONUS_CALLBACK)
    await handlers.activate_trial_bonus(callback, USER, SimpleNamespace())
    assert expected in callback.answer.await_args.args[0]
    callback.message.answer.assert_not_awaited()


@pytest.mark.parametrize(
    ('reason', 'expected'),
    [('connect', 'разберёмся'), ('quality', 'разберёмся'), ('price', 'Спасибо'), ('noneed', 'Спасибо')],
)
async def test_reason_is_recorded_and_answered(monkeypatch, reason, expected):
    record = AsyncMock()
    monkeypatch.setattr(handlers, 'create_subscription_event', record)
    callback = _callback(tf.WHY_CALLBACK_PREFIX + reason)
    await handlers.answer_trial_why(callback, USER, SimpleNamespace())
    assert record.await_args.kwargs['extra'] == {'reason': reason}
    assert expected in callback.message.answer.await_args.args[0]


async def test_unknown_reason_is_ignored(monkeypatch):
    record = AsyncMock()
    monkeypatch.setattr(handlers, 'create_subscription_event', record)
    await handlers.answer_trial_why(_callback('trial_why_hack'), USER, SimpleNamespace())
    record.assert_not_awaited()
