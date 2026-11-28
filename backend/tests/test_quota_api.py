"""Админ-эндпоинты квот: настройка лимитов, просмотр расхода, RBAC.

Проверяем:
  * админ видит лимиты и расход;
  * лимит создаётся, меняется и снимается;
  * админ может выдать персональный лимит пользователю;
  * обычный пользователь НЕ может менять лимиты (403);
  * аноним — 401;
  * изменения попадают в audit log.
"""

import os
import sys
import uuid

import bcrypt
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.models import db
from shared.models.feature_quota import FeatureQuota, UsageEvent
from shared.models.user import User
from shared.rbac.models import AuditLog
from shared.services.quota_service import FEATURE_AI_ADVISOR

_USER_PREFIX = 'quota-api-'


@pytest.fixture(autouse=True)
def _cleanup(app):
    with app.app_context():
        yield
        db.session.rollback()
        UsageEvent.query.delete(synchronize_session=False)
        FeatureQuota.query.delete(synchronize_session=False)
        AuditLog.query.filter(
            AuditLog.action.in_(['quota_updated', 'quota_deleted'])
        ).delete(synchronize_session=False)
        User.query.filter(User.username.like(f'{_USER_PREFIX}%')).delete(
            synchronize_session=False)
        db.session.commit()


def _make_user():
    user = User(
        username=f'{_USER_PREFIX}{uuid.uuid4().hex[:12]}',
        password_hash=bcrypt.hashpw(b'testpass', bcrypt.gensalt()).decode('utf-8'),
        role='user',
    )
    db.session.add(user)
    db.session.commit()
    return user


# ── Чтение ─────────────────────────────────────────────────────────────

def test_admin_lists_quotas(app, client, admin_headers):
    r = client.get('/api/admin/quotas', headers=admin_headers)
    assert r.status_code == 200

    data = r.get_json()
    assert 'quotas' in data
    assert any(f['name'] == FEATURE_AI_ADVISOR for f in data['features'])


def test_list_quotas_reports_effective_limit(app, client, admin_headers):
    """Ответ содержит ЭФФЕКТИВНЫЙ лимит — тот, что действует сейчас.

    Пока строки в БД нет, действует дефолт из конфигурации. Без
    этого поля интерфейс показывал бы пустое поле, и админ решил бы,
    что лимита нет вовсе.
    """
    from shared.config import Config

    r = client.get('/api/admin/quotas', headers=admin_headers)
    assert r.status_code == 200

    effective = r.get_json()['effective']
    entry = next(e for e in effective if e['feature'] == FEATURE_AI_ADVISOR)
    assert entry['limit_value'] == Config.AI_ADVISOR_QUOTA_LIMIT
    assert entry['source'] == 'config'
    assert entry['window_seconds'] == Config.AI_ADVISOR_QUOTA_WINDOW


def test_effective_limit_reflects_database_row(app, client, admin_headers):
    """Явная настройка в БД меняет эффективный лимит и его источник."""
    from shared.config import Config

    client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 7,
        'window_seconds': 3600,
    })

    r = client.get('/api/admin/quotas', headers=admin_headers)
    entry = next(e for e in r.get_json()['effective']
                 if e['feature'] == FEATURE_AI_ADVISOR)
    assert entry['limit_value'] == 7
    assert entry['window_seconds'] == 3600
    assert entry['source'] == 'database'
    assert Config.AI_ADVISOR_QUOTA_LIMIT != 7


def test_admin_sees_usage_summary(app, client, admin_headers):
    r = client.get('/api/admin/usage', headers=admin_headers)
    assert r.status_code == 200

    data = r.get_json()
    assert 'totals' in data
    assert 'by_user' in data
    assert 'by_day' in data


def test_admin_sees_usage_events(app, client, admin_headers):
    r = client.get('/api/admin/usage/events', headers=admin_headers)
    assert r.status_code == 200
    assert 'events' in r.get_json()


