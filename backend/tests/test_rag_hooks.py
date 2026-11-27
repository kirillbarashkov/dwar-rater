"""Тесты Фазы 1.5: хук авто-ингестии RAG и advisory-lock.

Хук поднимает фоновый поток с настоящей моделью bge-m3 — в тестах она
не нужна. Поэтому проверяем МЕХАНИКУ: что изменения собираются, что
задача ставится в очередь, что advisory-lock не даёт двум воркерам
работать одновременно.

Реальная модель проверяется spike'ом (scripts/spike_embedder.py).
"""
import pytest

from shared.models import db
from shared.models.rag_document import RagDocument
from shared.models.character_snapshot import CharacterSnapshot
from shared.services.rag_hooks import (
    register_rag_ingestion_hook,
    unregister_rag_ingestion_hook,
    _collect_changed_objects,
    _handler_for,
    _BUFFER_KEY,
)


class RecordingIngestion:
    """Заглушка сервиса ингестии: записывает вызовы вместо индексации."""

    def __init__(self):
        self.calls = []

    def on_snapshot_saved(self, snapshot_id, app=None):
        self.calls.append(('snapshot', snapshot_id))

    def on_track_saved(self, track_id, app=None):
        self.calls.append(('track', track_id))

    def on_skill_saved(self, skill_id, app=None):
        self.calls.append(('skill', skill_id))


@pytest.fixture(autouse=True)
def _cleanup(app):
    """Чистит за собой данные тестов (общий TRUNCATE в conftest не работает).

    ВАЖНО: удаляем ТОЛЬКО свои снапшоты — по уникальному nick. Общий
    `CharacterSnapshot.query.delete()` затирал бы снапшоты, созданные
    другими тестами (например, test_export_api создаёт снимок «Гимли»
    и ждёт его на месте) — падение чужого теста в полном прогоне.
    """
    from shared.models.skill import Skill

    with app.app_context():
        yield
        db.session.rollback()
        RagDocument.query.delete(synchronize_session=False)
        CharacterSnapshot.query.filter_by(nick='ГномВоин').delete(
            synchronize_session=False)
        Skill.query.filter_by(name='Навык').delete(synchronize_session=False)
        db.session.commit()


@pytest.fixture
def recorder(monkeypatch):
    """Подменяет сервис ингестии на заглушку и возвращает её."""
    rec = RecordingIngestion()
    import shared.services.rag_ingestion as ri
    monkeypatch.setattr(ri, 'get_rag_ingestion', lambda: rec)
    return rec


class TestCollectChangedObjects:
    """Сбор изменений — ядро хука.

    ВАЖНО: хук собирает объекты в `before_flush`, когда `session.new` и
    `session.dirty` ещё заполнены. После flush `session.new` пуст, поэтому
    здесь flush НЕ вызывается — тест повторяет состояние, видимое хуку.
    """

    def test_collects_new_snapshot(self, ctx):
        snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
        db.session.add(snap)

        found = _collect_changed_objects(db.session)
        assert snap in found

    def test_ignores_unrelated_models(self, ctx):
        from shared.models.game_rule import GameRule

        rule = GameRule(category='quality', title='Порядок качеств', content='текст')
        db.session.add(rule)

        assert _collect_changed_objects(db.session) == []

    def test_collects_changed_snapshot(self, ctx):
        snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
        db.session.add(snap)
        db.session.commit()

        snap.nick = 'ГномКузнец'

        found = _collect_changed_objects(db.session)
        assert snap in found

    def test_handler_for_snapshot(self, ctx):
        snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
        assert _handler_for(snap) == 'on_snapshot_saved'

    def test_handler_for_unknown_returns_none(self, ctx):
        from shared.models.game_rule import GameRule

        rule = GameRule(category='quality', title='Порядок качеств', content='текст')
        assert _handler_for(rule) is None


class TestHookRegistration:
    def test_register_is_idempotent(self, ctx):
        app = ctx
        assert register_rag_ingestion_hook(app) is True
        # Второй раз — не регистрируем второй слушатель
        assert register_rag_ingestion_hook(app) is False
        unregister_rag_ingestion_hook(app)

    def test_unregister_removes_listeners(self, ctx):
        app = ctx
        register_rag_ingestion_hook(app)
        assert unregister_rag_ingestion_hook(app) is True
        assert unregister_rag_ingestion_hook(app) is False

    def test_hook_fires_on_commit(self, ctx, recorder):
        """Коммит снапшота → вызов обработчика."""
        app = ctx
        register_rag_ingestion_hook(app)
        try:
            snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
            db.session.add(snap)
            db.session.commit()

            assert ('snapshot', snap.id) in recorder.calls
        finally:
            unregister_rag_ingestion_hook(app)

    def test_hook_does_not_fire_without_commit(self, ctx, recorder):
        """Без коммита изменение не должно индексироваться."""
        app = ctx
        register_rag_ingestion_hook(app)
        try:
            snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
            db.session.add(snap)
            db.session.flush()

            assert recorder.calls == []
        finally:
            unregister_rag_ingestion_hook(app)

    def test_buffer_cleared_after_commit(self, ctx, recorder):
        """Буфер не должен копиться между транзакциями."""
        app = ctx
        register_rag_ingestion_hook(app)
        try:
            snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
            db.session.add(snap)
            db.session.commit()

            assert _BUFFER_KEY not in db.session.info
        finally:
            unregister_rag_ingestion_hook(app)

    def test_rollback_clears_buffer(self, ctx, recorder):
        """Откат не должен оставить задачу на индексацию."""
        app = ctx
        register_rag_ingestion_hook(app)
        try:
            snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
            db.session.add(snap)
            db.session.flush()
            db.session.rollback()

            assert _BUFFER_KEY not in db.session.info
            assert recorder.calls == []
        finally:
            unregister_rag_ingestion_hook(app)

    def test_hook_survives_failing_handler(self, ctx, recorder):
        """Ошибка обработчика не должна ломать коммит."""
        app = ctx
        register_rag_ingestion_hook(app)
        try:
            def boom(snapshot_id, app=None):
                raise RuntimeError('сломанный обработчик')

            recorder.on_snapshot_saved = boom

            snap = CharacterSnapshot(nick='ГномВоин', snapshot_data='{}')
            db.session.add(snap)
            db.session.commit()  # не должно бросить
        finally:
            unregister_rag_ingestion_hook(app)


