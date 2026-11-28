"""Админ-эндпоинты управления квотами и расходом (Фаза 4).

## Что здесь

* `GET  /api/admin/quotas` — текущие лимиты (по фичам и пользователям);
* `PUT  /api/admin/quotas` — установить/изменить лимит;
* `DELETE /api/admin/quotas/<id>` — снять лимит;
* `GET  /api/admin/usage` — расход: сводка, кто сколько потратил;
* `GET  /api/admin/usage/events` — журнал попыток (последние N);
* `GET  /api/admin/sessions/quota` — состояние лимита сессий;
* `PUT  /api/admin/sessions/quota` — изменить лимит сессий.

## Права

Всё — под `admin:read` (просмотр) и `admin:write` (изменение). Отдельная
фича не заводится: квоты — часть администрирования, и лишняя фича в
RBAC только размножает сущности.

## Почему расход виден по дням и по пользователям

Админ спрашивает «кто съедает квоту подписки». Ответ — разбивка по
пользователям (кто) и по дням (когда). Одна сводка без второй не
отвечает на вопрос «растёт ли расход» — для этого нужен ряд по дням.
"""

from flask import Blueprint, request, jsonify, g

from shared.models import db
from shared.models.user import User
from shared.models.feature_quota import FeatureQuota, UsageEvent
from shared.rbac import require_permission
from shared.services import quota_service
from shared.services.session_quota import session_state

quota_bp = Blueprint('quota', __name__)

# Фичи, для которых админ может задать лимит. Список явный: иначе в
# интерфейсе появлялись бы лимиты для несуществующих фич.
KNOWN_FEATURES = {
    quota_service.FEATURE_AI_ADVISOR: 'AI-советник',
}

# Сколько событий журнала отдавать за раз. Больше — тяжёлый ответ и
# бесполезный для чтения.
MAX_EVENTS_LIMIT = 500


def _audit(action, target_type=None, target_id=None, old=None, new=None):
    """Запись в audit log (для истории изменений лимитов)."""
    from shared.rbac.models import AuditLog
    entry = AuditLog(
        user_id=g.current_user.id if g.current_user else None,
        action=action,
        target_type=target_type,
        target_id=target_id,
        old_value=old if old is None else (old if isinstance(old, str) else str(old)),
        new_value=new if new is None else (new if isinstance(new, str) else str(new)),
        ip_address=request.remote_addr,
    )
    db.session.add(entry)


@quota_bp.route('/api/admin/quotas', methods=['GET'])
@require_permission('admin', 'read')
def list_quotas():
    """Список лимитов: по фичам и персональные.

    Вместе со списком отдаётся ЭФФЕКТИВНЫЙ лимит каждой фичи — тот,
    что действует прямо сейчас. Это важно: пока в БД нет строки,
    действует дефолт из конфигурации, и пустое поле в интерфейсе
    выглядело бы как «лимита нет вовсе».
    """
    quotas = FeatureQuota.query.order_by(
        FeatureQuota.feature, FeatureQuota.user_id).all()

    items = []
    for quota in quotas:
        data = quota.to_dict()
        data['feature_label'] = KNOWN_FEATURES.get(quota.feature, quota.feature)
        if quota.user_id:
            user = User.query.get(quota.user_id)
            data['username'] = user.username if user else None
        else:
            data['username'] = None
        items.append(data)

    # Эффективные значения по фичам: явная настройка из БД, иначе
    # дефолт из конфигурации.
    effective = []
    for feature, label in KNOWN_FEATURES.items():
        default_row = FeatureQuota.query.filter_by(
            feature=feature, user_id=None).first()
        if default_row:
            limit = default_row.limit_value
            window = default_row.window_seconds
            source = 'database'
        else:
            limit = quota_service._default_limit(feature)
            window = quota_service._default_window()
            source = 'config'
        effective.append({
            'feature': feature,
            'label': label,
            'limit_value': limit,
            'window_seconds': window,
            'source': source,
        })

    return jsonify({
        'quotas': items,
        'features': [{'name': name, 'label': label}
                      for name, label in KNOWN_FEATURES.items()],
        'effective': effective,
    })


