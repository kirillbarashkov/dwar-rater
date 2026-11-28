"""Ограничение числа одновременных сессий.

Раньше логин удалял ВСЕ сессии пользователя — одновременная сессия могла
быть только одна. Теперь действует лимит MAX_SESSIONS_PER_USER, при
превышении вытесняется самая старая активная сессия.

Проверяем:
  * просроченные сессии не занимают место в лимите;
  * при превышении вытесняется самая старая, а не случайная;
  * лимит 0 = «без ограничения»;
  * вытеснение фиксируется в audit log.
"""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.models import db
from shared.models.user import User
from shared.rbac.models import AuditLog, SessionToken
from shared.services import session_quota

_USER_PREFIX = 'session-test-'


@pytest.fixture(autouse=True)
def _cleanup(app):
    """Убирает за собой свои сессии, аудит и пользователей."""
    with app.app_context():
        yield
        db.session.rollback()
        SessionToken.query.filter(
            SessionToken.user_id.in_(
                User.query.filter(
                    User.username.like(f'{_USER_PREFIX}%')).with_entities(User.id)
            )
        ).delete(synchronize_session=False)
        AuditLog.query.filter(AuditLog.action == 'sessions_evicted').delete(
            synchronize_session=False)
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


def _make_session(user_id, hours=8, age_minutes=0):
    """Создаёт сессию. `age_minutes` — насколько «старая» она создана."""
    created = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    session = SessionToken(
        user_id=user_id,
        token_hash=SessionToken.hash_token(uuid.uuid4().hex),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=hours),
    )
    session.created_at = created
    db.session.add(session)
    db.session.commit()
    return session


# ── Подсчёт ────────────────────────────────────────────────────────────

def test_active_sessions_counted(app):
    with app.app_context():
        user = _make_user()
        _make_session(user.id)
        _make_session(user.id)

        assert session_quota.count_active_sessions(user.id) == 2


def test_expired_sessions_do_not_count(app):
    """Просроченные сессии лежат в БД, но в лимит не идут — иначе
    «лимит» завис бы от накопления истории."""
    with app.app_context():
        user = _make_user()
        expired = SessionToken(
            user_id=user.id,
            token_hash=SessionToken.hash_token(uuid.uuid4().hex),
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db.session.add(expired)
        db.session.commit()

        assert session_quota.count_active_sessions(user.id) == 0


# ── Вытеснение ─────────────────────────────────────────────────────────

def test_oldest_session_is_evicted(app):
    """Вытесняется самая старая — активная сессия пользователя не должна
    слетать из-за входа с другого устройства."""
    with app.app_context():
        user = _make_user()
        oldest = _make_session(user.id, age_minutes=60)
        newer = _make_session(user.id, age_minutes=1)

        evicted = session_quota.enforce_session_limit(user.id, max_sessions=1)

        assert evicted == [oldest.id]
        remaining = SessionToken.query.filter_by(user_id=user.id).all()
        assert [s.id for s in remaining] == [newer.id]


def test_limit_not_exceeded_leaves_sessions_alone(app):
    with app.app_context():
        user = _make_user()
        _make_session(user.id)

        assert session_quota.enforce_session_limit(user.id, max_sessions=2) == []
        assert SessionToken.query.filter_by(user_id=user.id).count() == 1


def test_zero_limit_means_unlimited(app):
    """0 — способ снять ограничение, а не «запретить вход»."""
    with app.app_context():
        user = _make_user()
        for _ in range(3):
            _make_session(user.id)

        assert session_quota.enforce_session_limit(user.id, max_sessions=0) == []
        assert SessionToken.query.filter_by(user_id=user.id).count() == 3


def test_expired_sessions_do_not_trigger_eviction(app):
    """Просроченные не вытесняются — иначе лимит вытеснял бы пустоту."""
    with app.app_context():
        user = _make_user()
        expired = SessionToken(
            user_id=user.id,
            token_hash=SessionToken.hash_token(uuid.uuid4().hex),
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db.session.add(expired)
        db.session.commit()

        evicted = session_quota.enforce_session_limit(user.id, max_sessions=1)

        assert evicted == []
        assert SessionToken.query.filter_by(user_id=user.id).count() == 1


def test_eviction_is_audited(app):
    """Вытеснение сессии — действие администратора, оно должно быть
    в журнале, а не происходить молча."""
    from features.auth.routes import _create_session

    with app.app_context():
        user = _make_user()
        _make_session(user.id, age_minutes=60)

        session, _token = _create_session(user)
        db.session.commit()

        entries = AuditLog.query.filter_by(
            action='sessions_evicted', user_id=user.id).all()
        assert entries, 'вытеснение должно попасть в audit log'


# ── Состояние ──────────────────────────────────────────────────────────

def test_session_state_reports_limit(app):
    with app.app_context():
        user = _make_user()
        _make_session(user.id)

        state = session_quota.session_state(user.id, max_sessions=2)
        assert state['active_count'] == 1
        assert state['max_sessions'] == 2
        assert not state['limit_reached']


def test_session_state_flags_limit_reached(app):
    with app.app_context():
        user = _make_user()
        _make_session(user.id)

        state = session_quota.session_state(user.id, max_sessions=1)
        assert state['limit_reached']
