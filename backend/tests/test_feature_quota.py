"""Квоты фич: проверка лимита, учёт расхода, отказ по потолку.

Тесты пишут в `usage_event` и `feature_quota` — общие для всего набора
таблицы. Поэтому каждый тест чистит ТОЛЬКО свои таблицы
(autouse-фикстура): общий `_truncate_all()` в conftest не работает
(в списке таблиц значится `equipment_item`, которого `create_all()` не
создаёт), и оставленные строки ломают чужие тесты при полном прогоне.
"""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.models import db
from shared.models.feature_quota import FeatureQuota, UsageEvent
from shared.models.user import User
from shared.services import quota_service
from shared.services.quota_service import FEATURE_AI_ADVISOR

# Префикс тестовых пользователей: по нему же они и удаляются.
_USER_PREFIX = 'quota-test-'


@pytest.fixture(autouse=True)
def _cleanup(app):
    """Убирает за собой ТОЛЬКО свои таблицы и своих пользователей.

    Общий `_truncate_all()` из conftest непригоден: в списке его таблиц
    значится `equipment_item`, которого `create_all()` не создаёт, —
    TRUNCATE падает и откатывается, поэтому `app_user` между тестами
    НЕ очищается. С фиксированным username второй тест в файле падал бы
    на нарушении уникальности (а в полном прогоне — тем более).

    Порядок важен: сначала таблицы с FK на app_user, потом сам
    app_user.
    """
    with app.app_context():
        yield
        db.session.rollback()
        UsageEvent.query.delete(synchronize_session=False)
        FeatureQuota.query.delete(synchronize_session=False)
        # Пользователи — свои, с префиксом: чужих (admin, testuser) не трогаем.
        User.query.filter(User.username.like(f'{_USER_PREFIX}%')).delete(
            synchronize_session=False)
        db.session.commit()


def _make_user(role='user'):
    """Создаёт пользователя с уникальным именем.

    `password_hash` — NOT NULL: без него INSERT падает. Роль передаётся
    строкой ('user'), а не role_id: модель сама разворачивает имя роли
    в id (как в conftest).
    """
    user = User(
        username=f'{_USER_PREFIX}{uuid.uuid4().hex[:12]}',
        password_hash=bcrypt.hashpw(b'testpass', bcrypt.gensalt()).decode('utf-8'),
        role=role,
    )
    db.session.add(user)
    db.session.commit()
    return user


# ── Проверка лимита ─────────────────────────────────────────────────────

def test_no_quota_row_uses_configured_default(app):
    """Без строки в БД действует дефолт из конфигурации.

    `AI_ADVISOR_QUOTA_LIMIT` в .env обещает «2 запроса в сутки по
    умолчанию». Если бы дефолт не применялся, переменная была бы
    мёртвой, а админ в UI видел бы пустое поле и думал, что лимита
    нет вовсе.
    """
    from shared.config import Config

    with app.app_context():
        user = _make_user()
        assert Config.AI_ADVISOR_QUOTA_LIMIT >= 1, (
            'дефолтный лимит должен быть положительным'
        )

        allowed = 0
        denied = False
        for _ in range(Config.AI_ADVISOR_QUOTA_LIMIT + 1):
            decision = quota_service.check_and_consume(
                FEATURE_AI_ADVISOR, user_id=user.id)
            if decision.allowed:
                allowed += 1
            else:
                denied = True

        assert allowed == Config.AI_ADVISOR_QUOTA_LIMIT
        assert denied, 'дефолтный лимит должен срабатывать'


def test_explicit_null_limit_means_unlimited(app):
    """Явное null в БД = «без ограничений», даже если есть дефолт.

    Админ снял лимит осознанно — это должно уважаться.
    """
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=None,
                                user_id=user.id)

        for _ in range(10):
            decision = quota_service.check_and_consume(
                FEATURE_AI_ADVISOR, user_id=user.id)
            assert decision.allowed, 'явный null = без ограничений'


def test_db_quota_overrides_configured_default(app):
    """Настройка в БД важнее дефолта из конфигурации."""
    from shared.config import Config

    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                user_id=user.id)

        assert quota_service.check_and_consume(
            FEATURE_AI_ADVISOR, user_id=user.id).allowed
        assert not quota_service.check_and_consume(
            FEATURE_AI_ADVISOR, user_id=user.id).allowed


