"""Сообщения триала (форк, 2026-12): какой шаг и когда."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import settings
from app.localization.texts import get_texts
from app.services import trial_followup_service as tf
from app.utils.timezone import get_local_timezone


START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
END = START + timedelta(days=3)


@pytest.fixture(autouse=True)
def moscow_time(monkeypatch):
    monkeypatch.setattr(settings, 'TIMEZONE', 'Europe/Moscow')
    get_local_timezone.cache_clear()
    yield
    get_local_timezone.cache_clear()


def _state(sent=(), **kwargs):
    return tf.TrialState(start=START, end=END, sent=dict(sent), **kwargs)


@pytest.mark.parametrize(
    ('now', 'sent', 'expected'),
    [
        (START + timedelta(minutes=59), {}, None),
        (START + timedelta(hours=1), {}, tf.HINT1),
        (START + timedelta(hours=13), {}, tf.HINT1),
        (START + timedelta(hours=2), {tf.HINT1: START + timedelta(hours=1)}, None),
        # первая подсказка не ушла за сутки — сразу вторая, без двух подряд
        (START + timedelta(hours=25), {}, tf.HINT2),
        (START + timedelta(hours=25), {tf.HINT1: START + timedelta(hours=20)}, None),
        (START + timedelta(hours=32), {tf.HINT1: START + timedelta(hours=20)}, tf.HINT2),
        (START + timedelta(hours=40), {tf.HINT2: START + timedelta(hours=30)}, None),
        (END - timedelta(hours=5), {}, None),
        # триал кончился ночью — сообщение утром
        (END + timedelta(minutes=5), {}, tf.FINISH),
        (END + timedelta(hours=13), {}, tf.FINISH),
        (END + timedelta(hours=24), {}, None),
        (END + timedelta(hours=2), {tf.END: END}, None),
        (END + timedelta(hours=2), {tf.BONUS: END}, None),
        (END + timedelta(days=7), {tf.BONUS: END}, tf.WHY),
        (END + timedelta(days=7), {tf.BONUS: END, tf.WHY: END + timedelta(days=7)}, None),
        (END + timedelta(days=9), {tf.BONUS: END}, None),
    ],
)
def test_due_slot_by_time(now, sent, expected):
    assert tf.due_slot(now, _state(sent)) == expected


def test_old_trials_get_nothing_when_the_feature_is_switched_on():
    """Включение не должно разослать сообщения тем, кто закончил до него."""
    for days in (1, 2, 7, 8):
        assert tf.due_slot(END + timedelta(days=days), _state()) is None


@pytest.mark.parametrize(
    ('tried', 'days', 'expected'),
    [(True, 1, None), (True, 2, tf.DISCOUNT), (True, 6, None), (False, 2, None), (True, 7, tf.WHY)],
)
def test_discount_only_for_those_who_used_the_trial(tried, days, expected):
    state = _state({tf.END: END}, tried=tried)
    assert tf.due_slot(END + timedelta(days=days), state) == expected


def test_after_bonus_days_no_hints_and_a_final_message():
    state = _state({tf.BONUS: START}, bonus_offered=True, bonus_taken=True)
    assert tf.due_slot(END - timedelta(days=1), state) is None
    assert tf.due_slot(END + timedelta(hours=1), state) == tf.FINISH
    # второй раз 3 дня не предлагаются, даже если человек так и не попробовал
    assert tf.resolve_step(tf.FINISH, state, tf.TrialUsage(False, 0)) == tf.END


@pytest.mark.parametrize(
    ('slot', 'connected', 'used_mb', 'expected'),
    [
        (tf.HINT1, False, 0, tf.HINT1),
        (tf.HINT1, True, 0, None),
        (tf.HINT2, True, 500, None),
        (tf.FINISH, False, 0, tf.BONUS),
        (tf.FINISH, True, 49, tf.BONUS),
        (tf.FINISH, True, 50, tf.END),
    ],
)
def test_panel_data_decides(slot, connected, used_mb, expected):
    assert tf.resolve_step(slot, _state(), tf.TrialUsage(connected, used_mb)) == expected


def test_messages_count_per_trial_but_bonus_counts_for_life():
    subscription = SimpleNamespace(start_date=START, end_date=END)
    old = START - timedelta(days=100)
    events = [
        SimpleNamespace(event_type='trial_msg_end', occurred_at=old, extra={'tried': True}),
        SimpleNamespace(event_type=tf.BONUS_OFFERED, occurred_at=old, extra=None),
        SimpleNamespace(event_type=tf.BONUS_ACTIVATED, occurred_at=old, extra=None),
        SimpleNamespace(event_type='trial_msg_hint1', occurred_at=START + timedelta(hours=1), extra=None),
    ]
    state = tf.build_state(subscription, events)
    assert set(state.sent) == {tf.HINT1}
    assert state.bonus_offered and state.bonus_taken and not state.tried


@pytest.mark.parametrize(('hour_utc', 'expected'), [(6, False), (7, True), (17, True), (18, False)])
def test_send_window_is_moscow_daytime(hour_utc, expected):
    assert tf.in_send_window(datetime(2026, 12, 1, hour_utc, 30, tzinfo=UTC)) is expected


@pytest.mark.parametrize(
    ('enabled', 'trial', 'expected'), [(True, True, True), (True, False, False), (False, True, False)]
)
def test_only_trials_lose_the_generic_expiry_notice(monkeypatch, enabled, trial, expected):
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', enabled)
    subscription = SimpleNamespace(is_trial=trial, start_date=START, end_date=END)
    assert tf.takes_over_expiry_notice(subscription) is expected


def test_long_free_subscription_keeps_the_generic_notice(monkeypatch):
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', True)
    gifted = SimpleNamespace(is_trial=True, start_date=START, end_date=START + timedelta(days=90))
    assert tf.takes_over_expiry_notice(gifted) is False


def test_texts_exist_in_russian_and_never_say_vpn():
    texts = get_texts('ru')
    keys = [key for key in texts._values if key.startswith('TRIAL_FOLLOWUP_')]
    assert len(keys) == 20
    for key in keys:
        value = texts.t(key)
        assert value and 'vpn' not in value.lower() and 'впн' not in value.lower()