def test_usage_accepts_feature_filter(app, client, admin_headers):
    r = client.get(f'/api/admin/usage?feature={FEATURE_AI_ADVISOR}',
                   headers=admin_headers)
    assert r.status_code == 200
    assert r.get_json()['feature'] == FEATURE_AI_ADVISOR


# ── Изменение лимитов ──────────────────────────────────────────────────

def test_admin_creates_quota(app, client, admin_headers):
    r = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 2,
        'window_seconds': 86400,
        'description': '2 запроса в сутки',
    })
    assert r.status_code == 200

    quota = r.get_json()['quota']
    assert quota['limit_value'] == 2
    assert quota['is_default'] is True


def test_admin_sets_personal_quota(app, client, admin_headers):
    """Персональный лимит — для конкретного пользователя."""
    user = _make_user()
    r = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 10,
        'user_id': user.id,
    })
    assert r.status_code == 200

    quota = r.get_json()['quota']
    assert quota['user_id'] == user.id
    assert quota['is_default'] is False


def test_quota_update_is_audited(app, client, admin_headers):
    client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 3,
    })

    with app.app_context():
        entries = AuditLog.query.filter_by(action='quota_updated').all()
        assert entries, 'изменение лимита должно попасть в audit log'


def test_admin_deletes_quota(app, client, admin_headers):
    created = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 5,
    }).get_json()['quota']

    r = client.delete(f'/api/admin/quotas/{created["id"]}', headers=admin_headers)
    assert r.status_code == 200

    with app.app_context():
        assert FeatureQuota.query.get(created['id']) is None


# ── Валидация ──────────────────────────────────────────────────────────

def test_unknown_feature_is_rejected(app, client, admin_headers):
    r = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': 'nonexistent',
        'limit_value': 5,
    })
    assert r.status_code == 400


def test_missing_limit_value_is_rejected(app, client, admin_headers):
    r = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
    })
    assert r.status_code == 400


def test_negative_limit_is_rejected(app, client, admin_headers):
    r = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': -1,
    })
    assert r.status_code == 400


def test_unknown_user_is_rejected(app, client, admin_headers):
    r = client.put('/api/admin/quotas', headers=admin_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 5,
        'user_id': 999999,
    })
    assert r.status_code == 404


# ── RBAC ───────────────────────────────────────────────────────────────

def test_user_cannot_change_quota(app, client, user_headers):
    """Обычный пользователь не должен уметь выдавать себе лимиты."""
    r = client.put('/api/admin/quotas', headers=user_headers, json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 999,
    })
    assert r.status_code == 403


def test_user_cannot_view_usage(app, client, user_headers):
    r = client.get('/api/admin/usage', headers=user_headers)
    assert r.status_code == 403


def test_anonymous_is_rejected(app, client):
    r = client.get('/api/admin/quotas')
    assert r.status_code == 401


def test_anonymous_cannot_change_quota(app, client):
    r = client.put('/api/admin/quotas', json={
        'feature': FEATURE_AI_ADVISOR,
        'limit_value': 999,
    })
    assert r.status_code == 401


# ── Лимит сессий ───────────────────────────────────────────────────────

def test_admin_reads_session_quota(app, client, admin_headers):
    r = client.get('/api/admin/sessions/quota', headers=admin_headers)
    assert r.status_code == 200
    assert 'max_sessions' in r.get_json()


def test_admin_changes_session_quota(app, client, admin_headers):
    r = client.put('/api/admin/sessions/quota', headers=admin_headers,
                   json={'max_sessions': 3})
    assert r.status_code == 200
    assert r.get_json()['max_sessions'] == 3

    # Значение восстановлено, чтобы не влиять на другие тесты.
    from shared.config import Config
    Config.MAX_SESSIONS_PER_USER = 1


def test_user_cannot_change_session_quota(app, client, user_headers):
    r = client.put('/api/admin/sessions/quota', headers=user_headers,
                   json={'max_sessions': 5})
    assert r.status_code == 403


def test_negative_session_quota_is_rejected(app, client, admin_headers):
    r = client.put('/api/admin/sessions/quota', headers=admin_headers,
                   json={'max_sessions': -1})
    assert r.status_code == 400