def test_limit_blocks_after_exhausted(app):
    """Лимит 2: третий запрос отклоняется."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                user_id=user.id)

        first = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)
        second = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)
        third = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)

        assert first.allowed
        assert second.allowed
        assert not third.allowed
        assert third.reason == 'quota_exceeded'
        assert third.limit == 2


def test_zero_limit_closes_feature_for_user(app):
    """Лимит 0 — фича закрыта полностью."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=0,
                                user_id=user.id)

        decision = quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                                   user_id=user.id)
        assert not decision.allowed
        assert decision.reason == 'quota_exceeded'


def test_disabled_feature_is_refused_without_consuming(app):
    """Выключенная админом фича не расходует квоту.

    Иначе после включения пользователь обнаружил бы, что лимит уже
    потрачен, хотя фича не работала.
    """
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                user_id=user.id, is_enabled=False)

        decision = quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                                   user_id=user.id)
        assert not decision.allowed
        assert decision.reason == 'feature_disabled'
        assert UsageEvent.query.count() == 0


def test_personal_limit_overrides_default(app):
    """Персональный лимит перекрывает дефолт фичи."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                user_id=None)
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=5,
                                user_id=user.id)

        for _ in range(5):
            decision = quota_service.check_and_consume(
                FEATURE_AI_ADVISOR, user_id=user.id)
            assert decision.allowed

        # У другого пользователя действует дефолт (1).
        other = _make_user()
        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=other.id)
        denied = quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                                 user_id=other.id)
        assert not denied.allowed


def test_limit_is_per_user(app):
    """Лимит одного пользователя не влияет на другого."""
    with app.app_context():
        first = _make_user()
        second = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                user_id=None)

        assert quota_service.check_and_consume(
            FEATURE_AI_ADVISOR, user_id=first.id).allowed
        assert not quota_service.check_and_consume(
            FEATURE_AI_ADVISOR, user_id=first.id).allowed
        assert quota_service.check_and_consume(
            FEATURE_AI_ADVISOR, user_id=second.id).allowed


# ── Окно ───────────────────────────────────────────────────────────────

def test_usage_outside_window_does_not_count(app):
    """Попытка старше окна не расходует лимит."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                window_seconds=3600, user_id=user.id)

        # Две «старые» попытки — вне часового окна.
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        for _ in range(2):
            event = UsageEvent(feature=FEATURE_AI_ADVISOR, user_id=user.id,
                               outcome='allowed', action='skill_run')
            event.created_at = old_time
            db.session.add(event)
        db.session.commit()

        decision = quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                                   user_id=user.id)
        assert decision.allowed, 'старые попытки не должны считаться'


def test_denied_attempts_do_not_extend_the_window(app):
    """Отказ по лимиту не «подпирает» окно.

    Если бы отказы засчитывались, пользователь, которого блокируют,
    мог бы долбить бесконечно и продлить блокировку сам себе.
    """
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                window_seconds=3600, user_id=user.id)

        assert quota_service.check_and_consume(
            FEATURE_AI_ADVISOR, user_id=user.id).allowed
        for _ in range(5):
            assert not quota_service.check_and_consume(
                FEATURE_AI_ADVISOR, user_id=user.id).allowed

        # Реальных использований — ровно одно.
        allowed = UsageEvent.query.filter_by(outcome='allowed').count()
        denied = UsageEvent.query.filter_by(outcome='denied').count()
        assert allowed == 1
        assert denied == 5


# ── Журнал ─────────────────────────────────────────────────────────────

