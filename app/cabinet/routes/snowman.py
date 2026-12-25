"""Промокод из снеговика на карточке кабинета."""

from datetime import date, datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import User
from app.services import snowman_promo_service

from ..dependencies import get_cabinet_db, get_current_cabinet_user


router = APIRouter(prefix='/snowman', tags=['Cabinet Snowman'])


class SnowmanPrizeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    discount_percent: int
    last_day: date


class SnowmanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    active: bool
    next_at: datetime | None
    prize: SnowmanPrizeResponse | None
    won: bool


@router.get('', response_model=SnowmanResponse)
async def get_snowman(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Можно ли получить промокод за снеговика и когда он соберётся."""
    return await snowman_promo_service.get_state(db, user)


@router.post('/smash', response_model=SnowmanResponse)
async def smash_snowman(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Снеговик разбит: разыграть промокод."""
    return await snowman_promo_service.smash(db, user)
