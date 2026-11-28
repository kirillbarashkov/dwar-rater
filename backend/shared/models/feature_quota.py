"""Квоты фич и учёт использования (Фаза 4, блок «регулирование нагрузки»).

## Зачем

Советник зовёт внешний LLM. Квота OpenCode Go общая на подписку, и
пользователь может звать советника хоть thousand раз в сутки —
исчерпав чужую подписку. Значит нужен СВОЙ счётчик: сколько запросов
разрешено фиче, кто именно, и кто расходует.

## Что хранится

**`feature_quota`** — настройка лимита. Ключ: (feature, user_id).
`user_id IS NULL` означает лимит по умолчанию для всей фичи;
конкретная строка для пользователя перекрывает дефолт.

**`usage_event`** — журнал расхода. Одна строка = одна попытка
использования фичи. Пишется ДО вызова LLM: квота ограничивает
ПОПЫТКИ, а не успешные ответы. Иначе пользователь, которому LLM
недоступен, мог бы звать советника бесконечно, не расходуя квоту.

## Скользящее окно, а не календарные сутки

«2 запроса в сутки» можно понимать двумя способами:
* календарные сутки — сброс в 00:00, несправедливо к тому, кто работает в 23:50;
* скользящее окно 24 часа — «не чаще 2 раз за любые сутки».

Выбрано скользящее окно: честнее и не требует отдельной таблицы
со сбросами. Считается по `usage_event`: «сколько попыток у этого
пользователя за последние N часов». Значит журнал нужен в любом случае
(админ должен видеть расход), и лимит считается из него же — без
второго источника истины.

## Согласованность при параллельных запросах

Два одновременных запроса одного пользователя могут оба увидеть
«израсходовано 1 из 2» и оба пройти — лимит 2 превратится в 3.
Отсюда advisory-lock на уровне БД (см. `shared/services/quota_service.py`):
`pg_advisory_xact_lock` на ключ (feature, user_id) сериализует проверку
и запись журнала по этой паре.

Сессия (`SessionToken`) при этом не трогается: ограничение числа
сессий — отдельная механика, см. `session_quota`.
"""

from datetime import datetime, timezone

from shared.models import db


class FeatureQuota(db.Model):
    """Настройка лимита использования фичи.

    Строка с `user_id = NULL` — дефолт для фичи. Строка с конкретным
    `user_id` перекрывает дефолт для этого пользователя (например,
    админ выдал одному игроку 10 запросов вместо общих 2).

    `limit_value`:
      * положительное целое — столько попыток за окно;
      * 0 — фича полностью закрыта для этого пользователя;
      * NULL — ограничений нет (используется, когда лимит не задан).

    `window_seconds` — длина скользящего окна. Для «2 в сутки» это
    86400. Отдельная колонка (а не константа), потому что разные фичи
    могут иметь разные окна, а админ может их менять.
    """

    __tablename__ = 'feature_quota'

    id = db.Column(db.Integer, primary_key=True)
    feature = db.Column(db.String(50), nullable=False, index=True)
    # NULL = дефолт для фичи. FK на app_user.id: ограничение при удалении
    # пользователя должно исчезнуть, а не повиснуть.
    user_id = db.Column(db.Integer, db.ForeignKey('app_user.id'), nullable=True, index=True)
    limit_value = db.Column(db.Integer, nullable=True)
    window_seconds = db.Column(db.Integer, nullable=False, default=86400)
    # Человекочитаемое описание — показывается в админке и в сообщении
    # пользователю («2 запроса в сутки»).
    description = db.Column(db.String(255), nullable=True)
    # Мягкое отключение: фича не исчезает из кода, но перестаёт
    # использоваться (например, во время инцидента с провайдером).
    is_enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship('User', backref='feature_quotas')

    __table_args__ = (
        # Один лимит на (фича, пользователь): две строки с одинаковым
        # ключом означали бы, какой из них действует — истина была бы
        # неоднозначной.
        db.UniqueConstraint('feature', 'user_id', name='uq_feature_quota_feature_user'),
    )

    def __repr__(self):
        scope = f'user={self.user_id}' if self.user_id else 'default'
        return f'<FeatureQuota {self.feature} {scope} limit={self.limit_value}>'

    def to_dict(self):
        return {
            'id': self.id,
            'feature': self.feature,
            'user_id': self.user_id,
            'limit_value': self.limit_value,
            'window_seconds': self.window_seconds,
            'description': self.description,
            'is_enabled': self.is_enabled,
            'is_default': self.user_id is None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }


class UsageEvent(db.Model):
    """Журнал одной попытки использования фичи.

    Пишется ДО тяжёлой работы (вызова LLM), потому что квота ограничивает
    попытки. Если вызов упал — попытка всё равно израсходована: иначе
    сломанный провайдер превращается в способ звать советника без
    ограничений.
    """

    __tablename__ = 'usage_event'

    id = db.Column(db.Integer, primary_key=True)
    feature = db.Column(db.String(50), nullable=False, index=True)
    user_id = db.Column(db.Integer, nullable=True, index=True)
    # Что именно делал пользователь: 'skill_run', 'ai_analyze' и т.п.
    action = db.Column(db.String(50), nullable=False, default='')
    # Итог попытки: 'allowed' (прошла проверку квоты), 'denied' (отказ по
    # лимиту), 'error' (квота прошла, но фича упала).
    outcome = db.Column(db.String(20), nullable=False, default='allowed', index=True)
    # Идентификатор связанной сущности (например, skill_run.id).
    target_type = db.Column(db.String(30), nullable=True)
    target_id = db.Column(db.Integer, nullable=True)
    # Детали: какая модель ответила, сколько токенов, сколько миллисекунд.
    meta = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        # Выборка «сколько попыток за последние N часов» идёт по
        # (feature, user_id, created_at) — составной индекс под неё.
        db.Index('ix_usage_event_feature_user_time', 'feature', 'user_id', 'created_at'),
    )

    def __repr__(self):
        return f'<UsageEvent {self.feature} user={self.user_id} {self.outcome}>'

    def to_dict(self):
        return {
            'id': self.id,
            'feature': self.feature,
            'user_id': self.user_id,
            'action': self.action,
            'outcome': self.outcome,
            'target_type': self.target_type,
            'target_id': self.target_id,
            'meta': self.meta or {},
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
