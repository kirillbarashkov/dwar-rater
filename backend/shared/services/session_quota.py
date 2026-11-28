"""Ограничение числа одновременных сессий пользователя.

## Зачем

Раньше логин удалял ВСЕ сессии пользователя (`_create_session` в
`features/auth/routes.py`): одновременная сессия могла быть только одна,
вход с другого устройства выбивал первый. Это не «регулирование», а
побочный эффект — и для пользователя неудобно (телефон + компьютер).

Теперь лимит настраивается: `MAX_SESSIONS_PER_USER` (по умолчанию 1 —
поведение не меняется), а при превышении самая старая активная сессия
вытесняется.

## Что считается сессией

Только **непросроченные** сессии. Просроченные записи остаются в БД
(их чистит отдельный механизм), но в лимит не идут — иначе «лимит»
завис бы от накопления исторических записей, и пользователь не смог
бы войти после нескольких недель использования.

## Вытеснение vs отказ

При превышении лимита новая сессия **вытесняет самую старую**, а не
отказывает во входе. Отказ был бы хуже: пользователь не смог бы войти
ни с одного устройства, пока старая сессия жива, а завершить её
из другого места он не может. Админ при этом увидит факт вытеснения
в audit log.
"""

import logging
from datetime import datetime, timezone

from shared.models import db
from shared.rbac.models import SessionToken

logger = logging.getLogger(__name__)


def _as_utc(value):
    """Приводит datetime к aware-виду в UTC.

    Postgres отдаёт `created_at`/`expires_at` naive (без tzinfo), а
    datetime.now(timezone.utc) — aware. Сравнение и сортировка таких
    значений между собой падают с TypeError. Здесь все даты
    приводятся к одному виду.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def active_sessions(user_id):
    """Список действующих (непросроченных) сессий пользователя.

    Сортировка по времени создания: самая старая — первая, её и
    вытесняем.
    """
    now = datetime.now(timezone.utc)
    sessions = SessionToken.query.filter_by(user_id=user_id).all()
    alive = []
    for session in sessions:
        expires = _as_utc(session.expires_at)
        if expires is None or now <= expires:
            alive.append(session)
    # created_at из Postgres — naive, поэтому приводим к aware: иначе
    # сортировка сравнивает naive и aware значения и падает.
    alive.sort(key=lambda s: _as_utc(s.created_at)
               or datetime.min.replace(tzinfo=timezone.utc))
    return alive


def count_active_sessions(user_id):
    """Сколько действующих сессий у пользователя."""
    return len(active_sessions(user_id))


def enforce_session_limit(user_id, max_sessions=None):
    """Вытесняет лишние сессии, если их больше лимита.

    Args:
        user_id: пользователь.
        max_sessions: лимит; None — взять из конфигурации.

    Returns:
        list — id вытесненных сессий (пустой список, если ничего не
        вытеснялось).
    """
    if max_sessions is None:
        from shared.config import Config
        max_sessions = Config.MAX_SESSIONS_PER_USER

    # Лимит <= 0 трактуем как «без ограничений»: это способ снять
    # ограничение одной настройкой, а не «запретить вход».
    if max_sessions is None or max_sessions <= 0:
        return []

    sessions = active_sessions(user_id)
    if len(sessions) <= max_sessions:
        return []

    # Вытесняем самые старые, оставляя max_sessions свежих.
    excess = len(sessions) - max_sessions
    evicted = []
    for session in sessions[:excess]:
        evicted.append(session.id)
        db.session.delete(session)

    if evicted:
        db.session.commit()
        logger.info('session_quota: у пользователя %s вытеснено %s сессий '
                    '(лимит %s)', user_id, len(evicted), max_sessions)
    return evicted


def session_state(user_id, max_sessions=None):
    """Состояние по сессиям — для показа в UI и админке.

    Не расходует ничего и ничего не меняет.
    """
    if max_sessions is None:
        from shared.config import Config
        max_sessions = Config.MAX_SESSIONS_PER_USER

    sessions = active_sessions(user_id)
    return {
        'user_id': user_id,
        'active_count': len(sessions),
        'max_sessions': max_sessions,
        'limit_reached': (max_sessions > 0
                          and len(sessions) >= max_sessions),
        'sessions': [s.to_dict() for s in sessions],
    }