class TestSkillPrivacy:
    """Навык попадает в общую выдачу только после одобрения админом."""

    def _make_skill(self, is_public, approved, author_id=None):
        from shared.models.skill import Skill

        skill = Skill(
            slug=f'skill-{is_public}-{approved}',
            name='Навык',
            description='Описание',
            input_schema={},
            output_schema={},
            prompt_template='{{x}}',
            is_public=is_public,
            approved_by_admin=approved,
            author_user_id=author_id,
        )
        db.session.add(skill)
        db.session.commit()
        return skill

    def test_unapproved_skill_is_private(self, ctx):
        from shared.services.rag_ingestion import RagIngestionService

        skill = self._make_skill(is_public=True, approved=False)
        docs = RagIngestionService.__new__(RagIngestionService)._chunk_skill(skill.id)
        assert docs[0]['is_public'] is False

    def test_approved_public_skill_is_public(self, ctx):
        from shared.services.rag_ingestion import RagIngestionService

        skill = self._make_skill(is_public=True, approved=True)
        docs = RagIngestionService.__new__(RagIngestionService)._chunk_skill(skill.id)
        assert docs[0]['is_public'] is True
        assert docs[0]['user_id'] is None

    def test_private_skill_is_private(self, ctx):
        from shared.services.rag_ingestion import RagIngestionService

        skill = self._make_skill(is_public=False, approved=True)
        docs = RagIngestionService.__new__(RagIngestionService)._chunk_skill(skill.id)
        assert docs[0]['is_public'] is False


class TestAdvisoryLock:
    """Защита от двойной работы при `gunicorn --workers 2`."""

    def test_lock_key_is_stable_per_collection(self, ctx):
        from shared.services.rag_ingestion import RagIngestionService

        svc = RagIngestionService.__new__(RagIngestionService)
        assert svc._lock_key('character_snapshot') == svc._lock_key('character_snapshot')

    def test_different_collections_differ(self, ctx):
        from shared.services.rag_ingestion import RagIngestionService

        svc = RagIngestionService.__new__(RagIngestionService)
        assert svc._lock_key('character_snapshot') != svc._lock_key('improvement_track')

    def test_lock_key_is_positive_int64(self, ctx):
        """pg_try_advisory_xact_lock принимает bigint — ключ должен влезать."""
        from shared.services.rag_ingestion import RagIngestionService

        svc = RagIngestionService.__new__(RagIngestionService)
        key = svc._lock_key('snapshot_equipment')
        assert isinstance(key, int)
        assert 0 < key < 2 ** 63

    def test_second_session_cannot_take_lock(self, ctx):
        """Пока лок держит одна транзакция, другая его не получит."""
        from sqlalchemy.orm import sessionmaker

        svc = _lock_service()
        key = svc._lock_key('character_snapshot')

        # Первая транзакция берёт лок
        assert db.session.execute(
            db.text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': key}
        ).scalar() is True

        # Вторая сессия БД — не может
        other = sessionmaker(bind=db.session.get_bind())()
        try:
            assert other.execute(
                db.text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': key}
            ).scalar() is False
        finally:
            other.rollback()
            other.close()

    def test_xact_lock_released_after_commit(self, ctx):
        """xact-lock освобождается на commit — в отличие от session-level."""
        from sqlalchemy.orm import sessionmaker

        svc = _lock_service()
        key = svc._lock_key('improvement_track')

        db.session.execute(
            db.text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': key}
        )
        db.session.commit()

        other = sessionmaker(bind=db.session.get_bind())()
        try:
            assert other.execute(
                db.text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': key}
            ).scalar() is True
        finally:
            other.rollback()
            other.close()

    def test_try_advisory_lock_returns_true_when_free(self, ctx):
        from shared.services.rag_ingestion import RagIngestionService

        svc = RagIngestionService.__new__(RagIngestionService)
        assert svc._try_advisory_lock('game_rule') is True


def _lock_service():
    from shared.services.rag_ingestion import RagIngestionService

    return RagIngestionService.__new__(RagIngestionService)
