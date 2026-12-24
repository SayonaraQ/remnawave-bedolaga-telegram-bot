"""Кнопки сообщений триала (форк): «Включить 3 дня» и ответ, почему человек ушёл."""

import structlog
from aiogram import Dispatcher, F, types
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.crud.subscription_event import create_subscription_event
from app.database.models import User
from app.localization.texts import get_texts
from app.services.trial_followup_service import (
    BONUS_CALLBACK,
    GRANT_OK,
    GRANT_USED,
    WHY_ANSWER,
    WHY_CALLBACK_PREFIX,
    WHY_REASONS,
    bonus_ok_text,
    connect_button,
    grant_trial_bonus,
    support_button,
)


logger = structlog.get_logger(__name__)


async def _drop_keyboard(callback: types.CallbackQuery) -> None:
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception as error:  # старое или уже изменённое сообщение
        logger.debug('Кнопки сообщения триала не сняты', error=error)


async def activate_trial_bonus(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)
    code, subscription = await grant_trial_bonus(db, db_user.id)
    if code != GRANT_OK:
        key = 'TRIAL_FOLLOWUP_BONUS_USED' if code == GRANT_USED else 'TRIAL_FOLLOWUP_BONUS_UNAVAILABLE'
        await callback.answer(texts.t(key, ''), show_alert=True)
        return
    await callback.answer()
    await _drop_keyboard(callback)
    await callback.message.answer(
        bonus_ok_text(db_user, subscription),
        parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[connect_button(texts)], [support_button(texts)]]),
    )


async def answer_trial_why(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    reason = callback.data.removeprefix(WHY_CALLBACK_PREFIX)
    if reason not in WHY_REASONS:
        await callback.answer()
        return
    texts = get_texts(db_user.language)
    # button_click_logs чистится через 90 дней, а ответы нужны для сравнения по месяцам.
    await create_subscription_event(db, user_id=db_user.id, event_type=WHY_ANSWER, extra={'reason': reason})
    await callback.answer()
    await _drop_keyboard(callback)
    if reason in ('connect', 'quality'):
        await callback.message.answer(
            texts.t('TRIAL_FOLLOWUP_WHY_REPLY_HELP', ''),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[support_button(texts)]]),
        )
    else:
        await callback.message.answer(texts.t('TRIAL_FOLLOWUP_WHY_REPLY_THANKS', ''))


def register_trial_followup_handlers(dp: Dispatcher):
    dp.callback_query.register(activate_trial_bonus, F.data == BONUS_CALLBACK)
    dp.callback_query.register(answer_trial_why, F.data.startswith(WHY_CALLBACK_PREFIX))