def test_denied_attempt_is_recorded(app):
    """Отказ тоже попадает в журнал — админ должен видеть попытки сверх
    лимита, иначе «расход» выглядит меньше реального."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=0,
                                user_id=user.id)
        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)

        events = UsageEvent.query.filter_by(outcome='denied').all()
        assert len(events) == 1
        assert events[0].user_id == user.id


def test_record_outcome_appends_error(app):
    """Итог операции дописывается отдельной записью."""
    with app.app_context():
        user = _make_user()
        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)
        quota_service.record_outcome(FEATURE_AI_ADVISOR, user_id=user.id,
                                     action='skill_run', outcome='error',
                                     meta={'reason': 'llm_down'})

        outcomes = [e.outcome for e in
                    UsageEvent.query.order_by(UsageEvent.id).all()]
        assert outcomes == ['allowed', 'error']


def test_usage_summary_groups_by_user_and_day(app):
    """Сводка: по пользователям и по дням."""
    with app.app_context():
        first = _make_user()
        second = _make_user()
        for user, count in ((first, 2), (second, 1)):
            for _ in range(count):
                quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                               user_id=user.id)

        summary = quota_service.usage_summary(feature=FEATURE_AI_ADVISOR,
                                              days=7)
        assert summary['totals']['allowed'] == 3
        assert len(summary['by_user']) == 2
        assert len(summary['by_day']) == 1


def test_anonymous_does_not_consume_authorized_quota(app):
    """Анонимный вызов не расходует квоту авторизованного."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                user_id=None)

        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=None)
        # Авторизованный всё ещё может использовать свой лимит.
        decision = quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                                   user_id=user.id)
        assert decision.allowed


# ── Состояние для UI ───────────────────────────────────────────────────

def test_quota_state_reports_remaining(app):
    """Состояние показывает остаток — по нему UI рисует счётчик."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=5,
                                user_id=user.id)
        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)

        state = quota_service.get_quota_state(FEATURE_AI_ADVISOR, user.id)
        assert state['limit'] == 5
        assert state['used'] == 1
        assert state['remaining'] == 4


def test_get_quota_state_does_not_consume(app):
    """Чтение состояния не расходует квоту."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                user_id=user.id)

        quota_service.get_quota_state(FEATURE_AI_ADVISOR, user.id)
        quota_service.get_quota_state(FEATURE_AI_ADVISOR, user.id)

        assert UsageEvent.query.count() == 0


def test_resets_at_carries_utc_offset(app):
    """`resets_at` должен быть aware-датой в UTC.

    created_at в Postgres — naive (UTC без зоны). Если вернуть его как
    есть, в JSON уедет timestamp без признака зоны, и фронтенд
    прочитает его как локальное время — «сброс в 03:00» вместо
    «через 20 часов».
    """
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                window_seconds=3600, user_id=user.id)
        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user.id)

        state = quota_service.get_quota_state(FEATURE_AI_ADVISOR, user.id)
        resets_at = state['resets_at']
        assert resets_at is not None
        assert resets_at.tzinfo is not None, 'resets_at должен быть aware'
        assert resets_at.utcoffset().total_seconds() == 0


# ── Настройка лимитов ──────────────────────────────────────────────────

def test_set_quota_creates_then_updates(app):
    """Повторная установка обновляет существующую строку, а не плодит
    новые: два одинаковых лимита сделали бы «какой действует»
    неоднозначным."""
    with app.app_context():
        user = _make_user()
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                user_id=user.id)
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=10,
                                user_id=user.id)

        quotas = FeatureQuota.query.filter_by(
            feature=FEATURE_AI_ADVISOR, user_id=user.id).all()
        assert len(quotas) == 1
        assert quotas[0].limit_value == 10


def test_delete_quota_removes_limit(app):
    """Удаление строки лимита возвращает фичу к дефолту конфигурации.

    Не к «без ограничений»: дефолт (`AI_ADVISOR_QUOTA_LIMIT`) действует,
    пока нет явной настройки. Явное «без ограничений» — это
    limit_value = null, и оно остаётся после удаления строки, только
    если админ поставил его осознанно.
    """
    from shared.config import Config

    with app.app_context():
        user = _make_user()
        quota = quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                        user_id=user.id)
        assert quota_service.delete_quota(quota.id) is True

        allowed = 0
        for _ in range(Config.AI_ADVISOR_QUOTA_LIMIT + 1):
            decision = quota_service.check_and_consume(
                FEATURE_AI_ADVISOR, user_id=user.id)
            if decision.allowed:
                allowed += 1

        assert allowed == Config.AI_ADVISOR_QUOTA_LIMIT, (
            'после удаления строки действует дефолт конфигурации'
        )