@quota_bp.route('/api/admin/quotas', methods=['PUT'])
@require_permission('admin', 'write')
def set_quota():
    """Устанавливает или меняет лимит.

    Тело:
      {
        "feature": "ai_advisor",
        "limit_value": 2,          # целое; null = без ограничений; 0 = закрыть
        "window_seconds": 86400,   # необязательно, по умолчанию сутки
        "user_id": null,           # null = дефолт для всей фичи
        "description": "2 запроса в сутки"
      }
    """
    data = request.get_json(silent=True) or {}

    feature = data.get('feature')
    if not feature or feature not in KNOWN_FEATURES:
        return jsonify({
            'error': f'Неизвестная фича: {feature}. '
                     f'Доступны: {", ".join(sorted(KNOWN_FEATURES))}'
        }), 400

    if 'limit_value' not in data:
        return jsonify({'error': 'Не указан limit_value'}), 400

    limit_value = data['limit_value']
    if limit_value is not None:
        try:
            limit_value = int(limit_value)
        except (TypeError, ValueError):
            return jsonify({'error': 'limit_value должен быть целым или null'}), 400
        if limit_value < 0:
            return jsonify({'error': 'limit_value не может быть отрицательным'}), 400

    window_seconds = data.get('window_seconds')
    if window_seconds is None:
        window_seconds = 86400
    try:
        window_seconds = int(window_seconds)
    except (TypeError, ValueError):
        return jsonify({'error': 'window_seconds должен быть целым'}), 400
    if window_seconds <= 0:
        return jsonify({'error': 'window_seconds должен быть больше нуля'}), 400

    user_id = data.get('user_id')
    if user_id is not None:
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return jsonify({'error': 'user_id должен быть целым или null'}), 400
        if User.query.get(user_id) is None:
            return jsonify({'error': f'Пользователь {user_id} не найден'}), 404

    # Старое значение — именно ТОЙ строки, которая меняется. Если бы
    # брался действующий лимит (с подстановкой дефолта фичи), в журнал
    # попало бы чужое значение: персональная настройка выглядела бы
    # как правка общего лимита.
    old = quota_service._find_quota_exact(feature, user_id)
    old_data = old.to_dict() if old else None

    quota = quota_service.set_quota(
        feature=feature,
        limit_value=limit_value,
        window_seconds=window_seconds,
        user_id=user_id,
        description=data.get('description'),
        is_enabled=bool(data.get('is_enabled', True)),
    )

    _audit('quota_updated', target_type='feature_quota', target_id=quota.id,
           old=old_data, new=quota.to_dict())
    db.session.commit()

    return jsonify({'status': 'ok', 'quota': quota.to_dict()})


@quota_bp.route('/api/admin/quotas/<int:quota_id>', methods=['DELETE'])
@require_permission('admin', 'write')
def delete_quota(quota_id):
    """Снимает лимит (удаляет настройку)."""
    quota = FeatureQuota.query.get(quota_id)
    if not quota:
        return jsonify({'error': 'Лимит не найден'}), 404

    old_data = quota.to_dict()
    db.session.delete(quota)
    _audit('quota_deleted', target_type='feature_quota', target_id=quota_id,
           old=old_data)
    db.session.commit()

    return jsonify({'status': 'deleted', 'quota_id': quota_id})


