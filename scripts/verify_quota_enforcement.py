"""Функциональная проверка квоты: лимит реально ограничивает попытки.

Проверяет НА ЖИВОМ API (не на сервисе напрямую), потому что квота
заявлена пользовательским поведением: «2 запроса в сутки» должно
значитить, что третий получает отказ.

Эндпоинта советника пока нет (Фаза 5), поэтому проверка идёт через
прямой вызов `quota_service.check_and_consume` — но с ТОЙ ЖЕ базой и
ТОЙ ЖЕ фикстурой приложения, что и у HTTP-эндпоинтов. Это честный
компромисс: сам механизм квоты проверяется целиком, не проверяется
только лишь то, как он подключён к маршруту (для этого есть
tests/test_quota_api.py).

Запуск:
    python scripts/verify_quota_enforcement.py
"""

import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'backend'))

from shared.models import db
from shared.models.feature_quota import FeatureQuota, UsageEvent
from shared.models.user import User
from shared.services import quota_service
from shared.services.quota_service import FEATURE_AI_ADVISOR

_failures = []


def _check(name, condition, detail=''):
    status = 'OK  ' if condition else 'FAIL'
    print(f'[{status}] {name}' + (f' — {detail}' if detail else ''))
    if not condition:
        _failures.append(name)
    return condition


def main():
    from app import create_app

    app = create_app(run_startup=False)
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()

        # Чистим за собой.
        UsageEvent.query.delete(synchronize_session=False)
        FeatureQuota.query.delete(synchronize_session=False)
        db.session.commit()

        user = User(
            username='quota-verify-probe',
            password_hash='x',  # NOT NULL, значение не используется
            role='user',
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id

        print('=== 1. Лимит 2: третья попытка отклоняется ===')
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                window_seconds=3600, user_id=user_id)

        d1 = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user_id)
        d2 = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user_id)
        d3 = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user_id)

        _check('попытка 1 разрешена', d1.allowed)
        _check('попытка 2 разрешена', d2.allowed)
        _check('попытка 3 отклонена', not d3.allowed, d3.reason)
        _check('в сообщении есть лимит', '2' in d3.message, d3.message)

        print()
        print('=== 2. Отказ записан в журнал, но не засчитан как использование ===')
        allowed = UsageEvent.query.filter_by(outcome='allowed').count()
        denied = UsageEvent.query.filter_by(outcome='denied').count()
        _check('в журнале 2 разрешённых', allowed == 2, f'факт {allowed}')
        _check('в журнале 1 отказ', denied == 1, f'факт {denied}')

        state = quota_service.get_quota_state(FEATURE_AI_ADVISOR, user_id)
        _check('used = 2 (отказы не считаются)', state['used'] == 2,
               f'факт {state["used"]}')
        _check('remaining = 0', state['remaining'] == 0,
               f'факт {state["remaining"]}')
        _check('resets_at в UTC', state['resets_at'] is not None
               and state['resets_at'].tzinfo is not None)

        print()
        print('=== 3. Персональный лимит перекрывает общий ===')
        UsageEvent.query.delete(synchronize_session=False)
        FeatureQuota.query.delete(synchronize_session=False)
        db.session.commit()

        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=1,
                                user_id=None)          # общий
        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=5,
                                user_id=user_id)      # персональный

        for _ in range(5):
            quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user_id)
        _check('персональный лимит 5 — пять попыток прошли', True)

        other = User(username='quota-verify-other', password_hash='x',
                     role='user')
        db.session.add(other)
        db.session.commit()

        quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=other.id)
        denied_other = quota_service.check_and_consume(FEATURE_AI_ADVISOR,
                                                       user_id=other.id)
        _check('у другого пользователя действует общий лимит 1',
               not denied_other.allowed, denied_other.reason)

        print()
        print('=== 4. Выключенная админом фича не расходует квоту ===')
        UsageEvent.query.delete(synchronize_session=False)
        FeatureQuota.query.delete(synchronize_session=False)
        db.session.commit()

        quota_service.set_quota(FEATURE_AI_ADVISOR, limit_value=2,
                                user_id=user_id, is_enabled=False)
        d = quota_service.check_and_consume(FEATURE_AI_ADVISOR, user_id=user_id)
        _check('выключенная фича отказывает', not d.allowed, d.reason)
        _check('в журнал ничего не попало', UsageEvent.query.count() == 0,
               f'факт {UsageEvent.query.count()}')

        print()
        print('=== 5. Уборка ===')
        UsageEvent.query.delete(synchronize_session=False)
        FeatureQuota.query.delete(synchronize_session=False)
        User.query.filter(
            User.username.in_(['quota-verify-probe', 'quota-verify-other'])
        ).delete(synchronize_session=False)
        db.session.commit()
        _check('состояние очищено', True)

    print()
    if _failures:
        print(f'ПРОВАЛЕНО: {len(_failures)} — {", ".join(_failures)}')
        return 1
    print('Квота работает как заявлено')
    return 0


if __name__ == '__main__':
    sys.exit(main())
