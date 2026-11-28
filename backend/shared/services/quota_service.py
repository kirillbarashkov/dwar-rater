"""Сервис квот: проверка лимита, учёт расхода, ограничение сессий.

## Зачем этот модуль

Советник зовёт внешний LLM, а квота провайдера общая на подписку.
Нужен собственный счётчик: сколько запросов разрешено фиче, кто
расходует, что видит админ.

## Порядок действий при попытке использования фичи

```python
decision = quota_service.check_and_consume(
    feature='ai_advisor', user_id=g.current_user.id, action='skill_run')
if not decision.allowed:
    return jsonify({'error': decision.message}), 429
```

`check_and_consume` делает всё в одной транзакции:
1. берёт advisory-lock на (feature, user_id) — иначе два параллельных
   запроса оба увидят «израсходовано 1 из 2» и оба пройдут;
2. считает попытки за окно;
3. пишет `UsageEvent` (в т.ч. при отказе — иначе админ не увидит
   попыток сверх лимита);
4. возвращает решение.

## Почему журнал пишется ДО вызова LLM

Квота ограничивает ПОПЫТКИ, а не успешные ответы. Иначе при
недоступном провайдере пользователь мог бы звать советника
бесконечно, не расходуя квоту: каждый вызов падал бы, каждый раз
«не расходуя» ничего.

## Что считается «попыткой»

Любой вызов фичи, дошедший до проверки квоты. Отказ по лимиту тоже
попадает в журнал (`outcome='denied'`) — иначе в админке не видно, что
пользователь упирается в потолок.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from shared.models import db
from shared.models.feature_quota import FeatureQuota, UsageEvent

logger = logging.getLogger(__name__)

# Фича AI-советника. Имя фичи используется как ключ в feature_quota и
# как фильтр в usage_event — переименование ломает накопленную статистику.
FEATURE_AI_ADVISOR = 'ai_advisor'

# Advisory-lock: pg_advisory_xact_lock берёт целое. Хеш пары
# (feature, user_id) сворачивается в int64. Соль — чтобы разные фичи
# не попали в один и тот же замок.
_LOCK_SALT = 0x7A11_0000


class QuotaDecision:
    """Результат проверки квоты.

    Не ORM-модель: это ответ на вопрос «можно ли», который возвращается
    в вызывающий код, а не хранится.
    """

    def __init__(self, allowed, limit=None, used=None, window_seconds=None,
                 resets_at=None, message='', reason=''):
        self.allowed = allowed
        self.limit = limit
        self.used = used
        self.window_seconds = window_seconds
        self.resets_at = resets_at
        self.message = message
        self.reason = reason

    def to_dict(self):
        return {
            'allowed': self.allowed,
            'limit': self.limit,
            'used': self.used,
            'remaining': (self.limit - self.used) if (
                self.limit is not None and self.used is not None) else None,
            'window_seconds': self.window_seconds,
            'resets_at': self.resets_at.isoformat() if self.resets_at else None,
            'message': self.message,
            'reason': self.reason,
        }

    def __bool__(self):
        return self.allowed


def _lock_key(feature, user_id):
    """int64-ключ advisory-lock для пары (фича, пользователь)."""
    import hashlib
    raw = f'{_LOCK_SALT}:{feature}:{user_id or 0}'.encode('utf-8')
    digest = hashlib.sha256(raw).digest()
    # signed=True: int64 со знаком. Без этого ключ с высоким битом
    # выдаёт OverflowError в psycopg.
    return int.from_bytes(digest[:8], byteorder='big', signed=True)


def _acquire_lock(feature, user_id):
    """Берёт advisory-lock на текущей транзакции.

    pg_advisory_xact_lock освобождается при COMMIT/ROLLBACK — явный
    unlock не нужен, и «забыть» его невозможно.

    Транзакция БД здесь нужна отдельная от сессии Flask: проверка
    квоты идёт через `db.session`, а блокировка должна удерживаться
    до конца транзакции с записью журнала.
    """
    db.session.execute(
        text('SELECT pg_advisory_xact_lock(:key)'),
        {'key': _lock_key(feature, user_id)},
    )


def _resolve_quota(feature, user_id):
    """Ищет ДЕЙСТВУЮЩИЙ лимит: сначала персональный, иначе дефолт фичи.

    Только для ЧТЕНИЯ. Для записи непригодна: персонального лимита
    может ещё не существовать, и тогда функция вернула бы дефолт
    фичи — а запись в неё переписала бы общий лимит вместо создания
    персонального (см. `set_quota`).
    """
    if user_id is not None:
        personal = FeatureQuota.query.filter_by(
            feature=feature, user_id=user_id).first()
        if personal:
            return personal
    return FeatureQuota.query.filter_by(
        feature=feature, user_id=None).first()


def _find_quota_exact(feature, user_id):
    """Ищет строку лимита ТОЧНО по (feature, user_id).

    В отличие от `_resolve_quota`, не подставляет дефолт фичи: нужен
    именно тот лимит, который настраивается. Без этого персональная
    настройка переписывала бы общий лимит фичи.
    """
    return FeatureQuota.query.filter_by(
        feature=feature, user_id=user_id).first()


def _count_used(feature, user_id, window_seconds, now):
    """Сколько РЕАЛЬНЫХ использований за последние window_seconds.

    Считаются только исходы 'allowed'. Отказ по лимиту ('denied') — это
    не использование: если бы он засчитывался, то каждый отказ удлинял
    бы окно и подпирал бесконечную блокировку (пользователь долбит —
    окно растёт — блокировка длится). Отказы видны отдельно в
    `usage_summary` и в админке.

    Для анонимного пользователя (user_id=None) считаются только события
    с user_id IS NULL — иначе аноним израсходовал бы квоту
    авторизованных.
    """
    since = now - timedelta(seconds=window_seconds)
    query = UsageEvent.query.filter(
        UsageEvent.feature == feature,
        UsageEvent.outcome == 'allowed',
        UsageEvent.created_at >= since,
    )
    if user_id is not None:
        query = query.filter(UsageEvent.user_id == user_id)
    else:
        query = query.filter(UsageEvent.user_id.is_(None))
    return query.count()


def _next_reset_at(feature, user_id, window_seconds, now):
    """Когда «истекут» лишние попытки — время самого старого из них.

    Скользящее окно: место освобождается не в полночь, а когда самая
    старая РЕАЛЬНАЯ попытка выйдет за окно. Отказы не учитываются
    (см. `_count_used`).
    """
    since = now - timedelta(seconds=window_seconds)
    query = UsageEvent.query.filter(
        UsageEvent.feature == feature,
        UsageEvent.outcome == 'allowed',
        UsageEvent.created_at >= since,
    )
    if user_id is not None:
        query = query.filter(UsageEvent.user_id == user_id)
    else:
        query = query.filter(UsageEvent.user_id.is_(None))

    oldest = query.order_by(UsageEvent.created_at.asc()).first()
    if not oldest or not oldest.created_at:
        return None
    # created_at из Postgres — naive (UTC без зоны). Возвращаем aware UTC:
    # иначе в JSON уехал бы timestamp без признака зоны, и фронтенд
    # прочитал бы его как локальное время.
    expires_at = oldest.created_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at + timedelta(seconds=window_seconds)


def _default_limit(feature):
    """Дефолтный лимит фичи из конфигурации.

    Зачем: `AI_ADVISOR_QUOTA_LIMIT` в .env обещает «2 запроса в сутки
    по умолчанию». Но если строки в `feature_quota` нет, квота бралась
    как None = «без ограничений» — переменная окружения была бы
    мёртвой, и админ, увидев в UI пустое поле, решил бы, что лимита
    нет вовсе.

    Явная настройка в БД всегда выигрывает: она задана админом
    осознанно, а дефолт — запасной вариант.

    Для фич без дефолта в конфигурации возвращается None (без
    ограничений).
    """
    from shared.config import Config

    if feature == FEATURE_AI_ADVISOR:
        return Config.AI_ADVISOR_QUOTA_LIMIT
    return None


def _default_window():
    """Дефолтное окно из конфигурации."""
    from shared.config import Config

    return Config.AI_ADVISOR_QUOTA_WINDOW


def check_and_consume(feature, user_id=None, action='', meta=None,
                      target_type=None, target_id=None):
    """Проверяет квоту и записывает попытку. Возвращает QuotaDecision.

    Потребует фикстуры БД. При недоступности БД — fail open (с
    предупреждением в лог), как и в существующем rate_limiter: падение
    счётчика не должно ронять приложение. Но в отличие от rate_limiter
    здесь падение фиксируется громко — молчаливая отмена защиты
    выглядит как «всё в порядке», пока кто-то не исчерпает подписку.
    """
    now = datetime.now(timezone.utc)

    try:
        quota = _resolve_quota(feature, user_id)

        # Фича выключена админом — отказ без записи в журнал: выключатель
        # не должен сам себя исчерпать (иначе после включения пользователь
        # обнаружит, что квота уже потрачена).
        if quota is not None and not quota.is_enabled:
            return QuotaDecision(
                allowed=False,
                reason='feature_disabled',
                message='Фича временно недоступна',
            )

        window_seconds = quota.window_seconds if quota else _default_window()
        limit = quota.limit_value if quota else _default_limit(feature)

        # Лимита нет — считаем, но не ограничиваем. Журнал всё равно
        # пишем: админ должен видеть расход даже для неограниченной фичи.
        if limit is not None and limit >= 0:
            _acquire_lock(feature, user_id)
            used = _count_used(feature, user_id, window_seconds, now)

            if used >= limit:
                _record(feature, user_id, action, 'denied', meta,
                        target_type, target_id)
                db.session.commit()
                resets_at = _next_reset_at(feature, user_id, window_seconds, now)
                return QuotaDecision(
                    allowed=False,
                    limit=limit,
                    used=used,
                    window_seconds=window_seconds,
                    resets_at=resets_at,
                    reason='quota_exceeded',
                    message=(f'Исчерпан лимит: {limit} '
                             f'{_plural(limit, "запрос", "запроса", "запросов")} '
                             f'за {_window_label(window_seconds)}'),
                )
        else:
            used = _count_used(feature, user_id, window_seconds, now)

        _record(feature, user_id, action, 'allowed', meta, target_type, target_id)
        db.session.commit()

        return QuotaDecision(
            allowed=True,
            limit=limit,
            used=used + 1,
            window_seconds=window_seconds,
            reason='ok',
        )

    except Exception:
        db.session.rollback()
        logger.warning(
            'quota: проверка квоты %s не удалась — запрос пропускается',
            feature, exc_info=True)
        return QuotaDecision(
            allowed=True,
            reason='quota_unavailable',
            message='Проверка квоты недоступна',
        )


def _record(feature, user_id, action, outcome, meta, target_type, target_id):
    """Добавляет запись в журнал (без commit — коммит на уровне вызова)."""
    event = UsageEvent(
        feature=feature,
        user_id=user_id,
        action=action or '',
        outcome=outcome,
        target_type=target_type,
        target_id=target_id,
        meta=meta or None,
        created_at=datetime.now(timezone.utc),
    )
    db.session.add(event)
    return event


def record_outcome(feature, user_id, action, outcome, meta=None,
                   target_type=None, target_id=None):
    """Дописывает в журнал результат уже выполненной операции.

    Основной сценарий: `check_and_consume` записал 'allowed', а вызов
    LLM упал — дописываем 'error', чтобы админ видел реальную картину.
    """
    try:
        _record(feature, user_id, action, outcome, meta, target_type, target_id)
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        logger.warning('quota: не удалось записать исход %s', outcome, exc_info=True)
        return False


def set_quota(feature, limit_value, window_seconds=86400, user_id=None,
              description=None, is_enabled=True):
    """Создаёт или обновляет лимит. Возвращает FeatureQuota.

    `limit_value=None` — снять ограничение. `limit_value=0` — закрыть
    фичу для пользователя. Разница существенна, поэтому None и 0 —
    разные значения, а не одно.
    """
    quota = _find_quota_exact(feature, user_id)
    if quota is None:
        quota = FeatureQuota(
            feature=feature,
            user_id=user_id,
            limit_value=limit_value,
            window_seconds=window_seconds,
            description=description,
            is_enabled=is_enabled,
        )
        db.session.add(quota)
    else:
        quota.limit_value = limit_value
        quota.window_seconds = window_seconds
        if description is not None:
            quota.description = description
        quota.is_enabled = is_enabled
    db.session.commit()
    return quota


def delete_quota(quota_id):
    """Снимает лимит (удаляет строку настройки)."""
    quota = FeatureQuota.query.get(quota_id)
    if not quota:
        return False
    db.session.delete(quota)
    db.session.commit()
    return True


def get_quota_state(feature, user_id):
    """Текущее состояние квоты пользователя — для показа в UI.

    Не расходует квоту: только читает.
    """
    now = datetime.now(timezone.utc)
    quota = _resolve_quota(feature, user_id)
    window_seconds = quota.window_seconds if quota else _default_window()
    limit = quota.limit_value if quota else _default_limit(feature)
    used = _count_used(feature, user_id, window_seconds, now)
    return {
        'feature': feature,
        'limit': limit,
        'used': used,
        'remaining': (limit - used) if limit is not None else None,
        'window_seconds': window_seconds,
        'is_enabled': quota.is_enabled if quota else True,
        'description': quota.description if quota else None,
        'resets_at': (_next_reset_at(feature, user_id, window_seconds, now)
                      if limit is not None else None),
    }


def usage_summary(feature=None, user_id=None, days=7):
    """Сводка расхода за последние N дней — для админки.

    Возвращает:
      * `by_user` — сколько попыток сделал каждый пользователь;
      * `by_day` — распределение по дням;
      * `totals` — общие числа.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)

    query = UsageEvent.query.filter(UsageEvent.created_at >= since)
    if feature:
        query = query.filter(UsageEvent.feature == feature)
    if user_id is not None:
        query = query.filter(UsageEvent.user_id == user_id)

    events = query.order_by(UsageEvent.created_at.desc()).all()

    by_user = {}
    by_day = {}
    totals = {'allowed': 0, 'denied': 0, 'error': 0}

    for event in events:
        key = event.user_id or 0
        bucket = by_user.setdefault(key, {'user_id': event.user_id,
                                          'total': 0, 'allowed': 0,
                                          'denied': 0, 'error': 0})
        bucket['total'] += 1
        bucket[event.outcome] = bucket.get(event.outcome, 0) + 1
        totals[event.outcome] = totals.get(event.outcome, 0) + 1

        day = event.created_at.strftime('%Y-%m-%d') if event.created_at else '?'
        by_day[day] = by_day.get(day, 0) + 1

    return {
        'feature': feature,
        'days': days,
        'totals': totals,
        'by_user': sorted(by_user.values(), key=lambda b: b['total'], reverse=True),
        'by_day': by_day,
    }


def _plural(number, one, few, many):
    """Русская плюрализация: 1 запрос, 2 запроса, 5 запросов."""
    n = abs(number) % 100
    if 11 <= n <= 14:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def _window_label(seconds):
    """Человекочитаемое окно: 86400 → «в сутки»."""
    if seconds % 86400 == 0:
        days = seconds // 86400
        if days == 1:
            return 'в сутки'
        return f'за {days} суток'
    if seconds % 3600 == 0:
        hours = seconds // 3600
        if hours == 1:
            return 'в час'
        return f'за {hours} часов'
    return f'за {seconds} секунд'
