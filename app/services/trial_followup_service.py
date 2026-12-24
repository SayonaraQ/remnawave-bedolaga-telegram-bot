"""Сообщения триала и одноразовые 3 дня (форк, 2026-12).

Раньше после триала уходило одно общее «Подписка истекла»: его получали и те, кто
активно пользовался, и те, кто так и не подключился. Здесь шесть сообщений, каждое —
один раз за триал: подсказки не подключившимся, 3 дня тем, кто не успел попробовать,
приглашение остаться и скидка тем, кто пользовался, вопрос о причине через неделю.

Отметки лежат в ``subscription_events``, а не в ``sent_notifications``: вторые стирает
любое продление, а 3 дня даются один раз на человека и должны пережить и продление,
и удаление подписки при повторном /start.

Дизайн: infra-ansible, docs/superpowers/specs/2026-12-24-trial-followup-design.md
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import structlog
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.discount_offer import upsert_discount_offer
from app.database.crud.subscription import extend_subscription
from app.database.crud.subscription_event import create_subscription_event
from app.database.crud.tariff import get_tariffs_for_user
from app.database.crud.user import get_user_by_id, lock_user_for_pricing
from app.database.database import AsyncSessionLocal
from app.database.models import Subscription, SubscriptionEvent, SubscriptionStatus, User, UserStatus
from app.localization.texts import get_texts
from app.services.notification_settings_service import NotificationSettingsService
from app.services.subscription_service import SubscriptionService
from app.utils.miniapp_buttons import build_miniapp_or_callback_button, build_subscription_extend_button
from app.utils.notification_prefs import is_promo_offers_enabled, is_subscription_expiry_enabled
from app.utils.promo_offer import get_user_active_promo_discount_percent
from app.utils.timezone import to_local_datetime


logger = structlog.get_logger(__name__)

HINT1 = 'hint1'
HINT2 = 'hint2'
BONUS = 'bonus'
END = 'end'
DISCOUNT = 'discount'
WHY = 'why'
FINISH = 'finish'  # не сообщение, а развилка: BONUS или END решает трафик

EVENT_PREFIX = 'trial_msg_'
BONUS_OFFERED = 'trial_bonus_offered'
BONUS_ACTIVATED = 'trial_bonus_activated'
WHY_ANSWER = 'trial_why_answer'

BONUS_DAYS = 3
# Триал бывает и бесплатной подпиской, которую владелец продлил вручную на месяцы или
# годы. «Пробный период закончился» — не про неё, ей остаётся обычное уведомление.
MAX_TRIAL_LENGTH = timedelta(days=10)
TRIED_MB = 50
DISCOUNT_PERCENT = 20
DISCOUNT_HOURS = 72
DISCOUNT_OFFER_TYPE = 'trial_followup_discount'
SEND_HOURS = range(10, 21)
MONTHS_RU = (
    'января',
    'февраля',
    'марта',
    'апреля',
    'мая',
    'июня',
    'июля',
    'августа',
    'сентября',
    'октября',
    'ноября',
    'декабря',
)

BONUS_CALLBACK = 'trial_bonus_activate'
WHY_CALLBACK_PREFIX = 'trial_why_'
WHY_REASONS = ('connect', 'quality', 'price', 'noneed')

GRANT_OK = 'ok'
GRANT_USED = 'used'
GRANT_UNAVAILABLE = 'unavailable'

SendMessage = Callable[[User, str, InlineKeyboardMarkup], Awaitable[object]]


@dataclass(frozen=True)
class TrialState:
    """Что известно о триале без похода в панель."""

    start: datetime
    end: datetime
    sent: Mapping[str, datetime] = field(default_factory=dict)
    bonus_offered: bool = False
    bonus_taken: bool = False
    tried: bool = False


@dataclass(frozen=True)
class TrialUsage:
    connected: bool
    used_mb: float


def in_send_window(now: datetime) -> bool:
    return to_local_datetime(now).hour in SEND_HOURS


def due_slot(now: datetime, state: TrialState) -> str | None:
    """Какой шаг подошёл по времени. Решают ли его данные панели — см. ``resolve_step``."""
    sent = state.sent
    if now < state.end:
        # Кто взял 3 дня, подсказки уже видел — второй раз не шлём.
        if state.bonus_taken or HINT2 in sent:
            return None
        age = now - state.start
        if age < timedelta(hours=24):
            return HINT1 if HINT1 not in sent and age >= timedelta(hours=1) else None
        rested = now - sent.get(HINT1, state.start) >= timedelta(hours=12)
        return HINT2 if rested and state.end - now > timedelta(hours=6) else None

    since_end = now - state.end
    if END not in sent and (BONUS not in sent or state.bonus_taken):
        # Сутки запаса: конец ночью и временно недоступная панель. Дольше не ждём —
        # «пробный период закончился» через неделю никому не нужно.
        return FINISH if since_end < timedelta(hours=24) else None
    if END in sent and state.tried and DISCOUNT not in sent:
        if timedelta(days=2) <= since_end < timedelta(days=6):
            return DISCOUNT
    if WHY not in sent and timedelta(days=7) <= since_end < timedelta(days=9):
        return WHY
    return None


def resolve_step(slot: str, state: TrialState, usage: TrialUsage) -> str | None:
    if slot in (HINT1, HINT2):
        return None if usage.connected else slot
    if slot == FINISH:
        return BONUS if usage.used_mb < TRIED_MB and not state.bonus_offered else END
    return slot


def is_short_trial(subscription: Subscription | None) -> bool:
    return bool(
        subscription is not None
        and subscription.is_trial
        and subscription.end_date - subscription.start_date <= MAX_TRIAL_LENGTH
    )


def takes_over_expiry_notice(subscription: Subscription | None) -> bool:
    """Триалу вместо общего «Подписка истекла» пишет эта цепочка."""
    return bool(settings.TRIAL_FOLLOWUP_ENABLED and is_short_trial(subscription))


def _day_and_time(moment: datetime, language: str | None) -> dict[str, str]:
    local = to_local_datetime(moment)
    is_russian = (language or 'ru') == 'ru'
    day = f'{local.day} {MONTHS_RU[local.month - 1]}' if is_russian else local.strftime('%d.%m')
    return {'day': day, 'time': local.strftime('%H:%M')}


async def _load_events(db: AsyncSession, user_id: int) -> list[SubscriptionEvent]:
    result = await db.execute(
        select(SubscriptionEvent).where(
            SubscriptionEvent.user_id == user_id,
            or_(
                SubscriptionEvent.event_type.startswith(EVENT_PREFIX, autoescape=True),
                SubscriptionEvent.event_type.in_((BONUS_OFFERED, BONUS_ACTIVATED)),
            ),
        )
    )
    return list(result.scalars().all())


def build_state(subscription: Subscription, events: list[SubscriptionEvent]) -> TrialState:
    """Сообщения считаются за текущий триал, 3 дня — за всю жизнь аккаунта."""
    types = {event.event_type for event in events}
    current = [
        event
        for event in events
        if event.event_type.startswith(EVENT_PREFIX) and event.occurred_at >= subscription.start_date
    ]
    return TrialState(
        start=subscription.start_date,
        end=subscription.end_date,
        sent={event.event_type.removeprefix(EVENT_PREFIX): event.occurred_at for event in current},
        bonus_offered=BONUS_OFFERED in types,
        bonus_taken=BONUS_ACTIVATED in types,
        tried=any(event.event_type == EVENT_PREFIX + END and (event.extra or {}).get('tried') for event in current),
    )


def _may_receive(user: User, subscription: Subscription | None) -> bool:
    return bool(
        is_short_trial(subscription)
        and subscription.status != SubscriptionStatus.DISABLED.value
        and user.status == UserStatus.ACTIVE.value
        and not user.has_had_paid_subscription
        and not user.restriction_subscription
        and not any(not other.is_trial for other in user.subscriptions)
    )


async def grant_trial_bonus(db: AsyncSession, user_id: int) -> tuple[str, Subscription | None]:
    """Дать 3 дня. Один раз на человека, только тем, кому их предложили."""
    # Строка пользователя заперта до коммита: второе нажатие ждёт и видит отметку первого.
    user = await lock_user_for_pricing(db, user_id)
    types = {event.event_type for event in await _load_events(db, user_id)}
    if BONUS_ACTIVATED in types:
        return GRANT_USED, None

    subscription = max((sub for sub in user.subscriptions if sub.is_trial), key=lambda sub: sub.id, default=None)
    if BONUS_OFFERED not in types or not _may_receive(user, subscription):
        return GRANT_UNAVAILABLE, None

    await create_subscription_event(
        db,
        user_id=user.id,
        event_type=BONUS_ACTIVATED,
        subscription_id=subscription.id,
        message=f'Ещё {BONUS_DAYS} дня пробного периода',
        commit=False,
    )
    subscription.traffic_used_gb = 0.0
    # Отсчёт заново: у пришедшего через полгода триал иначе «длился» бы полгода.
    subscription.start_date = datetime.now(UTC)
    await extend_subscription(db, subscription, BONUS_DAYS)  # коммитит вместе с отметкой

    synced = await SubscriptionService().update_remnawave_user(
        db, subscription, reset_traffic=True, reset_reason='3 дня пробного периода'
    )
    if synced is None:
        from app.services.remnawave_retry_queue import remnawave_retry_queue

        remnawave_retry_queue.enqueue(
            subscription_id=subscription.id, user_id=user.id, action='update', reset_traffic=True
        )
    logger.info('Триал: включены дополнительные дни', user_id=user.id, subscription_id=subscription.id)
    return GRANT_OK, subscription


def support_button(texts) -> InlineKeyboardButton:
    return build_miniapp_or_callback_button(
        text=texts.t('MENU_SUPPORT', '🛠️ Техподдержка'), callback_data='menu_support'
    )


def connect_button(texts) -> InlineKeyboardButton:
    return build_miniapp_or_callback_button(
        text=texts.t('CONNECT_BUTTON', '🔗 Подключиться'), callback_data='subscription_connect'
    )


async def _discount_prices(db: AsyncSession, user: User, texts) -> str:
    """Строка «месяц на одно устройство — …» по действующим ценам. Нет таких тарифов — нет строки."""
    group = user.get_primary_promo_group()
    monthly: dict[int, int] = {}
    for tariff in await get_tariffs_for_user(db, group.id if group else None):
        price = tariff.get_price_for_period(30)
        if price and tariff.device_limit in (1, 3):
            monthly[tariff.device_limit] = min(price, monthly.get(tariff.device_limit, price))
    if set(monthly) != {1, 3}:
        return ''
    return texts.t('TRIAL_FOLLOWUP_DISCOUNT_PRICES', '').format(
        one=monthly[1] * (100 - DISCOUNT_PERCENT) // 10000,
        one_old=monthly[1] // 100,
        three=monthly[3] * (100 - DISCOUNT_PERCENT) // 10000,
        three_old=monthly[3] // 100,
    )


async def build_message(
    db: AsyncSession,
    step: str,
    user: User,
    subscription: Subscription,
    *,
    offer_id: int | None = None,
    now: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    texts = get_texts(user.language)
    now = now or datetime.now(UTC)
    if step == HINT1:
        text = texts.t('TRIAL_FOLLOWUP_HINT1', '')
        rows = [[connect_button(texts)], [support_button(texts)]]
    elif step == HINT2:
        text = texts.t('TRIAL_FOLLOWUP_HINT2', '').format(**_day_and_time(subscription.end_date, user.language))
        guide = build_miniapp_or_callback_button(
            text=texts.t('TRIAL_FOLLOWUP_BTN_GUIDE', ''), callback_data='menu_info'
        )
        rows = [[support_button(texts)], [guide]]
    elif step == BONUS:
        text = texts.t('TRIAL_FOLLOWUP_BONUS', '')
        rows = [[bonus_button(texts)], [support_button(texts)]]
    elif step == END:
        text = texts.t('TRIAL_FOLLOWUP_END', '')
        rows = [[build_subscription_extend_button(texts.t('TRIAL_FOLLOWUP_BTN_TARIFF', ''), subscription.id)]]
    elif step == DISCOUNT:
        text = texts.t('TRIAL_FOLLOWUP_DISCOUNT', '').format(
            percent=DISCOUNT_PERCENT,
            prices=await _discount_prices(db, user, texts),
            **_day_and_time(now + timedelta(hours=DISCOUNT_HOURS), user.language),
        )
        claim = InlineKeyboardButton(
            text=texts.t('ADMIN_MONITORING_UI_BUILD_NOTIFICATION_PREVIEW_MESSAGE_019', '🎁 Получить скидку'),
            callback_data=f'claim_discount_{offer_id}',
        )
        rows = [[claim]]
    elif step == WHY:
        text = texts.t('TRIAL_FOLLOWUP_WHY', '')
        rows = [
            [
                InlineKeyboardButton(
                    text=texts.t(f'TRIAL_FOLLOWUP_WHY_{reason.upper()}', ''),
                    callback_data=f'{WHY_CALLBACK_PREFIX}{reason}',
                )
            ]
            for reason in WHY_REASONS
        ]
    else:
        raise ValueError(f'Неизвестный шаг цепочки триала: {step}')
    return text.strip(), InlineKeyboardMarkup(inline_keyboard=rows)


def bonus_button(texts) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=texts.t('TRIAL_FOLLOWUP_BTN_BONUS', ''), callback_data=BONUS_CALLBACK, style='success'
    )


def bonus_ok_text(user: User, subscription: Subscription) -> str:
    template = get_texts(user.language).t('TRIAL_FOLLOWUP_BONUS_OK', '')
    return template.format(**_day_and_time(subscription.end_date, user.language))


def bonus_email_text(user: User, subscription: Subscription) -> str:
    template = get_texts(user.language).t('TRIAL_FOLLOWUP_BONUS_EMAIL', '')
    return template.format(**_day_and_time(subscription.end_date, user.language))


async def send_followup_email(user: User, text: str) -> bool:
    """То же сообщение письмом: у аккаунтов без Telegram кнопок бота нет, ведём в кабинет."""
    from app.cabinet.services.email_service import email_service
    from app.cabinet.services.email_templates import EmailNotificationTemplates
    from app.cabinet.services.email_unsubscribe import build_unsubscribe_url

    if not email_service.is_configured():
        return False
    title, _, body = text.partition('\n')
    language = user.language or 'ru'
    unsubscribe_url = build_unsubscribe_url(user.id, user.email)
    templates = EmailNotificationTemplates()
    content = f'<h2>{title}</h2><p>{body.strip().replace(chr(10), "<br>")}</p>{templates._get_cabinet_button(language)}'
    return bool(
        await asyncio.to_thread(
            email_service.send_email,
            to_email=user.email,
            subject=html.unescape(re.sub(r'<[^>]+>', '', title)).strip(),
            body_html=templates._get_base_template(content, language, unsubscribe_url),
            unsubscribe_url=unsubscribe_url or None,
        )
    )


class TrialFollowupService:
    def __init__(self, send: SendMessage, session_factory=AsyncSessionLocal):
        self._send = send
        self._session_factory = session_factory

    async def run(self, now: datetime | None = None) -> dict[str, int]:
        """Один проход: каждому человеку — не больше одного сообщения.

        На каждого — своя сессия: данные читаются прямо перед решением (пока шёл
        проход, человек мог купить), а сбой на одном не портит остальных.
        """
        now = now or datetime.now(UTC)
        stats: dict[str, int] = {}
        if not settings.TRIAL_FOLLOWUP_ENABLED or not in_send_window(now):
            return stats
        if not NotificationSettingsService.are_notifications_globally_enabled():
            return stats

        async with self._session_factory() as db:
            candidates = await self._candidates(db, now)
        for subscription_id, user_id in candidates:
            try:
                async with self._session_factory() as db:
                    step = await self._process(db, subscription_id, user_id, now)
            except Exception as error:
                logger.error('Цепочка триала: ошибка', user_id=user_id, error=error)
                continue
            if step:
                stats[step] = stats.get(step, 0) + 1
        if stats:
            logger.info('Цепочка триала: отправлено', **stats)
        return stats

    async def _candidates(self, db: AsyncSession, now: datetime) -> list[tuple[int, int]]:
        result = await db.execute(
            select(Subscription.id, Subscription.user_id)
            .join(User, Subscription.user_id == User.id)
            .where(
                Subscription.is_trial.is_(True),
                Subscription.status != SubscriptionStatus.DISABLED.value,
                Subscription.end_date > now - timedelta(days=9),
                User.status == UserStatus.ACTIVE.value,
                User.has_had_paid_subscription.is_(False),
                or_(
                    User.telegram_id.is_not(None),
                    and_(User.email.is_not(None), User.email_verified.is_(True)),
                ),
            )
            .order_by(Subscription.id)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def _process(self, db: AsyncSession, subscription_id: int, user_id: int, now: datetime) -> str | None:
        user = await get_user_by_id(db, user_id)
        if user is None:
            return None
        subscription = next((sub for sub in user.subscriptions if sub.id == subscription_id), None)
        if not _may_receive(user, subscription):
            return None

        state = build_state(subscription, await _load_events(db, user.id))
        slot = due_slot(now, state)
        if slot is None or not self._allowed(user, slot):
            return None
        usage = None
        step: str | None = slot
        if slot in (HINT1, HINT2, FINISH):
            usage = await self._read_usage(user, subscription, now)
            if usage is None:
                return None  # панель не ответила — вернёмся в следующем цикле
            step = resolve_step(slot, state, usage)
        if step is None:
            return None
        return await self._deliver(db, step, user, subscription, usage, now)

    @staticmethod
    def _allowed(user: User, slot: str) -> bool:
        if slot in (DISCOUNT, WHY) and not is_promo_offers_enabled(user):
            return False
        if slot == DISCOUNT and get_user_active_promo_discount_percent(user) > 0:
            return False
        if slot == WHY and not user.telegram_id:
            return False  # ответ — кнопкой бота, в письме её нет
        return slot != FINISH or is_subscription_expiry_enabled(user)

    async def _read_usage(self, user: User, subscription: Subscription, now: datetime) -> TrialUsage | None:
        from app.services.traffic_monitoring_service import TrafficMonitoringServiceV2

        panel_id = user.remnawave_id or subscription.remnawave_id
        if not panel_id:
            return None
        try:
            async with SubscriptionService().get_api_client() as api:
                panel_user = await api.get_user_by_id(panel_id)
                if panel_user is None:
                    return None
                if panel_user.first_connected_at is None:
                    return TrialUsage(connected=False, used_mb=0.0)
                # Счётчик аккаунта не годится: обычные ноды идут с множителем 0.
                stats = await api.get_bandwidth_stats_user(
                    panel_id,
                    subscription.start_date.strftime('%Y-%m-%d'),
                    (now + timedelta(days=1)).strftime('%Y-%m-%d'),
                )
        except Exception as error:
            logger.warning('Цепочка триала: панель не ответила', user_id=user.id, error=error)
            return None
        used = TrafficMonitoringServiceV2._sum_bandwidth_stats_bytes(stats)
        return TrialUsage(connected=True, used_mb=used / 1024**2)

    async def _deliver(
        self,
        db: AsyncSession,
        step: str,
        user: User,
        subscription: Subscription,
        usage: TrialUsage | None,
        now: datetime,
    ) -> str | None:
        offer_id = None
        if step == DISCOUNT:
            offer = await upsert_discount_offer(
                db,
                user_id=user.id,
                subscription_id=subscription.id,
                notification_type=DISCOUNT_OFFER_TYPE,
                discount_percent=DISCOUNT_PERCENT,
                bonus_amount_kopeks=0,
                valid_hours=DISCOUNT_HOURS,
                extra_data={'active_discount_hours': DISCOUNT_HOURS},
            )
            offer_id = offer.id
        text, keyboard = await build_message(db, step, user, subscription, offer_id=offer_id, now=now)

        # Отметка до отправки: два одинаковых сообщения хуже, чем одно потерянное.
        if step == BONUS:
            await create_subscription_event(
                db, user_id=user.id, event_type=BONUS_OFFERED, subscription_id=subscription.id, commit=False
            )
        event = await create_subscription_event(
            db,
            user_id=user.id,
            event_type=EVENT_PREFIX + step,
            subscription_id=subscription.id,
            occurred_at=now,
            extra={'tried': usage.used_mb >= TRIED_MB, 'used_mb': round(usage.used_mb)} if usage else None,
        )

        try:
            if user.telegram_id:
                await self._send(user, text, keyboard)
            else:
                if step == BONUS:
                    # В письме нет кнопки бота, поэтому дни начинаются вместе с письмом.
                    code, extended = await grant_trial_bonus(db, user.id)
                    if code != GRANT_OK:
                        return None
                    text = bonus_email_text(user, extended)
                if not await send_followup_email(user, text):
                    return None
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            logger.info('Цепочка триала: не доставлено', user_id=user.id, step=step, error=error)
            return None
        except Exception:
            await db.delete(event)  # сеть моргнула — повторим в следующем цикле
            await db.commit()
            raise
        return step
