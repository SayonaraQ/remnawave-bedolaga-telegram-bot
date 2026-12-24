"""Временные условия приглашений: включаются и выключаются датой, без перезапуска."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.localization.texts import get_texts
from app.services import referral_promo_service as promo, referral_service
from app.utils.timezone import get_local_timezone


TERMS = {
    'REFERRAL_COMMISSION_PERCENT': 5,
    'REFERRAL_FIRST_PAYMENT_COMMISSION_PERCENT': None,
    'REFERRAL_FIRST_TOPUP_BONUS_KOPEKS': 10000,
    'REFERRAL_INVITER_BONUS_KOPEKS': 10000,
}
DURING = datetime(2027, 1, 10, 20, 59, tzinfo=UTC)  # 10 января 23:59 МСК
AFTER = datetime(2027, 1, 10, 21, 0, tzinfo=UTC)  # 11 января 00:00 МСК
LAST_BONUS = datetime(2027, 1, 17, 20, 59, tzinfo=UTC)
OVER = datetime(2027, 1, 17, 21, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _promo(monkeypatch):
    get_local_timezone.cache_clear()
    monkeypatch.setattr(settings, 'TIMEZONE', 'Europe/Moscow')
    for name, value in {
        **TERMS,
        'REFERRAL_MINIMUM_TOPUP_KOPEKS': 15000,
        'REFERRAL_RECURRING_COMMISSION_TIERS': '',
        'REFERRAL_REWARD_SCHEME': 'legacy',
        'REFERRAL_MAX_COMMISSION_PAYMENTS': 0,
        'REFERRAL_PROMO_UNTIL': '2027-01-10',
        'REFERRAL_PROMO_COMMISSION_PERCENT': 10,
        'REFERRAL_PROMO_BONUS_KOPEKS': 20000,
        'REFERRAL_PROMO_BONUS_GRACE_DAYS': 7,
    }.items():
        monkeypatch.setattr(settings, name, value)
    yield
    get_local_timezone.cache_clear()


def _at(monkeypatch, moment):
    monkeypatch.setattr(promo, '_utcnow', lambda: moment)


def _person(percent=None):
    return SimpleNamespace(id=2, referral_commission_percent=percent)


def _shown():
    return promo.commission_percent(5), promo.friend_bonus(), promo.inviter_bonus()


def _paid():
    return promo.first_payment_percent(5), promo.friend_bonus(paying=True), promo.inviter_bonus(paying=True)


def test_doubles_everything_until_the_last_day_ends(monkeypatch):
    _at(monkeypatch, DURING)
    assert _shown() == _paid() == (10, 20000, 20000)


@pytest.mark.parametrize('moment', [AFTER, LAST_BONUS])
def test_friend_who_came_on_the_last_day_still_brings_the_promised_reward(monkeypatch, moment):
    """Новым людям обещаем уже обычное, а за пришедших в акцию платим обещанное."""
    _at(monkeypatch, moment)
    assert _shown() == (5, 10000, 10000)
    assert _paid() == (10, 20000, 20000)


def test_usual_terms_come_back_by_themselves(monkeypatch):
    _at(monkeypatch, OVER)
    assert _shown() == _paid() == (5, 10000, 10000)


def test_settings_stay_untouched_and_admin_edits_work_at_once(monkeypatch):
    _at(monkeypatch, DURING)
    _shown()
    assert {name: getattr(settings, name) for name in TERMS} == TERMS
    monkeypatch.setattr(settings, 'REFERRAL_INVITER_BONUS_KOPEKS', 30000)
    assert promo.inviter_bonus() == 30000


@pytest.mark.parametrize('until', ['', '10.01.2027', 'soon'])
def test_no_date_or_a_broken_one_keeps_usual_terms(monkeypatch, until):
    _at(monkeypatch, DURING)
    monkeypatch.setattr(settings, 'REFERRAL_PROMO_UNTIL', until)
    assert _shown() == _paid() == (5, 10000, 10000)
    assert promo.promo_until() is None


def test_zero_leaves_that_part_of_the_terms_alone(monkeypatch):
    _at(monkeypatch, DURING)
    monkeypatch.setattr(settings, 'REFERRAL_PROMO_COMMISSION_PERCENT', 0)
    assert _shown() == _paid() == (5, 20000, 20000)


def test_levels_scheme_is_not_affected(monkeypatch):
    _at(monkeypatch, DURING)
    monkeypatch.setattr(settings, 'REFERRAL_REWARD_SCHEME', 'levels')
    assert _shown() == _paid() == (5, 10000, 10000)
    assert promo.promo_until() is None


@pytest.mark.parametrize('personal', [0, 30])
@pytest.mark.parametrize('moment', [DURING, AFTER])
@pytest.mark.parametrize('is_first_payment', [True, False])
async def test_personal_percent_wins_over_the_promo(monkeypatch, personal, moment, is_first_payment):
    _at(monkeypatch, moment)
    percent = await referral_service.calculate_referral_commission_percent(
        AsyncMock(), _person(personal), is_first_payment=is_first_payment
    )
    assert percent == personal
    assert promo.commission_line(get_texts('ru'), _person(personal)) is None


@pytest.mark.parametrize(('moment', 'first', 'later'), [(DURING, 10, 10), (AFTER, 10, 5), (OVER, 5, 5)])
async def test_percent_that_is_really_paid(monkeypatch, moment, first, later):
    _at(monkeypatch, moment)
    calculate = referral_service.calculate_referral_commission_percent
    assert await calculate(AsyncMock(), _person(), is_first_payment=True) == first
    assert await calculate(AsyncMock(), _person(), is_first_payment=False) == later


@pytest.mark.parametrize('key', ['REFERRAL_PROMO_COMMISSION_NEXT', 'REFERRAL_PROMO_COMMISSION_LINE'])
@pytest.mark.parametrize('language', ['ru', 'ua', 'en', 'fa', 'zh'])
def test_commission_line_names_the_end_date_and_the_usual_percent(monkeypatch, language, key):
    _at(monkeypatch, DURING)
    line = promo.commission_line(get_texts(language), _person(), key=key)
    assert ('10 января' if language == 'ru' else '10.01') in line
    assert '10%' in line
    assert '5%' in line


def test_no_promo_line_after_the_end(monkeypatch):
    _at(monkeypatch, AFTER)
    assert promo.commission_line(get_texts('ru'), _person()) is None


async def _first_topup(monkeypatch, moment, amount=16000):
    _at(monkeypatch, moment)
    user = SimpleNamespace(
        id=1, telegram_id=101, full_name='Friend', referred_by_id=2, has_made_first_topup=False, language='ru'
    )
    referrer = SimpleNamespace(
        id=2, telegram_id=202, full_name='Inviter', email=None, language='ru', referral_commission_percent=None
    )
    paid, sent = [], []
    monkeypatch.setattr(referral_service, 'get_user_by_id', AsyncMock(side_effect=[user, referrer]))
    monkeypatch.setattr(
        referral_service,
        'add_user_balance',
        AsyncMock(side_effect=lambda db, who, sum_, *a, **k: paid.append((who.id, sum_)) or True),
    )
    monkeypatch.setattr(referral_service, 'create_referral_earning', AsyncMock())
    monkeypatch.setattr(referral_service, 'get_user_campaign_id', AsyncMock(return_value=None))
    monkeypatch.setattr(referral_service, 'get_referral_reward_payment_count', AsyncMock(return_value=0))
    monkeypatch.setattr(
        referral_service,
        'send_referral_notification',
        AsyncMock(side_effect=lambda bot, chat, text, **k: sent.append((chat, text))),
    )
    db = SimpleNamespace(commit=AsyncMock(), execute=AsyncMock())
    assert await referral_service.process_referral_topup(db, 1, amount, SimpleNamespace())
    return paid, dict(sent)


async def test_month_with_the_trial_discount_brings_the_full_bonus(monkeypatch):
    """160 ₽ — месяц со скидкой 20 % из цепочки триала."""
    paid, sent = await _first_topup(monkeypatch, DURING)
    assert paid == [(1, 20000), (2, 21600)]
    assert 'До 10 января' in sent[202]
    assert 'потом 5%' in sent[202]


async def test_after_the_last_day_the_notice_promises_only_the_usual_percent(monkeypatch):
    paid, sent = await _first_topup(monkeypatch, AFTER)
    assert paid == [(1, 20000), (2, 21600)]
    assert 'будете получать 5% комиссии' in sent[202]
    assert 'января' not in sent[202]


async def test_payment_after_the_promo_brings_usual_rewards(monkeypatch):
    paid, _ = await _first_topup(monkeypatch, OVER, 20000)
    assert paid == [(1, 10000), (2, 11000)]
