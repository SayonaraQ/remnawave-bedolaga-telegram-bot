"""Триалу общее «Подписка истекла» не уходит, пока включена его цепочка; платным — уходит."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services import monitoring_service, remnawave_webhook_service as webhook
from app.services.monitoring_service import MonitoringService
from app.services.notification_settings_service import NotificationSettingsService


CASES = [(True, True, 0), (True, False, 1), (False, True, 1)]


def _subscription(is_trial):
    return SimpleNamespace(
        id=7,
        user_id=42,
        is_trial=is_trial,
        status='active',
        start_date=datetime.now(UTC) - timedelta(days=3),
        end_date=datetime.now(UTC) - timedelta(minutes=1),
        tariff=None,
        grace_candidate_reason=None,
        grace_candidate_at=None,
    )


@pytest.mark.parametrize(('enabled', 'is_trial', 'notices'), CASES)
async def test_monitoring_expiry_notice(monkeypatch, enabled, is_trial, notices):
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', enabled)
    monkeypatch.setattr(
        NotificationSettingsService, 'are_notifications_globally_enabled', classmethod(lambda cls: True)
    )
    monkeypatch.setattr('app.utils.notification_prefs.is_subscription_expiry_enabled', lambda user: True)
    monkeypatch.setattr('app.database.crud.subscription.is_recently_updated_by_webhook', lambda sub: False)
    monkeypatch.setattr('app.database.crud.subscription.expire_subscription_if_still_due', AsyncMock(return_value=True))
    monkeypatch.setattr(monitoring_service, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(id=42)))
    service = MonitoringService.__new__(MonitoringService)
    service.bot = SimpleNamespace()
    service._panel_keeps_alive = AsyncMock(return_value=False)
    service._send_subscription_expired_notification = AsyncMock()

    await service._expire_if_due(SimpleNamespace(), _subscription(is_trial))

    assert service._send_subscription_expired_notification.await_count == notices


@pytest.mark.parametrize(('enabled', 'is_trial', 'notices'), CASES)
async def test_panel_event_expiry_notice(monkeypatch, enabled, is_trial, notices):
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', enabled)
    monkeypatch.setattr('app.database.crud.transaction.get_last_subscription_payment_at', AsyncMock(return_value=None))
    monkeypatch.setattr(webhook, 'read_panel_user', lambda data: SimpleNamespace(expire_at=datetime.now(UTC)))
    monkeypatch.setattr(webhook, 'sa_inspect', lambda sub: SimpleNamespace(dict={}))
    monkeypatch.setattr(webhook, 'expire_subscription', AsyncMock())
    candidate = AsyncMock()
    monkeypatch.setattr(webhook.grace_access_runtime, 'consider_candidate', candidate)
    service = webhook.RemnaWaveWebhookService.__new__(webhook.RemnaWaveWebhookService)
    service._stamp_webhook_update = lambda sub: None
    service._get_renew_keyboard = lambda user, sub_id: None
    service._notify_user = AsyncMock()

    await service._handle_user_expired(SimpleNamespace(), SimpleNamespace(id=42), _subscription(is_trial), {})

    assert service._notify_user.await_count == notices
    candidate.assert_awaited_once()


@pytest.mark.parametrize('enabled', [True, False])
async def test_cycle_step_runs_only_when_enabled_and_never_raises(monkeypatch, enabled):
    monkeypatch.setattr(settings, 'TRIAL_FOLLOWUP_ENABLED', enabled)
    run = AsyncMock(side_effect=RuntimeError('панель упала'))
    monkeypatch.setattr(monitoring_service.TrialFollowupService, 'run', run)
    service = MonitoringService.__new__(MonitoringService)
    service.bot = SimpleNamespace()
    await service._run_trial_followup()
    assert run.await_count == int(enabled)