@quota_bp.route('/api/admin/usage', methods=['GET'])
@require_permission('admin', 'read')
def usage_summary():
    """Сводка расхода: по пользователям и по дням."""
    feature = request.args.get('feature')
    days = request.args.get('days', '7')
    try:
        days = max(1, min(int(days), 90))
    except (TypeError, ValueError):
        days = 7

    summary = quota_service.usage_summary(feature=feature, days=days)

    # Дополняем именами пользователей — по одним id читать неудобно.
    user_ids = [row['user_id'] for row in summary['by_user'] if row['user_id']]
    names = {}
    if user_ids:
        for user in User.query.filter(User.id.in_(user_ids)).all():
            names[user.id] = user.username
    for row in summary['by_user']:
        row['username'] = names.get(row['user_id']) if row['user_id'] else '(аноним)'

    summary['feature_label'] = KNOWN_FEATURES.get(feature, feature)

    return jsonify(summary)


@quota_bp.route('/api/admin/usage/events', methods=['GET'])
@require_permission('admin', 'read')
def usage_events():
    """Журнал попыток — последние N записей."""
    feature = request.args.get('feature')
    user_id = request.args.get('user_id')
    outcome = request.args.get('outcome')
    limit = request.args.get('limit', '100')

    try:
        limit = max(1, min(int(limit), MAX_EVENTS_LIMIT))
    except (TypeError, ValueError):
        limit = 100

    query = UsageEvent.query
    if feature:
        query = query.filter(UsageEvent.feature == feature)
    if user_id:
        try:
            query = query.filter(UsageEvent.user_id == int(user_id))
        except (TypeError, ValueError):
            pass
    if outcome:
        query = query.filter(UsageEvent.outcome == outcome)

    events = query.order_by(UsageEvent.created_at.desc()).limit(limit).all()

    items = []
    for event in events:
        data = event.to_dict()
        if event.user_id:
            user = User.query.get(event.user_id)
            data['username'] = user.username if user else None
        else:
            data['username'] = None
        items.append(data)

    return jsonify({'events': items, 'total': len(items)})


@quota_bp.route('/api/admin/sessions/quota', methods=['GET'])
@require_permission('admin', 'read')
def get_session_quota():
    """Состояние лимита одновременных сессий."""
    from shared.config import Config

    user_id = request.args.get('user_id')
    if user_id:
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return jsonify({'error': 'user_id должен быть целым'}), 400
        state = session_state(user_id)
        user = User.query.get(user_id)
        state['username'] = user.username if user else None
        return jsonify(state)

    return jsonify({
        'max_sessions': Config.MAX_SESSIONS_PER_USER,
        'note': ('Лимит применяется при входе: при его превышении самая '
                 'старая активная сессия вытесняется. 0 — без ограничения.'),
    })


@quota_bp.route('/api/admin/sessions/quota', methods=['PUT'])
@require_permission('admin', 'write')
def set_session_quota():
    """Изменяет лимит одновременных сессий.

    Тело: {"max_sessions": 2} — 0 означает «без ограничения».
    """
    from shared.config import Config

    data = request.get_json(silent=True) or {}
    if 'max_sessions' not in data:
        return jsonify({'error': 'Не указан max_sessions'}), 400

    try:
        max_sessions = int(data['max_sessions'])
    except (TypeError, ValueError):
        return jsonify({'error': 'max_sessions должен быть целым'}), 400

    if max_sessions < 0:
        return jsonify({'error': 'max_sessions не может быть отрицательным'}), 400

    old_value = Config.MAX_SESSIONS_PER_USER
    # Значение живёт в конфиге приложения, а не в БД: это настройка
    # процесса, а не данных. Поэтому меняем её здесь, а не через
    # feature_quota, и честно говорим, что изменение действует до
    # перезапуска.
    Config.MAX_SESSIONS_PER_USER = max_sessions

    _audit('session_quota_updated', target_type='config', target_id=None,
           old={'max_sessions': old_value},
           new={'max_sessions': max_sessions})
    db.session.commit()

    return jsonify({
        'status': 'ok',
        'max_sessions': max_sessions,
        'note': ('Значение применено к текущему процессу. Чтобы оно '
                 'пережило перезапуск, задайте MAX_SESSIONS_PER_USER '
                 'в окружении.'),
    })
