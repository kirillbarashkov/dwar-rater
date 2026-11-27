"""Регистрация авто-ингестии RAG по событию commit'а.

Хук нужен, чтобы новый снапшот/трек/навык сам попадал в индекс, без
ручного `python -m cli rag backfill`. Но он **выключен по умолчанию**
(RAG_INGESTION_ENABLED=false): поднятый им поток грузит bge-m3
(2.3 ГБ на диске, ~1.9 ГБ RAM), а на проде 4 ГБ RAM и ~2.7 ГБ свободных —
это не должно включаться неявно.

## Почему два события, а не одно

Одного `after_commit` мало: к моменту его вызова flush уже очистил
`session.new` и `session.dirty` — узнать, ЧТО изменилось, невозможно.
Одного `before_flush` тоже мало: у новых объектов ещё нет PK.

Поэтому:
- `before_flush` — запоминаем СПИСОК изменившихся объектов (на этом шаге
  `session.new`/`session.dirty` ещё заполнены);
- `after_commit` — читаем id'ы (после flush PK уже присвоен) и ставим
  задачи в фоновую индексацию.

Буфер лежит в `session.info` — это per-session хранилище, у каждой сессии
своё, гонок между потоками нет.

Почему отправка именно в `after_commit`, а не раньше: фоновая индексация
не должна влиять на исходную транзакцию. Отправить до коммита — значит
отдать задачу, которая может увидеть незакоммиченное состояние.

Откат чистит буфер: иначе отменённая транзакция проиндексировала бы то,
что не попало в БД.
"""
import logging

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Ключ буфера в session.info.
_BUFFER_KEY = '_rag_pending_objects'

# Модели, сохранение которых должно вызывать индексацию.
# Источники импортируются лениво: на этапе импорта приложения модели
# могут быть ещё не зарегистрированы в metadata.
_SOURCE_MODELS = (
    ('shared.models.character_snapshot', 'CharacterSnapshot', 'on_snapshot_saved'),
    ('shared.models.improvement_track', 'ImprovementTrack', 'on_track_saved'),
    ('shared.models.skill', 'Skill', 'on_skill_saved'),
)

_models_cache = None


def _resolve_models():
    """Возвращает [(класс модели, имя метода-обработчика)], кэшируя результат."""
    global _models_cache
    if _models_cache is not None:
        return _models_cache

    resolved = []
    for module_path, class_name, handler in _SOURCE_MODELS:
        try:
            module = __import__(module_path, fromlist=[class_name])
            resolved.append((getattr(module, class_name), handler))
        except Exception:
            logger.warning('RAG: не удалось импортировать %s.%s',
                           module_path, class_name)
    _models_cache = resolved
    return resolved


def _handler_for(obj):
    """Возвращает имя метода-обработчика для объекта или None."""
    for model_cls, handler in _resolve_models():
        if isinstance(obj, model_cls):
            return handler
    return None


def _collect_changed_objects(session):
    """Достаёт ОБЪЕКТЫ, добавленные или изменённые в этой транзакции.

    Смотрим `session.new` и `session.dirty`. Удалённые из БД объекты не
    индексируем: их чанки и так уходят через delete_by_source при
    следующей ингестии источника.
    """
    result = []
    for obj in list(session.new) + list(session.dirty):
        if _handler_for(obj) is not None:
            result.append(obj)
    return result


def _on_before_flush(session, flush_context, instances):
    """Запоминаем изменившиеся объекты — на этом шаге сессия ещё полна."""
    try:
        changed = _collect_changed_objects(session)
    except Exception:
        logger.exception('RAG: не удалось собрать изменения на before_flush')
        return
    if not changed:
        return

    pending = session.info.setdefault(_BUFFER_KEY, [])
    known = {id(obj) for obj in pending}
    for obj in changed:
        if id(obj) not in known:
            pending.append(obj)
            known.add(id(obj))


def _on_after_commit(session):
    """Отправляем собранные изменения в фоновую индексацию."""
    pending = session.info.pop(_BUFFER_KEY, None)
    if not pending:
        return
    try:
        _dispatch(pending)
    except Exception:
        logger.exception('RAG: after_commit-хук упал')


def _on_after_rollback(session):
    """Откат — сбрасываем буфер: отменённое не должно попасть в индекс."""
    session.info.pop(_BUFFER_KEY, None)


def _dispatch(pending):
    """Ставит задачи в фоновую индексацию.

    Важно: фоновому потоку нужен app context, а в потоке его нет. Поэтому
    app-объект захватывается ЗДЕСЬ (в потоке запроса, где контекст есть)
    и передаётся дальше.
    """
    from flask import current_app

    try:
        app = current_app._get_current_object()
    except RuntimeError:
        logger.warning('RAG: нет app context — авто-ингестия пропущена')
        return

    from shared.services.rag_ingestion import get_rag_ingestion

    ingestion = get_rag_ingestion()
    for obj in pending:
        handler = _handler_for(obj)
        obj_id = getattr(obj, 'id', None)
        if handler is None or obj_id is None:
            continue
        try:
            getattr(ingestion, handler)(obj_id, app=app)
        except Exception:
            logger.exception('RAG: хук %s не сработал для id=%s', handler, obj_id)


def register_rag_ingestion_hook(app):
    """Включает авто-ингестию для приложения.

    Идемпотентно: повторная регистрация не создаёт второго слушателя
    (иначе индексация шла бы дважды).
    """
    if getattr(app, '_rag_ingestion_hook_registered', False):
        return False

    event.listen(Session, 'before_flush', _on_before_flush)
    event.listen(Session, 'after_commit', _on_after_commit)
    event.listen(Session, 'after_rollback', _on_after_rollback)

    app._rag_ingestion_hook_registered = True
    app._rag_ingestion_hook_listeners = (
        ('before_flush', _on_before_flush),
        ('after_commit', _on_after_commit),
        ('after_rollback', _on_after_rollback),
    )
    logger.info('RAG: авто-ингестия включена (before_flush → after_commit)')
    return True


def unregister_rag_ingestion_hook(app):
    """Снимает слушателей — нужен в тестах, чтобы хук не жил между кейсами."""
    if not getattr(app, '_rag_ingestion_hook_registered', False):
        return False
    for event_name, listener in getattr(app, '_rag_ingestion_hook_listeners', ()):
        try:
            event.remove(Session, event_name, listener)
        except Exception:
            logger.warning('RAG: не удалось снять слушателя %s', listener)
    app._rag_ingestion_hook_registered = False
    app._rag_ingestion_hook_listeners = ()
    return True
